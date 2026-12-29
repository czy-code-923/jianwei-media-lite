"""Authenticated Emby API front door with checked resource ownership and 302 delivery."""
import re
import hashlib
import asyncio
import json
import time
import uuid
import threading
from collections import OrderedDict
import httpx
from fastapi import HTTPException, Request, Depends
from pydantic import BaseModel, Field
from fastapi.responses import Response, RedirectResponse, StreamingResponse, FileResponse
from starlette.background import BackgroundTask
from . import db, emby_images, emby_streams, gateway, play_capacity, stream_proxy
from .adapters import Deferred,Emby


_playback_warming=threading.Lock()
_last_detail_warm=0.0
_playback_info_warm_task=None
_playback_agents=OrderedDict()
_playback_agent_lock=threading.Lock()


def remember_media_agent(entry,ua):
    # Metadata and the media engine can use different User-Agents. Learn only
    # from authorized video delivery.
    if not ua or len(ua)>512:return
    with _playback_agent_lock:
        _playback_agents[entry]=(ua,time.monotonic()+1800)
        _playback_agents.move_to_end(entry)
        if len(_playback_agents)>128:_playback_agents.popitem(last=False)


def known_media_agent(entry):
    with _playback_agent_lock:
        now=time.monotonic()
        cached=_playback_agents.get(entry)
        if cached and cached[1]>now:
            return cached[0]
        # Prefer an engine observed on the current network. Only the engine
        # header is a hint, so a device that changes networks can also reuse
        # it when the account, device and host have a single known engine.
        # Prewarming still resolves for the current IP and line.
        siblings={ua for key,(ua,expiry) in _playback_agents.items() if expiry>now and key[:-1]==entry[:-1]}
        if siblings:
            return next(iter(siblings)) if len(siblings)==1 else None
        engines={ua for key,(ua,expiry) in _playback_agents.items() if expiry>now and key[:-2]==entry[:-2]}
        return next(iter(engines)) if len(engines)==1 else None


def playback_media_agent(entry, agent):
    # A first play can already identify its engine. Do not guess from the
    # application name or metadata agents such as Dart and OkHttp.
    if agent and len(agent)<=512 and re.search(r'\b(?:ExoPlayer|LibVLC|mpv)/[0-9]',agent,re.I):return agent
    return known_media_agent(entry)


class EmbyTransport(httpx.AsyncBaseTransport):
    """Reuse upstream connections while keeping a separate cookie jar per call."""
    def __init__(self, pool):self.pool=pool

    async def handle_async_request(self,request):
        return await self.pool.handle_async_request(request)


def warm_playback(item,source,viewer,ua,ip,line,seconds, *, detail=False):
    global _last_detail_warm
    if not _playback_warming.acquire(blocking=False):
        return
    try:
        from . import local_signing,playback_regions,play_deadline,playback_lines
        mapped=mapped_source(item,source)
        if not mapped or not mapped['connector_id']:
            return
        connectors=playback_lines.allowed_accounts(line)
        mode=playback_regions.mode_for((line or {}).get('mode','auto'),line,ip)
        proxy=local_signing.route_for(line,mode,ip)
        if detail:
            if time.monotonic()-_last_detail_warm<15:return
            with db.tx() as c:
                if c.execute("""SELECT EXISTS(SELECT 1 FROM playback_leases WHERE connector_id=%s
                        AND (viewer<>%s OR item_id<>%s) AND expires_at>now())
                    OR EXISTS(SELECT 1 FROM account_waiters WHERE connector_id=%s AND expires_at>now()) AS occupied""",
                    (mapped['connector_id'],viewer,item,mapped['connector_id'])).fetchone()['occupied']:
                    return
            _last_detail_warm=time.monotonic()
            if mode=='auto':mode='direct'
        with play_deadline.budget(seconds):
            gateway.choose(item,ua,ip,viewer,enforce=False,media_source_id=source,delivery=True,
                           connector_id=connectors[0] if len(connectors)==1 else None,route_mode=mode,
                           **({'connector_ids':connectors} if len(connectors)>1 else {}),
                           source_item_id=mapped['emby_item_id'] if mapped['emby_item_id']!=item else '',warming=True,
                           **({'local_proxy':proxy} if proxy else {}))
    except (HTTPException,Deferred):
        pass  # The real GET still follows the normal authorization and error path.
    finally:
        _playback_warming.release()


def playback_intent(request,params,body):
    if request.method not in ('GET','POST') or len(body)>65536:return None
    try:options=json.loads(body) if body else {}
    except (UnicodeError,ValueError):return None
    if not isinstance(options,dict) or not (options.get('IsPlayback') is True or
            any(k.lower()=='isplayback' and v.lower()=='true' for k,v in params)):
        return None
    source=options.get('MediaSourceId') or emby_streams.query_source(request)
    return source if isinstance(source,str) else None


def warm_mapped_version(item,requested,viewer,ua,ip,line,seconds):
    # Keep version speculation out of providers when the client has not chosen
    # among several mapped originals. Never warm an alternate item's ID early.
    with db.tx() as c:
        rows=c.execute("""SELECT emby_source_id,bool_or(connector_id IS NOT NULL) AS cloud FROM resources WHERE emby_item_id=%s
            AND (%s='' OR emby_source_id=%s) AND emby_source_id<>''
            AND available AND verified_at IS NOT NULL AND retired_at IS NULL
            AND (expires_at IS NULL OR expires_at>now()) GROUP BY emby_source_id ORDER BY emby_source_id LIMIT 2""",
            (item,requested,requested)).fetchall()
    if len(rows)!=1 or not rows[0]['cloud']:return ''
    source=rows[0]['emby_source_id']
    warm_playback(item,source,viewer,ua,ip,line,seconds)
    return source


def begin_playback_info_warm(pool,*args):
    global _playback_info_warm_task
    if _playback_info_warm_task is not None and not _playback_info_warm_task.done():return None
    _playback_info_warm_task=asyncio.create_task(pool(warm_mapped_version,*args))
    return _playback_info_warm_task


async def finish_playback_info_warm(task,pool,item,source,*args):
    warmed=await task if task else ''
    if source and source!=warmed:await pool(warm_playback,item,source,*args)


def connection():
    rows = db.connectors('emby')
    if len(rows) != 1:
        raise HTTPException(409, '请配置并启用一个 Emby 连接')
    return rows[0]


def mapped_source(item_id,source_id,native_owner=''):
    """Resolve the exact Emby version, with an identity boundary around alternates."""
    with db.tx() as c:
        direct=c.execute("""SELECT connector_id,emby_item_id FROM resources WHERE emby_item_id=%s
          AND (%s='' OR emby_source_id=%s) AND available AND retired_at IS NULL AND NOT labels?'invalid_media'
          AND (NOT labels?'disc_image' OR coalesce((SELECT value->>'mode' FROM settings WHERE key='disc_policy'),'process')='process')
          AND (expires_at IS NULL OR expires_at>now()) ORDER BY connector_id NULLS LAST LIMIT 1""",
          (item_id,source_id,source_id)).fetchone()
        if direct and native_owner in ('',item_id) or not source_id:return direct
        alternatives=c.execute("""SELECT alt.emby_item_id,min(alt.connector_id::text)::uuid AS connector_id
          FROM resources alt WHERE alt.emby_source_id=%s AND alt.emby_item_id<>%s
          AND (%s='' OR alt.emby_item_id=%s) AND alt.verified_at IS NOT NULL AND alt.available AND alt.retired_at IS NULL AND NOT alt.labels?'invalid_media'
          AND (NOT alt.labels?'disc_image' OR coalesce((SELECT value->>'mode' FROM settings WHERE key='disc_policy'),'process')='process')
          AND (alt.expires_at IS NULL OR alt.expires_at>now()) AND EXISTS(
            SELECT 1 FROM resources owner WHERE owner.emby_item_id=%s AND owner.verified_at IS NOT NULL
            AND owner.retired_at IS NULL AND owner.asset_key=alt.asset_key
            AND owner.identity->>'media_id'=alt.identity->>'media_id'
            AND (owner.identity->>'library_id') IS NOT DISTINCT FROM (alt.identity->>'library_id'))
          GROUP BY alt.emby_item_id LIMIT 2""",
          (source_id,item_id,native_owner,native_owner,item_id)).fetchall()
    if len(alternatives)==1:return alternatives[0]


def playback_session(connector_id, token):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with db.tx() as c:
        return c.execute('SELECT user_id,device_key,device_name,token_hash FROM emby_playback_sessions WHERE connector_id=%s AND token_hash=%s AND expires_at>now()',
                         (connector_id, token_hash)).fetchone()


def remember_session(connector_id, body):
    result = json.loads(body)
    user=result.get('User') or {}
    user_id = user.get('Id', '')
    token = result.get('AccessToken', '')
    if not isinstance(user_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', user_id) or not isinstance(token, str) or not token:
        raise HTTPException(502, 'Emby 登录响应缺少账户身份')
    if user.get('HasConfiguredPassword',user.get('HasPassword')) is False:
        raise HTTPException(403,'公网播放账号必须先设置密码')
    info=result.get('SessionInfo') or {}
    device_key=hashlib.sha256(str(info.get('DeviceId') or token).encode()).hexdigest()
    name=str(info.get('DeviceName') or info.get('Client') or 'Emby 客户端')[:100]
    with db.tx() as c:
        c.execute('DELETE FROM emby_playback_sessions WHERE expires_at<=now()')
        c.execute("""INSERT INTO emby_playback_sessions(connector_id,token_hash,user_id,device_key,device_name,expires_at)
                     VALUES(%s,%s,%s,%s,%s,now()+interval '90 days')
                     ON CONFLICT(connector_id,token_hash) DO UPDATE SET user_id=excluded.user_id,device_key=excluded.device_key,
                     device_name=excluded.device_name,expires_at=excluded.expires_at""",
                  (connector_id, hashlib.sha256(token.encode()).hexdigest(), user_id,device_key,name))


def playback_event_item(params, body):
    """Support query-only clients without accepting conflicting item identities."""
    try:
        event=json.loads(body) if body else {}
    except (UnicodeError,ValueError):
        return ''
    if not isinstance(event,dict):return ''
    values={str(value) for key,value in [*params,*event.items()]
            if key.lower()=='itemid' and value not in (None,'')}
    if len(values)!=1:return ''
    item=values.pop()
    return item if re.fullmatch(emby_streams.ITEM,item) else ''


def playback_motion(params, body):
    try:event=json.loads(body) if body else {}
    except (UnicodeError,ValueError):return False,None
    if not isinstance(event,dict):return False,None
    fields={k.lower():str(v) for k,v in [*params,*event.items()]}
    ticks=fields.get('positionticks','')
    position=int(ticks) if re.fullmatch(r'[0-9]{1,18}',ticks) else None
    return fields.get('eventname','').lower() in ('seek','seeked','playbackseek'),position


def active_device(connector, user, session, item, *, stop=False, refresh=False, check=False, drive=None,
                  seeking=False,position=None):
    args=(connector,user['Id'],session['device_key'])
    viewer='emby:'+user['Id']+':'+session['device_key'][:24]
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,56))',(str(connector)+':'+user['Id'],))
        if stop or refresh:
            items=[item]
            if item:
                matched=play_capacity.event(c,viewer,item,stop=stop,seeking=seeking,position=position)
                items.extend(r['item_id'] for r in matched)
                if not stop:
                    from . import hot_pool
                    for r in matched:hot_pool.record(c,viewer,r['item_id'],r['media_source_id'])
            elif stop:
                c.execute('DELETE FROM playback_leases WHERE viewer=%s',(viewer,))
            if stop:
                c.execute("DELETE FROM emby_active_devices WHERE connector_id=%s AND user_id=%s AND device_key=%s AND (%s='' OR item_id=ANY(%s))",(*args,item,items))
            else:
                c.execute("UPDATE emby_active_devices SET expires_at=now()+interval '3 minutes' WHERE connector_id=%s AND user_id=%s AND device_key=%s AND item_id=ANY(%s) AND expires_at>now()",(*args,items))
            return
        c.execute('DELETE FROM emby_active_devices WHERE connector_id=%s AND user_id=%s AND expires_at<=now()',args[:2])
        limit=int(user.get('Policy',{}).get('SimultaneousStreamLimit') or 0)
        slots=c.execute("""SELECT count(*) FILTER (WHERE device_key<>%s) AS others,
            bool_or(device_key=%s AND item_id=%s) AS continuing
            FROM emby_active_devices WHERE connector_id=%s AND user_id=%s""",
            (session['device_key'],session['device_key'],item,connector,user['Id'])).fetchone()
        if limit>0 and slots['others']>=limit and not slots['continuing']:
            raise HTTPException(429,'这个账号已达同时播放设备上限，请先停止另一台设备',headers={'Retry-After':'15'})
        if check:return
        # One transaction for final device admission and the exact drive actually
        # selected by failover. A simultaneous login cannot take the last slot twice.
        if drive:created=play_capacity.delivered(c,viewer,item,*drive)
        c.execute("""INSERT INTO emby_active_devices(connector_id,user_id,device_key,device_name,item_id,expires_at)
                     VALUES(%s,%s,%s,%s,%s,now()+interval '3 minutes') ON CONFLICT(connector_id,user_id,device_key)
                     DO UPDATE SET item_id=excluded.item_id,device_name=excluded.device_name,expires_at=excluded.expires_at""",
                  (*args,session['device_name'] or 'Emby 客户端',item))
        if drive:return created,args


def apply_policy(values):
    emby = Emby(connection())
    for user in emby.api('GET', '/Users').json():
        policy = user.get('Policy', {}) | {
            'EnableVideoPlaybackTranscoding': bool(values.get('video', False)),
            'EnableAudioPlaybackTranscoding': bool(values.get('audio', False)),
            'EnablePlaybackRemuxing': bool(values.get('remux', False)),
        }
        emby.api('POST', '/Users/' + user['Id'] + '/Policy', json=policy)
    db.save_setting('server_playback', {k: bool(values.get(k, False)) for k in ('video', 'audio', 'remux')} | {'hardware': False})
    return {'ok': True, 'hardware': False}


class HouseholdUser(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    password: str = Field(default='', max_length=200)
    enabled: bool = True
    all_libraries: bool = False
    libraries: list[str] = Field(default_factory=list, max_length=100)
    device_limit: int | None = Field(default=None,ge=0,le=30)
    store_password: bool | None = None


class LibraryViewers(BaseModel):
    user_ids: list[str] = Field(max_length=200)


def library_policy_ids(emby):
    # Converting "all folders" to a selection with an incomplete page would
    # silently revoke access to unrelated libraries.
    result={}
    for _ in range(25):
        data=emby.api('GET','/Library/VirtualFolders/Query',params={'Limit':200,'StartIndex':len(result)}).json()
        rows=data.get('Items') if isinstance(data,dict) else data
        if not isinstance(rows,list):break
        for row in rows:
            lid=str(row.get('ItemId') or row.get('Id') or '')
            if not lid or lid in result or not row.get('Guid'):
                raise HTTPException(409,'Emby 媒体库权限编号尚未就绪，请稍后刷新')
            result[lid]=str(row['Guid'])
        total=data.get('TotalRecordCount') if isinstance(data,dict) else len(rows)
        if total==len(result) or total is None and len(rows)<200:
            if len({folder_key(g) for g in result.values()})==len(result):return result
            break
        if not rows:break
    raise HTTPException(409,'无法核实完整媒体库权限列表，未覆盖家庭账号权限')


def folder_key(value):
    try:return uuid.UUID(str(value)).hex
    except ValueError:return str(value).casefold()


def library_membership(policy,folder):
    return bool(policy.get('EnableAllFolders') or folder_key(folder) in {folder_key(v) for v in policy.get('EnabledFolders') or []})


def apply_library_viewers(emby,lid,selection):
    folders=library_policy_ids(emby)
    if lid not in folders:raise HTTPException(404,'媒体库未找到或权限编号未就绪')
    def household():
        users=emby.api('GET','/Users').json()
        if not isinstance(users,list) or any(not u.get('Id') or not isinstance(u.get('Policy'),dict) for u in users):
            raise HTTPException(409,'Emby 账号权限不完整，请刷新再核对')
        return {u['Id']:u['Policy'] for u in users if not u['Policy'].get('IsAdministrator')}
    users=household()
    if selection-users.keys():raise HTTPException(409,'家庭账号已更新，请刷新列表')
    folder=folders[lid]
    expected={}
    for uid,policy in users.items():
        allow=uid in selection
        if library_membership(policy,folder)==allow:continue
        enabled=set(folders.values()) if policy.get('EnableAllFolders') else set(policy.get('EnabledFolders') or [])
        enabled={v for v in enabled if folder_key(v)!=folder_key(folder)}
        if allow:enabled.add(folder)
        expected[uid]={folder_key(v) for v in enabled}
        try:emby.api('POST','/Users/'+uid+'/Policy',json=policy|{'EnableAllFolders':False,'EnabledFolders':sorted(enabled)})
        finally:emby_images.invalidate_user_grants(uid)
    confirmed=household() if expected else users
    if confirmed.keys()!=users.keys() or any(
            library_membership(policy,folder)!=(uid in selection) or
            uid in expected and (policy.get('EnableAllFolders') or {folder_key(v) for v in policy.get('EnabledFolders') or []}!=expected[uid])
            for uid,policy in confirmed.items()):
        raise HTTPException(409,'Emby 未确认全部权限变更，请刷新后核对已生效的账号')
    db.audit('emby_library_access','已核对媒体库的家庭观看权限',lid)
    return {'ok':True,'message':'媒体库观看权限已保存并核对'}


class DeleteHouseholdUser(BaseModel):
    name:str=Field(min_length=1,max_length=64)


class HouseholdPasswordAccess(BaseModel):
    password:str=Field(min_length=1,max_length=200)
    otp:str=Field(default='',max_length=10)


class HouseholdEmby(Emby):
    def api(self,method,path,**kwargs):
        from .mirror_runtime import urgent
        turn=urgent.set(True)
        try:
            return super().api(method,path,**kwargs)
        except Deferred as error:
            raise HTTPException(409,'Emby 正在处理其他操作，请稍后重试',headers={'Retry-After':str(error.retry_after)}) from None
        finally:
            urgent.reset(turn)


def forget_password(connector,uid):
    with db.tx() as c:
        c.execute('DELETE FROM lite_emby_saved_passwords WHERE connector_id=%s AND user_id=%s',(connector,uid))


def clear_user_sessions(connector,uid,name=None):
    from .household_access import revoke
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,56))',(str(connector)+':'+uid,))
        c.execute("""DELETE FROM playback_leases l USING emby_active_devices d
            WHERE d.connector_id=%s AND d.user_id=%s AND l.viewer='emby:'||d.user_id||':'||left(d.device_key,24)""",
            (connector,uid))
        for table in ('emby_playback_sessions','emby_active_devices'):
            c.execute('DELETE FROM '+table+' WHERE connector_id=%s AND user_id=%s',(connector,uid))
        revoke(c,connector,uid,name)


async def local_response(row,base,path,params,headers,request,viewer,admit=None):
    cfg=stream_proxy.settings()
    if not cfg['local_enabled']:raise HTTPException(409,'本地文件播放消耗服务器流量，请由管理员显式启用本地媒体传输')
    range_value=request.headers.get('range','')
    if range_value and not re.fullmatch(r'bytes=(?:\d+-\d*|-\d+)',range_value):raise HTTPException(416,'仅支持单段字节范围')
    lease=uuid.uuid4()
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922109)')
        if c.execute('SELECT count(*) AS n FROM proxy_transfers WHERE expires_at>now()').fetchone()['n']>=cfg['max_transfers']:
            raise HTTPException(429,'服务器媒体传输并发已满',headers={'Retry-After':'10'})
        c.execute("INSERT INTO proxy_transfers(id,connector_id,viewer,expires_at) VALUES(%s,%s,%s,now()+interval '60 seconds')",(lease,row['id'],viewer))
    client=httpx.AsyncClient(timeout=30,trust_env=False,follow_redirects=False)
    upstream=None
    try:
        upstream=await client.send(client.build_request(request.method,base+'/'+path,params=params,
            headers=headers|({'Range':range_value} if range_value else {})),stream=True)
        if upstream.status_code not in (200,206):raise HTTPException(502,'本地媒体传输未被Emby接受')
        if admit:
            from starlette.concurrency import run_in_threadpool
            await run_in_threadpool(admit)
    except Exception:
        if upstream is not None:await upstream.aclose()
        await client.aclose()
        with db.tx() as c:c.execute('DELETE FROM proxy_transfers WHERE id=%s',(lease,))
        raise
    async def chunks():
        sent=0;started=last=time.monotonic()
        try:
            async for chunk in upstream.aiter_bytes(65536):
                sent+=len(chunk)
                # Small chunks and a full accumulated deadline give a real
                # rate limit, including a stalled downstream or slow upstream.
                delay=sent/(cfg['limit_kib']*1024)-(time.monotonic()-started)
                if delay>0:await asyncio.sleep(delay)
                if time.monotonic()-last>10:
                    with db.tx() as c:c.execute("UPDATE proxy_transfers SET bytes=%s,expires_at=now()+interval '60 seconds' WHERE id=%s",(sent,lease))
                    last=time.monotonic()
                yield chunk
        finally:
            await upstream.aclose();await client.aclose()
            with db.tx() as c:c.execute('DELETE FROM proxy_transfers WHERE id=%s',(lease,))
            db.audit('local_stream','本地原文件传输结束，消耗服务器流量',details={'bytes':sent})
    return StreamingResponse(chunks(),status_code=upstream.status_code,headers={k:v for k,v in upstream.headers.items() if k.lower() in ('content-type','content-length','content-range','accept-ranges')})


def install(app, admin):
    @app.get('/api/lite/emby/users', dependencies=[Depends(admin)])
    def users():
        connector=connection();emby=HouseholdEmby(connector)
        folders=library_policy_ids(emby)
        with db.tx() as c:
            devices=c.execute('SELECT user_id,device_name,expires_at FROM emby_active_devices WHERE connector_id=%s AND expires_at>now() ORDER BY expires_at DESC',(connector['id'],)).fetchall()
            retrievable={u['user_id'] for u in c.execute('SELECT user_id FROM lite_emby_saved_passwords WHERE connector_id=%s',(connector['id'],))}
        return {'items': [{'id':u['Id'],'name':u['Name'],'enabled':not u.get('Policy',{}).get('IsDisabled'),
            'administrator':u.get('Policy',{}).get('IsAdministrator',False),'all_libraries':u.get('Policy',{}).get('EnableAllFolders',False),
            'libraries':[id for id,native in folders.items() if library_membership(u.get('Policy',{}),native)],
            'has_password':bool(u.get('HasConfiguredPassword',u.get('HasPassword'))),
            'password_saved':u['Id'] in retrievable and not u.get('Policy',{}).get('IsAdministrator'),
            'device_limit':int(u.get('Policy',{}).get('SimultaneousStreamLimit') or 0),
            'active_devices':[{'name':d['device_name'],'expires_at':d['expires_at']} for d in devices if d['user_id']==u['Id']]} for u in emby.api('GET','/Users').json()]}

    @app.put('/api/lite/emby/users/{uid}', dependencies=[Depends(admin)])
    def user_save(uid: str, body: HouseholdUser):
        if uid!='new' and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',uid):raise HTTPException(400,'无效用户编号')
        connector=connection();emby=HouseholdEmby(connector)
        body.name=body.name.strip()
        if not body.name or any(ord(x)<32 for x in body.name) or not all(re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(x)) for x in body.libraries):raise HTTPException(400,'账号名称或媒体库编号无效')
        from .admin_accounts import primary
        with db.tx() as c:
            taken=c.execute('SELECT 1 FROM administrators WHERE lower(username)=lower(%s) UNION ALL SELECT 1 FROM lite_users WHERE lower(username)=lower(%s)',(body.name,body.name)).fetchone()
        if taken or primary().casefold()==body.name.casefold():raise HTTPException(409,'账号名称与现有 Lite 本地账号冲突')
        if body.password and len(body.password)<12:raise HTTPException(400,'密码至少12位')
        native=emby.api('GET','/Users').json()
        user=next((u for u in native if u['Id']==uid),None)
        if any(u['Name'].casefold()==body.name.casefold() and u['Id']!=uid for u in native):raise HTTPException(409,'Emby 账号已存在')
        selected=[]
        if body.libraries and not body.all_libraries:
            known=library_policy_ids(emby)
            if not set(body.libraries).issubset(known):raise HTTPException(400,'选中的媒体库已变化，请刷新后重试')
            selected=[known[k] for k in dict.fromkeys(body.libraries)]
        if uid=='new':
            if not body.password:raise HTTPException(400,'新账号必须设置密码')
            user=emby.api('POST','/Users/New',json={'Name':body.name}).json()
            uid=user['Id']
        if not user:raise HTTPException(404,'Emby用户不存在')
        if user.get('Policy',{}).get('IsAdministrator'):raise HTTPException(403,'原生管理员请在Emby管理界面维护')
        if body.password or not body.enabled:clear_user_sessions(connector['id'],uid)
        if user['Name']!=body.name:
            emby.api('POST','/Users/'+uid,json=user|{'Name':body.name})
        policy=user.get('Policy',{})|{'IsDisabled':True}
        # Password reset has an intermediate empty-password state. Keep the
        # account disabled until both steps succeed; failure leaves it disabled.
        if body.password:
            emby.api('POST','/Users/'+uid+'/Policy',json=policy)
            forget_password(connector['id'],uid)
            emby.api('POST','/Users/'+uid+'/Password',json={'ResetPassword':True})
            emby.api('POST','/Users/'+uid+'/Password',json={'CurrentPw':'','NewPw':body.password})
        policy.update(IsDisabled=not body.enabled,EnableAllFolders=body.all_libraries,EnabledFolders=selected,
            EnableVideoPlaybackTranscoding=False,EnableAudioPlaybackTranscoding=False,EnablePlaybackRemuxing=False)
        if body.device_limit is not None:policy['SimultaneousStreamLimit']=body.device_limit
        emby.api('POST','/Users/'+uid+'/Policy',json=policy)
        if any(user.get('Policy',{}).get(k)!=policy.get(k) for k in ('EnableAllFolders','EnabledFolders')):
            emby_images.invalidate_user_grants(uid)
        if body.store_password and body.password:
            from .security import seal
            with db.tx() as c:
                c.execute('INSERT INTO lite_emby_saved_passwords VALUES(%s,%s,%s) ON CONFLICT(connector_id,user_id) DO UPDATE SET encrypted=excluded.encrypted',
                          (connector['id'],uid,seal({'password':body.password})))
        elif body.store_password is False and not body.password:
            forget_password(connector['id'],uid)
        if body.password or not body.enabled:clear_user_sessions(connector['id'],uid,body.name)
        elif user['Name']!=body.name:
            from .household_access import owner
            with db.tx() as c:c.execute('UPDATE lite_emby_members SET username=%s WHERE owner_key=%s',(body.name,owner(connector['id'],uid)))
        if body.password:
            from .household_access import owner
            with db.tx() as c:c.execute("DELETE FROM account_recovery_keys WHERE kind='emby' AND owner_key=%s",(owner(connector['id'],uid),))
        db.audit('emby_user','Emby家庭账号已维护',uid)
        return {'ok':True,'id':uid}

    @app.put('/api/lite/emby/libraries/{lid}/viewers',dependencies=[Depends(admin)])
    def save_library_viewers(lid:str,body:LibraryViewers):
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922516)')
            return apply_library_viewers(HouseholdEmby(connection()),lid,set(body.user_ids))

    @app.post('/api/lite/emby/users/{uid}/password',dependencies=[Depends(admin)])
    def user_password(uid:str,body:HouseholdPasswordAccess,request:Request):
        from .admin_accounts import current_name,credential,totp_key
        from .management import verify_otp
        from .security import password_check,unseal
        from .standalone import rate
        name=current_name(request)
        rate('family-password:'+name,8)
        record=credential(name)
        if not record or not password_check(body.password,record['password_hash']):raise HTTPException(403,'管理员密码不正确')
        otp=db.setting(totp_key(request),record.get('totp',''))
        if otp and not verify_otp(unseal(otp)['secret'],body.otp):raise HTTPException(403,'请输入有效的管理员动态验证码')
        connector=connection();emby=HouseholdEmby(connector)
        current=next((u for u in emby.api('GET','/Users').json() if u['Id']==uid),None)
        if not current or current.get('Policy',{}).get('IsAdministrator'):raise HTTPException(404,'家庭账号不存在')
        with db.tx() as c:
            saved=c.execute('SELECT encrypted FROM lite_emby_saved_passwords WHERE connector_id=%s AND user_id=%s',(connector['id'],uid)).fetchone()
        if not saved:raise HTTPException(404,'没有保存可查看的密码，可重设后选择保存')
        db.audit('emby_user','管理员查看了家庭账号保存的密码',uid,{'administrator':name})
        return {'password':unseal(saved['encrypted'])['password']}

    @app.post('/api/lite/emby/users/{uid}/delete',dependencies=[Depends(admin)])
    def user_delete(uid:str,body:DeleteHouseholdUser):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',uid):raise HTTPException(400,'无效用户编号')
        connector=connection();emby=HouseholdEmby(connector)
        current=next((u for u in emby.api('GET','/Users').json() if u['Id']==uid),None)
        if not current:raise HTTPException(404,'家庭账号不存在')
        if current.get('Policy',{}).get('IsAdministrator'):raise HTTPException(403,'原生管理员不能在 Lite 删除')
        if current['Name']!=body.name:raise HTTPException(409,'请输入当前完整账号名确认删除')
        emby.api('POST','/Users/'+uid+'/Policy',json=current.get('Policy',{})|{'IsDisabled':True})
        clear_user_sessions(connector['id'],uid)
        emby.api('DELETE','/Users/'+uid)
        forget_password(connector['id'],uid)
        clear_user_sessions(connector['id'],uid)
        from .household_access import owner
        with db.tx() as c:c.execute("DELETE FROM account_recovery_keys WHERE kind='emby' AND owner_key=%s",(owner(connector['id'],uid),))
        db.audit('emby_user','已删除共享家庭账号，保留其历史求片记录',uid)
        return {'ok':True,'message':'家庭账号已删除'}

    @app.api_route('/emby/{path:path}', methods=['GET', 'HEAD', 'POST', 'DELETE'])
    async def front(path: str, request: Request):
        if '..' in path.split('/') or '\\' in path or not path or path.startswith('/'):
            raise HTTPException(400, '无效 Emby 路径')
        from . import playback_lines,playback_regions
        from starlette.concurrency import run_in_threadpool
        entry_started=time.monotonic()
        row,(line,path,stream_prefix)=await asyncio.gather(
            run_in_threadpool(connection),run_in_threadpool(playback_lines.match,path,request.url.hostname))
        path=emby_streams.recover_appended_url(path,stream_prefix,request)
        # Some clients append the native /emby API prefix even when their
        # configured base already includes the named playback entry point.
        if path[:5].lower()=='emby/':
            path=path[5:]
            if not path or path.startswith('/'):raise HTTPException(400,'无效 Emby 路径')
        base = row['config']['url'].rstrip('/')
        path_lower = path.lower()
        read_only = request.method in ('GET', 'HEAD')
        subtitle=emby_streams.SUBTITLE.fullmatch(path)
        similar=read_only and emby_streams.SIMILAR_ITEMS.fullmatch(path)
        from .people import enabled as people_enabled
        expose_people=await run_in_threadpool(people_enabled)
        if not expose_people and (path_lower.split('/',1)[0]=='persons' or path_lower.endswith('/people')):
            raise HTTPException(404,'演员资料已关闭')
        login = path_lower == 'users/authenticatebyname' and request.method == 'POST'
        if path_lower == 'users/public' and read_only:
            return Response(b'[]', media_type='application/json', headers={'Cache-Control': 'no-store'})
        public = (login or (path_lower == 'system/info/public' and read_only)
                  or (path_lower == 'system/ping' and request.method in ('GET','HEAD','POST')))
        authorization = request.headers.get('x-emby-authorization') or request.headers.get('authorization', '')
        embedded = re.search(r'\bToken="([^"\r\n]+)"', authorization, re.I)
        tokens = {request.headers.get('x-emby-token'), embedded[1] if embedded else None}
        tokens.update(v for k, v in request.query_params.multi_items() if k.lower() in ('api_key', 'x-emby-token'))
        tokens.discard(None)
        tokens.discard('')
        if len(tokens) > 1:
            raise HTTPException(401, 'Emby 授权不一致')
        reference=emby_streams.stream_reference(request,path)
        if stream_prefix=='/emby/' and (relative_line:=emby_streams.recover_relative_line(reference,path)):
            line,path,stream_prefix=await run_in_threadpool(playback_lines.match,'line/'+relative_line+'/'+path,request.url.hostname)
        token = emby_streams.restore_token(request,stream_prefix,path,next(iter(tokens),''),reference)
        image=emby_images.IMAGE.fullmatch(path) if read_only else None
        if image and image[2].lower()=='chapter':raise HTTPException(404,'章节图片已关闭')
        public_image=False
        native_tag=None
        if image:
            tags=[v for k,v in request.query_params.multi_items() if k.lower()=='tag']
            tag=tags[0] if len(tags)==1 else ''
            if not token:
                cover=await run_in_threadpool(emby_images.catalog_cover,image)
                if cover:return FileResponse(cover,media_type='image/jpeg')
                if emby_images.TAG.fullmatch(tag):
                    secret=await run_in_threadpool(gateway.shared_secret)
                    image_secret=secret+':cast-off' if secret and not expose_people else secret
                    native_tag=await run_in_threadpool(emby_images.claim,image_secret,row['id'],image,tag)
                    public_image=bool(native_tag)
            else:
                claimed=emby_images.TAG.fullmatch(tag)
                if claimed:native_tag=claimed[1]
        headers = {k: v for k, v in request.headers.items() if k in ('content-type', 'accept', 'user-agent', 'x-emby-client', 'x-emby-device-id', 'x-emby-device-name', 'x-emby-client-version')}
        if authorization:
            headers['X-Emby-Authorization'] = authorization
        if token:
            headers['X-Emby-Token'] = token
        params = [(k, v) for k, v in request.query_params.multi_items() if k.lower() not in ('api_key', 'x-emby-token','jw_stream')]
        if public_image:
            params=[(k,str(min(int(v),1920 if k.lower()!='quality' else 90))) for k,v in params
                    if k.lower() in ('width','height','maxwidth','maxheight','quality') and re.fullmatch(r'[1-9]\d{0,4}',v)]
        aliased_thumb=bool(image and image[2].lower()=='backdrop' and int(image[3] or 0)==0
                           and native_tag and native_tag.startswith(emby_images.THUMB_ALIAS))
        aliased_wide=bool(image and image[2].lower()=='thumb' and int(image[3] or 0)==0
                          and native_tag and native_tag.startswith(emby_images.WIDE_ALIAS))
        aliased_still=bool(image and image[2].lower()=='thumb' and int(image[3] or 0)==0
                            and native_tag and native_tag.startswith(emby_images.STILL_ALIAS))
        if (aliased_thumb or aliased_wide or aliased_still) and token:
            secret=await run_in_threadpool(gateway.shared_secret)
            image_secret=secret+':cast-off' if secret and not expose_people else secret
            if not await run_in_threadpool(emby_images.claim,image_secret,row['id'],image,tag):
                aliased_thumb=aliased_wide=aliased_still=False
        if aliased_still:native_tag=native_tag.removeprefix(emby_images.STILL_ALIAS)
        if aliased_wide:native_tag=native_tag.removeprefix(emby_images.WIDE_ALIAS)
        if aliased_thumb:native_tag=native_tag.removeprefix(emby_images.THUMB_ALIAS)
        if native_tag is not None:params=[(k,v) for k,v in params if k.lower()!='tag']+[('tag',native_tag)]
        pool=getattr(request.app.state,'emby_transport',None)
        async with httpx.AsyncClient(timeout=20,follow_redirects=False,trust_env=False,transport=EmbyTransport(pool) if pool else None) as client:
            user = None
            item_response=None
            media=emby_streams.ORIGINAL.fullmatch(path)
            if not (public or public_image):
                if not token:
                    raise HTTPException(401, '需要 Emby 用户授权')
                session = await run_in_threadpool(playback_session, row['id'], token)
                if not session:
                    raise HTTPException(401, '请通过当前播放入口重新登录 Emby')
                # The user ID comes from a successful Emby login, never from client-supplied data.
                user_url=base+'/Users/'+session['user_id']
                user_check=client.get(user_url,headers={'X-Emby-Token':token})
                if media and read_only:
                    item_id=media[2] or media[4] or media[5]
                    verified,item_response=await asyncio.gather(user_check,client.get(user_url+'/Items/'+item_id,headers=headers),
                                                               return_exceptions=True)
                    if isinstance(verified,BaseException):raise verified
                else:verified=await user_check
                if verified.status_code != 200:
                    raise HTTPException(401, 'Emby 用户授权无效')
                user = verified.json()
                if user.get('Id') != session['user_id'] or user.get('Policy', {}).get('IsDisabled'):
                    raise HTTPException(403, 'Emby 账号已停用')
                if path_lower == 'users/me' and read_only:
                    return Response(verified.content, media_type='application/json', headers={'Cache-Control': 'no-store'})
                if emby_streams.USER_RESUME.fullmatch(path):
                    if not read_only:raise HTTPException(405,'续播列表仅支持读取')
                    # Keep trailing-slash variants in the normal item-list response filtering.
                    path=path.rstrip('/')
                details=emby_streams.ITEM_DETAILS.fullmatch(path)
                playback_info=emby_streams.PLAYBACK_INFO.fullmatch(path)
                protected_id=(media[2] or media[4] or media[5]) if media else subtitle[1] if subtitle else image[1] if image else playback_info[1] if playback_info else details[1] if details else None
                policy=user.get('Policy',{})
                if protected_id and not policy.get('IsAdministrator') and policy.get('EnableAllFolders') is False:
                    lookup=await client.get(base+'/Users/'+user['Id']+'/Items',headers=headers,
                                            params={'Ids':protected_id,'Recursive':'true','Limit':1,'EnableImages':'false','EnableUserData':'false'})
                    if lookup.status_code!=200 or not any(str(x.get('Id'))==protected_id for x in lookup.json().get('Items',[])):
                        raise HTTPException(403,'此账号没有该媒体库的观看权限')
                if image:
                    allowed=await client.get(base+'/Users/'+user['Id']+'/Items/'+image[1],headers=headers)
                    allowed_item=allowed.json() if allowed.status_code==200 else {}
                    if not allowed_item or (not expose_people and allowed_item.get('Type')=='Person'):
                        raise HTTPException(404,'此媒体图片不可用')
                    if (image[2].lower()=='backdrop' and int(image[3] or 0)==0 and allowed_item.get('Type')=='Movie'
                            and not allowed_item.get('BackdropImageTags') and allowed_item.get('ImageTags',{}).get('Thumb')):
                        aliased_thumb=True
                        params=[(k,v) for k,v in params if k.lower()!='tag']+[('tag',allowed_item['ImageTags']['Thumb'])]
                    elif (image[2].lower()=='thumb' and int(image[3] or 0)==0 and allowed_item.get('Type') in ('Movie','Series')
                          and not (allowed_item.get('ImageTags') or {}).get('Thumb') and allowed_item.get('BackdropImageTags')):
                        aliased_wide=True
                        params=[(k,v) for k,v in params if k.lower()!='tag']+[('tag',allowed_item['BackdropImageTags'][0])]
                    elif (image[2].lower()=='thumb' and int(image[3] or 0)==0 and allowed_item.get('Type')=='Episode'
                          and not (allowed_item.get('ImageTags') or {}).get('Thumb') and (allowed_item.get('ImageTags') or {}).get('Primary')):
                        aliased_still=True
                        params=[(k,v) for k,v in params if k.lower()!='tag']+[('tag',allowed_item['ImageTags']['Primary'])]
                if not session['device_key']:
                    session['device_key']=hashlib.sha256(token.encode()).hexdigest()
            elif login:
                from .standalone import rate
                rate('emby-login:' + request.client.host)
            viewer = ('emby:' + user['Id'] + ':' + session['device_key'][:24]) if user else ''
            media_entry=(row['id'],user['Id'],session['device_key'],request.url.netloc.casefold(),
                         request.client.host,stream_prefix) if user else None
            if subtitle:
                if not read_only:raise HTTPException(405,'字幕入口仅支持读取')
                item,source,index,fmt=subtitle.groups()
                item_reply=await client.get(base+'/Users/'+user['Id']+'/Items/'+item,headers=headers)
                if item_reply.status_code!=200:raise HTTPException(403,'无权访问此资源的字幕')
                candidates=[s for s in item_reply.json().get('MediaSources',[]) if str(s.get('Id'))==source]
                if len(candidates)!=1:raise HTTPException(403,'字幕版本不属于此资源')
                streams=candidates[0].get('MediaStreams') or []
                if not emby_streams.has_primary_track(streams):
                    tracks=await run_in_threadpool(emby_streams.stored_tracks,item,{source})
                    _,aliases=emby_streams.complete_tracks(streams,tracks.get(source,[]))
                    if int(index) in aliases:
                        native_index=aliases[int(index)]
                        path=re.sub(r'/Subtitles/'+index+'/',f'/Subtitles/{native_index}/',path,flags=re.I)
                        index=str(native_index)
                if streams and not any(track.get('Type')=='Subtitle' and track.get('Index')==int(index) for track in streams):
                    raise HTTPException(404,'该字幕轨道尚未就绪')
                from .subtitles import MAX_BYTES
                allowed=[(k,v) for k,v in params if k.lower() in ('startpositionticks','endpositionticks') and re.fullmatch(r'\d{1,19}',v)]
                async with client.stream(request.method,base+'/'+path,params=allowed,headers=headers) as upstream:
                    if upstream.status_code!=200:return Response(status_code=upstream.status_code if upstream.status_code in (400,401,403,404) else 502)
                    declared=upstream.headers.get('content-length','')
                    if declared.isdecimal() and int(declared)>MAX_BYTES:raise HTTPException(413,'字幕超出读取大小预算')
                    body=bytearray()
                    if request.method=='GET':
                        async for chunk in upstream.aiter_bytes():
                            body.extend(chunk)
                            if len(body)>MAX_BYTES:raise HTTPException(413,'字幕超出读取大小预算')
                    content_type={'vtt':'text/vtt','srt':'application/x-subrip','ass':'text/x-ssa','ssa':'text/x-ssa'}.get(fmt.lower(),'application/octet-stream')
                    outgoing={'Content-Length':declared} if request.method=='HEAD' and declared.isdecimal() else {}
                    return Response(bytes(body),media_type=content_type,headers=outgoing)
            if media:
                if not read_only:raise HTTPException(405,'原文件入口仅支持读取')
                item_id = media[2] or media[4] or media[5]
                if isinstance(item_response,BaseException):raise item_response
                if item_response.status_code != 200:
                    if item_response.status_code==404 and await run_in_threadpool(emby_streams.remove_unavailable,{'Id':item_id}) is None:
                        raise HTTPException(410,'此版本已从媒体库撤下，请刷新或选择其他版本')
                    raise HTTPException(403, '无权访问此资源')
                item = item_response.json()
                source_id = emby_streams.query_source(request)
                selected=[s for s in item.get('MediaSources',[]) if str(s.get('Id'))==source_id] if source_id else []
                if source_id and len(selected)!=1:
                    raise HTTPException(403, '播放版本不属于此资源')
                native_owner=str(selected[0].get('ItemId') or '') if selected else ''
                mapped=await run_in_threadpool(mapped_source,item_id,source_id,native_owner if native_owner!=item_id else '')
                if not mapped:
                    projected=await run_in_threadpool(emby_streams.remove_unavailable,
                        {'Id':item_id,'MediaSources':selected or item.get('MediaSources',[])})
                    if projected is None or selected and not projected.get('MediaSources'):
                        raise HTTPException(410,'这个版本已从网盘移除或暂不可用，请刷新后选择仍存在的版本')
                    raise HTTPException(409, '该资源尚无 Lite 映射，请完成入库后播放')
                admit=None
                if request.method=='GET':
                    from functools import partial
                    admit=partial(active_device,row['id'],user,session,item_id)
                    await run_in_threadpool(admit,check=True)
                from .playback_lines import allowed_accounts
                connectors=allowed_accounts(line)
                if mapped['connector_id'] is None:
                    if line and (connectors or line['mode']=='direct'):raise HTTPException(409,'此线路不提供本地文件传输')
                    original_path=('Audio' if path_lower.startswith('audio/') else 'Videos')+'/'+item_id+'/stream'
                    local_params=[(k,v) for k,v in params if k.lower()!='static']+[('Static','true')]
                    return await local_response(row,base,original_path,local_params,headers,request,viewer,admit)
                from . import local_signing
                route_mode=await run_in_threadpool(playback_regions.mode_for,line['mode'] if line else 'auto',line,request.client.host)
                proxy=await run_in_threadpool(local_signing.route_for,line,route_mode,request.client.host) if admit else ''
                resolve_started=time.monotonic()
                media_ua=request.headers.get('user-agent','')
                def open_relay(ticket,alternate=False):
                    return stream_proxy.response(stream_proxy.Request(ticket=ticket,method=request.method,
                        range=request.headers.get('range',''),if_range=request.headers.get('if-range',''),
                        viewer=viewer,ua=media_ua,ip=request.client.host),admit=admit,alternate=alternate)
                from .play_deadline import timings
                with timings() as phases:
                    result = await run_in_threadpool(gateway.choose, item_id, media_ua, request.client.host,
                        viewer=viewer, enforce=request.method=='GET', media_source_id=source_id, delivery=True, method=request.method,
                        source_item_id=mapped['emby_item_id'] if mapped['emby_item_id']!=item_id else '',
                        connector_id=connectors[0] if len(connectors)==1 else None,route_mode=route_mode,open_relay=open_relay,admit_direct=admit,
                        **({'connector_ids':connectors} if len(connectors)>1 else {}),
                        **({'local_proxy':proxy} if proxy else {}))
                phase_header=''.join(f', {key};dur={value:.1f}' for key,value in phases.items())
                if result['mode'] == 'proxy':
                    relay=result['response']
                    if isinstance(relay,stream_proxy.RelayResponse) and await request.is_disconnected():
                        # An abandoned seek may disappear before the relay is
                        # called as an ASGI response, including before headers.
                        await run_in_threadpool(relay.finish)
                        return Response(status_code=499)
                    if admit and relay.status_code in (200,206):remember_media_agent(media_entry,media_ua)
                    relay.headers['Server-Timing']=(f'checks;dur={(resolve_started-entry_started)*1000:.1f}, '
                        f'relay;dur={(time.monotonic()-resolve_started)*1000:.1f};desc="{relay.headers.get("X-JW-Range-Cache","miss")}"'+phase_header)
                    return relay
                if result['mode']=='metadata':
                    return Response(headers={'Content-Length':str(result['size']),'Content-Type':result['content_type'],'Accept-Ranges':'bytes','Cache-Control':'private, no-store'})
                if admit:
                    remember_media_agent(media_entry,media_ua)
                elapsed=(time.monotonic()-resolve_started)*1000
                cached='hit' if result.get('cache_hit') else 'miss'
                source=result.get('link_source','openlist')
                return RedirectResponse(result['url'],302,headers={'Cache-Control':'no-store',
                    'Server-Timing':f'checks;dur={(resolve_started-entry_started)*1000:.1f}, link;dur={elapsed:.1f};desc="{cached} {source}"'+phase_header,
                    'X-JW-Delivery':'302'})
            if re.search(r'(?i)(?:\.m3u8|\.ts|/hls|/transcode|/universal)', path):
                raise HTTPException(409, 'Lite 入口仅提供原文件播放，请使用支持302的客户端')
            request_body=await request.body()
            warm_task=None
            requested=None
            playback_info=emby_streams.PLAYBACK_INFO.fullmatch(path)
            if playback_info and user and (media_ua:=playback_media_agent(media_entry,request.headers.get('user-agent',''))):
                requested=playback_intent(request,params,request_body)
                if requested is not None:
                    startup=await run_in_threadpool(db.setting,'playback_startup',{})
                    if startup.get('warm_links',True):
                        warm_args=(viewer,media_ua,request.client.host,line,startup.get('warm_seconds',8))
                        warm_task=begin_playback_info_warm(run_in_threadpool,playback_info[1],requested,*warm_args)
                    else:requested=None
            upstream_path=path
            if user and read_only:
                upstream_path,params=emby_streams.personal_read(path,params,user['Id'])
                if similar and not await run_in_threadpool(db.setting,'playback_similar_items',True):
                    return Response(b'{"Items":[],"TotalRecordCount":0,"StartIndex":0}',media_type='application/json',headers={'Cache-Control':'private, no-store'})
            if aliased_still:upstream_path=f'Items/{image[1]}/Images/Primary'
            if aliased_wide:upstream_path=f'Items/{image[1]}/Images/Backdrop/0'
            if aliased_thumb:upstream_path=f'Items/{image[1]}/Images/Thumb'
            async with client.stream(request.method, base + '/' + upstream_path, params=params, headers=headers, content=request_body) as upstream:
                if playback_info and upstream.status_code in (404,500):
                    if await run_in_threadpool(emby_streams.remove_unavailable,{'Id':playback_info[1]}) is None:
                        raise HTTPException(410,'此版本已从媒体库撤下，请刷新或选择其他版本')
                kind = upstream.headers.get('content-type', '')
                if kind.startswith(('video/', 'audio/')) or 'application/octet-stream' in kind:
                    raise HTTPException(409, '媒体字节必须通过已授权的播放映射')
                body = bytearray()
                async for chunk in upstream.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 16 * 1024 * 1024:
                        raise HTTPException(413, 'Emby 响应超过16MiB限制')
                if login and upstream.status_code == 200:
                    await run_in_threadpool(remember_session, row['id'], body)
                    return Response(bytes(body), media_type='application/json', headers={'Cache-Control': 'no-store'})
                if (user and request.method=='GET' and upstream.status_code==200 and 'application/json' in kind
                        and (similar or emby_images.ITEM_READ.fullmatch(path) or emby_streams.MOVIE_RECOMMENDATIONS.fullmatch(path))):
                    if len(body)>=4*1024*1024:raise HTTPException(413,'媒体列表超出响应预算，请分页读取')
                    data=json.loads(body)
                    data=await run_in_threadpool(emby_streams.remove_unavailable,data)
                    if data is None:raise HTTPException(410,'此版本已从媒体库撤下，请刷新列表')
                    if not expose_people:
                        data=emby_images.cast_visibility(data)
                        if data is None:raise HTTPException(404,'演员资料已关闭')
                    secret=await run_in_threadpool(gateway.shared_secret)
                    if secret:
                        image_secret=secret if expose_people else secret+':cast-off'
                        image_secret=await run_in_threadpool(emby_images.user_secret,image_secret,user['Id'])
                        emby_images.image_tags(data,image_secret,row['id'],hashlib.sha256(token.encode()).hexdigest())
                    item=data.get('Id') if isinstance(data,dict) else None
                    incomplete=emby_streams.incomplete_sources(data)
                    facts=await run_in_threadpool(emby_streams.source_facts,incomplete) if incomplete else {}
                    background=None
                    detail=emby_streams.ITEM_DETAILS.fullmatch(path)
                    if detail and str(item)==detail[1] and data.get('Type') in ('Movie','Episode','Video','Audio'):
                        versions=[s for s in (data.get('MediaSources') or []) if s.get('Id')]
                        media_ua=playback_media_agent(media_entry,request.headers.get('user-agent',''))
                        if media_ua and len(versions)==1 and (emby_streams.private_path(data.get('Path')) or emby_streams.private_path(versions[0].get('Path'))):
                            startup=await run_in_threadpool(db.setting,'playback_startup',{})
                            if startup.get('warm_links',True) and startup.get('warm_on_details',True):
                                background=BackgroundTask(warm_playback,str(item),versions[0]['Id'],viewer,
                                    media_ua,request.client.host,line,startup.get('warm_seconds',8),detail=True)
                    data=emby_streams.project(data,request,stream_prefix,token,facts_by_item=facts)
                    return Response(json.dumps(data,ensure_ascii=False).encode(),media_type='application/json',
                        headers={'Cache-Control':'private, no-store'},background=background)
                if path_lower == 'sessions/logout' and request.method == 'POST' and upstream.status_code < 300:
                    await run_in_threadpool(active_device,row['id'],user,session,'',stop=True)
                    with db.tx() as c:
                        c.execute('DELETE FROM emby_playback_sessions WHERE connector_id=%s AND token_hash=%s',
                                  (row['id'], hashlib.sha256(token.encode()).hexdigest()))
                if playback_info and upstream.status_code == 200:
                    data = json.loads(body)
                    item=playback_info[1]
                    data=await run_in_threadpool(emby_streams.remove_unavailable,data,item)
                    if data is None:raise HTTPException(410,'此版本已从媒体库撤下，请刷新或选择其他版本')
                    sources=data.get('MediaSources') or []
                    incomplete=emby_streams.incomplete_sources(data,requested=item)
                    facts=await run_in_threadpool(emby_streams.source_facts,incomplete) if incomplete else {}
                    background=None
                    if requested is not None:
                        available=[s['Id'] for s in sources if s.get('Id') and (not requested or s['Id']==requested)]
                        if warm_task or len(available)==1:
                            background=BackgroundTask(finish_playback_info_warm,warm_task,run_in_threadpool,item,
                                                      available[0] if len(available)==1 else '',*warm_args)
                    data=emby_streams.project(data,request,stream_prefix,token,requested=item,playback=True,facts_by_item=facts)
                    return Response(json.dumps(data).encode(),media_type='application/json',
                        headers={'Cache-Control':'private, no-store'},background=background)
                if (path_lower.rstrip('/') in ('sessions/playing','sessions/playing/progress','sessions/playing/stopped')
                        and upstream.status_code < 300 and user):
                    item_id=playback_event_item(params,request_body)
                    if item_id:
                        stopped=path_lower.rstrip('/').endswith('/stopped')
                        seeking,position=playback_motion(params,request_body)
                        await run_in_threadpool(active_device,row['id'],user,session,item_id,stop=stopped,refresh=not stopped,
                            seeking=seeking or path_lower.rstrip('/')=='sessions/playing',position=position)
                cache={'Cache-Control':'private, no-store'} if user and read_only else None
                return Response(bytes(body), status_code=upstream.status_code, media_type=kind or 'application/json',headers=cache)
