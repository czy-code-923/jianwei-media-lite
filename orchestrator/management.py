"""管理员安全、可审计内容操作；网页 只使用签名的有限操作桥。"""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
import uuid
from pathlib import Path
from fastapi import Depends,HTTPException,Request
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from . import db,config,media,workflow
from .security import digest,seal,unseal,password_check,password_hash,local_path
from .adapters import adapter,OpenList,UpstreamError

def verify_otp(secret,code,at=None):
    if not code.isdigit() or len(code)!=6:return False
    now=int(time.time() if at is None else at)//30
    key=base64.b32decode(secret+'='*((8-len(secret)%8)%8))
    for step in range(now-1,now+2):
        raw=hmac.new(key,struct.pack('>Q',step),hashlib.sha1).digest()
        off=raw[-1]&15
        expected=str((struct.unpack('>I',raw[off:off+4])[0]&0x7fffffff)%1000000).zfill(6)
        if hmac.compare_digest(code,expected):return True
    return False


class Account(BaseModel):
    password:str=Field(min_length=1,max_length=200)
    username:str=Field(min_length=3,max_length=60)
    new_password:str=Field(default='',max_length=200)
    otp:str=Field(default='',max_length=10)

class EmbyAdminSync(BaseModel):
    enabled:bool
    password:str=Field(min_length=1,max_length=200)
    otp:str=Field(default='',max_length=10)

class OTPChange(BaseModel):
    password:str=Field(min_length=1,max_length=200)
    otp:str=Field(default='',max_length=10)

class Search(BaseModel):
    title:str=Field(min_length=1,max_length=250)
    identity:dict
    quality:str=Field(default='2160p',pattern='^(2160p|1080p|720p|any)$')
    policy:dict=Field(default_factory=dict)
    scope:str=Field(default='any',pattern='^(any|collection|episode)$')
    season_page:int=Field(default=1,ge=1,le=999)

class Execute(BaseModel):
    result_id:uuid.UUID
    upgrade:bool=False
    subscribe:bool=False
    collection_only:bool=False
    policy:dict=Field(default_factory=dict)

class Attach(BaseModel):
    connector_id:uuid.UUID
    path:str=Field(min_length=1,max_length=2048)
    title:str=Field(default='',max_length=250)
    identity:dict=Field(default_factory=dict)

class RequestExecution(BaseModel):
    source_mode:str|None=Field(default=None,pattern='^(auto|prefer|only)$')
    site_ids:list[uuid.UUID]|None=Field(default=None,max_length=100)

class GatewaySettings(BaseModel):
    mirror_empty_directories:int|None=Field(default=None,ge=0,le=24)
    mirror_trigger:int=Field(default=0,ge=0,le=100)
    background_reserved_slots:int=Field(default=1,ge=0,le=100)
    playback_limit:int|None=Field(default=None,ge=1,le=100)
    background_limit:int|None=Field(default=None,ge=1,le=100)
    probe_limit:int|None=Field(default=None,ge=0,le=2)
    native_id_links:bool|None=None
    delivery_mode:str|None=Field(default=None,pattern='^(direct|proxy|auto|off)$')
    stream_proxy_enabled:bool|None=None
    max_concurrent:int=Field(default=2,ge=1,le=100)
    reserved_slots:int=Field(default=0,ge=0,le=99)
    window_seconds:int=Field(default=60,ge=10,le=3600)
    max_starts:int=Field(default=10,ge=1,le=1000)
    weight:float=Field(default=1,ge=.1,le=100)
    link_ttl:int=Field(default=180,ge=5,le=600)
    relay_max_transfers:int|None=Field(default=None,ge=0,le=64)
    relay_limit_kib:int|None=Field(default=None,ge=0,le=1220704)
    interval_seconds:int|None=Field(default=None,ge=1,le=3600)
    concurrency:int|None=Field(default=None,ge=1,le=8)

def search_scope(candidate):
    scope=media.candidate_scope(candidate)
    if not scope.get('conflict') and not scope.get('start') and not scope.get('pack'):
        scope=media.release_scope(candidate.get('alt_title','')) or scope
    return scope


def selected_identity(identity,scope,*,collection_only=False):
    """Bind a search receipt to the chosen release, including pre-upgrade receipts."""
    if collection_only and (identity.get('media_type')!='tv' or not scope.get('pack')):
        raise ValueError('仅合集执行需要选择一份剧集合集')
    if identity.get('media_type')!='tv':return dict(identity)
    season=scope.get('season')
    if scope.get('conflict') or not season or not media.season_in_scope(identity,season):
        raise ValueError('无法确认所选资源的季数，请指定季数后重新检索')
    target=media.season_identity(identity,season)
    first,last=scope.get('start'),scope.get('end')
    episode=identity.get('episode')
    if episode or identity.get('episode_start') or identity.get('episode_end'):
        low=int(episode or identity.get('episode_start') or 1)
        high=int(episode or identity.get('episode_end') or low)
        if first:
            low=max(first,low)
            high=min(last,high)
    elif first:
        low,high=first,last
    elif scope.get('pack') and not collection_only:
        return target
    else:
        raise ValueError('无法确认资源覆盖范围，请指定单集或起止集后重新检索')
    if not 1<=low<=high<=10000 or high-low>=2000:
        raise ValueError('所选资源与目标集数不符或范围过大，请缩小范围后重新检索')
    if scope.get('episodes') and not set(range(low,high+1)).issubset(scope['episodes']):
        raise ValueError('这份合集的集数不连续，请指定其中的单集或连续范围后重新检索')
    for key in ('episode','episode_start','episode_end'):target.pop(key,None)
    if low==high:return target|{'episode':low}
    return target|{'episode_start':low,'episode_end':high}


def content_search(body):
    from . import request_inventory
    if not media.valid_identity(body.identity) or body.identity.get('media_type') not in ('movie','tv'):
        raise HTTPException(400,'请先确认电影或剧集的资料身份')
    try:
        identity=media.season_scope(body.identity)
    except ValueError as error:
        raise HTTPException(400,str(error)) from None
    if identity['media_type']=='tv':identity.setdefault('season',0)
    with db.tx() as c:
        inventory=request_inventory.match(c,{'id':uuid.uuid4(),'identity':identity,'policy':body.policy})
    if inventory and inventory['complete'] and not body.policy.get('upgrade'):
        return {'items':[],'inventory':inventory,'message':'所选范围已入库，未发起下载来源检索'}
    meta=media.search_metadata(identity,body.title)
    titles=[body.title,meta.get('_title',''),meta.get('original_name',''),meta.get('original_title',''),*meta.get('_aliases',[])]
    results=[]
    from . import sources,pt_accounting
    policy=sources.normalize(body.policy|{'quality':body.quality})
    catalog=sources.catalog()
    broad=identity.get('media_type')=='tv' and not identity.get('season')
    season_numbers=[]
    page=None
    if broad:
        seasons=sorted({int(s['season_number']) for s in (*meta.get('seasons',[]),*meta.get('_seasons',[]))
                        if s.get('season_number') is not None and media.season_in_scope(identity,int(s['season_number']))})
        if not seasons:
            return {'items':[],'inventory':inventory,'message':'资料源在所选范围内尚无明确季数'}
        from .resource_budget import browser_enabled
        use_dian=any(row['kind']=='dianying' and sources.searchable(row,policy) for row in catalog.values())
        page_size=1 if use_dian and browser_enabled() else 3
        pages=(len(seasons)+page_size-1)//page_size
        n=min(body.season_page,pages)
        season_numbers=seasons[(n-1)*page_size:n*page_size]
        page={'number':n,'count':pages,'seasons':season_numbers}
    candidates=sources.collect(identity,body.title,titles,sources.with_lookup(policy,identity,meta),force_api=body.season_page==1,browse_only=True,season_numbers=season_numbers)
    receipts=[]
    for candidate,target in ((x,t) for x in candidates for t in media.browse_targets(x,identity,titles)):
        source=catalog.get(str(candidate['source']))
        if not source:continue
        scope=search_scope(candidate)
        if body.scope=='collection' and not scope.get('pack') or body.scope=='episode' and scope.get('pack'):continue
        season=scope.get('season')
        if broad and season not in season_numbers:continue
        scope_error=''
        try:use_identity=selected_identity(target,scope)
        except ValueError as error:
            use_identity=identity
            scope_error=str(error)
        billed=pt_accounting.billing_source(source,catalog)
        rid=uuid.uuid4()
        payload={'candidate':candidate,'identity':use_identity,'title':body.title,'quality':body.quality,'source_policy':policy}
        blocked=scope_error or pt_accounting.blocked_reason(billed,candidate) or sources.reason(source) or sources.reason(billed)
        if not blocked and source['config'].get('download_site_id') and billed is source:blocked='RSS 关联的下载来源不可用'
        label=candidate['title']
        if target!=identity:
            a,b=target['episode_start'],target['episode_end']
            label=(f'仅取第 {a} 集' if a==b else f'仅取第 {a}–{b} 集')+' · '+label
        results.append({'id':str(rid),'title':label,'size':candidate['size'],'seeders':candidate['seeders'],
                        'quality':media.quality(candidate['title']),'site':source['name'],'accounting':pt_accounting.estimate(billed,candidate),
                        'download_blocked':blocked,'delivery_kind':candidate.get('kind','torrent'),
                        'storage_fallback':source['config'].get('torrent_storage_fallback') if source['kind']=='mteam' else None,
                        'collection':scope if scope.get('pack') else None,'season':season})
        receipts.append((rid,seal(payload)))
        if len(receipts)>=100:break
    if receipts:
        with db.tx() as c,c.cursor() as cursor:
            cursor.executemany("INSERT INTO search_results(id,secret,expires_at) VALUES(%s,%s,now()+interval '30 minutes')",receipts)
    return {'items':results,'inventory':inventory,'season_page':page}

def attach(jid,body):
    row=next((x for x in db.connectors('openlist') if x['id']==body.connector_id),None)
    if not row:raise HTTPException(400,'请选择已启用的网盘账号')
    info=OpenList(row).stat(body.path)
    if info.get('is_dir') or int(info.get('size',0))<=0 or Path(body.path).suffix.lower() not in media.VIDEO:
        raise HTTPException(400,'请选择大小已核实的视频文件；目录请使用扫描入库')
    with db.tx() as c:
        job=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(jid,)).fetchone()
        if not job:raise HTTPException(404,'任务不存在')
        linked=c.execute('SELECT status FROM requests WHERE job_id=%s',(jid,)).fetchall()
        if linked and not any(x['status'] in ('accepted','downloading') for x in linked):raise HTTPException(409,'Lite已结束或撤回此求片，不能继续执行')
        if job['state']=='completed':raise HTTPException(409,'任务已入库，请从资源页重刮或创建版本升级任务')
        if job['lease_until'] and job['lease_until']>c.execute('SELECT now() AS n').fetchone()['n']:
            raise HTTPException(409,'任务正在执行，请暂停后稍后重试')
        entry={'name':media.entry_name(Path(body.path).name,job['identity'],job['title']),'path':body.path,'size':int(info['size']),'connector_id':str(row['id'])}
        meta=media.metadata(job['identity'],job['title'])
        ctx=job['context']|{'files':[entry],'expected':sorted(media.expected_episodes(meta,job['identity'])),'manual_attached':True,'manual_run':True,'dispatch_hold':False}
        if not workflow.coverage([entry],job['identity'],ctx['expected']):raise HTTPException(400,'该文件未覆盖任务季集，请拆分单集或选取完整目录')
        c.execute("UPDATE jobs SET state='verifying',context=%s,attempt=0,last_error='',cancel_requested=false,next_run=now() WHERE id=%s",(Jsonb(ctx),jid))
        workflow.emit(c,job,'verifying',70,'已核实手动下载资源，进入刮削与入库')
        db.audit('manual_attach','已关联现有网盘文件，不再启动 PT 下载',jid,conn=c)
    return {'ok':True,'id':str(jid)}

def install(app,admin):
    from . import source_admin
    source_admin.install(app,admin)
    from . import feeds,notifications,replicas,metadata_history,libraries,operations,cloud_auth
    feeds.install(app,admin)
    replicas.install(app,admin)
    metadata_history.install(app,admin)
    libraries.install(app,admin)
    operations.install(app,admin)
    from . import metadata_policy
    metadata_policy.install(app,admin)
    from . import cloud_checks,driver_auth
    cloud_checks.install(app,admin)
    driver_auth.install(app,admin)
    cloud_auth.install(app,admin)
    from . import cloud_oauth
    cloud_oauth.install(app,admin)
    from . import capacity
    capacity.install(app,admin)
    from . import resource_delete
    resource_delete.install(app,admin)
    from . import disc_policy
    disc_policy.install(app,admin)

    @app.get('/api/cloud/browse',dependencies=[Depends(admin)])
    def browse(account:uuid.UUID,path:str='',page:int=1):
        row=next((x for x in db.connectors('openlist') if x['id']==account),None)
        if not row:raise HTTPException(404,'网盘账号不存在')
        root=row['config'].get('root','/')
        from .security import cloud_path
        path=cloud_path(path or root,root)
        data=OpenList(row).list(path,max(1,min(page,1000)))
        return {'path':path,'root':root,'total':data.get('total',0),'items':[{k:x.get(k) for k in ('name','size','is_dir','modified')} for x in data.get('content') or []]}


    @app.get('/api/jobs/{jid}',dependencies=[Depends(admin)])
    def job_detail(jid:uuid.UUID):
        from .subscription_plan import can_resume_cancelled
        with db.tx() as c:
            row=c.execute("""SELECT id,title,identity,policy,state,progress,last_error,attempt,generation,created_at,updated_at,
              next_run,archived_at,cancel_requested,coalesce(lease_until>now(),false) AS worker_active,context FROM jobs WHERE id=%s""",(jid,)).fetchone()
            if not row:raise HTTPException(404,'任务不存在')
            row['can_resume_cancelled']=row['state']=='cancelled' and can_resume_cancelled(c,jid)
            context=row.pop('context')
            candidate=context.get('candidate') or context.get('selected_candidate') or {}
            policy=row['policy']
            connector_ids={str(cid) for cid in [candidate.get('source'),policy.get('primary_account'),
                           *(policy.get('account_ids') or []),*(policy.get('site_ids') or [])] if cid}
            names={x['id']:x['name'] for x in c.execute(
                'SELECT id::text AS id,name FROM connectors WHERE id::text=ANY(%s::text[])',(list(connector_ids),)).fetchall()}
            history=c.execute('SELECT category,message,created_at FROM audit WHERE entity=%s AND created_at>=%s ORDER BY id DESC LIMIT 12',
                              (str(jid),row['created_at'])).fetchall()
            from . import episode_groups
            row.update(_children=context.get('range_children'),range_status=context.get('range_status'))
            episode_groups.present(c,[row])
        files=context.get('files') or []
        from .task_retry import interval
        row.update(awaiting_dispatch=bool(context.get('dispatch_hold')),waiting_sources=bool(context.get('_waiting_sources')),
                   subscription_scope_excluded=bool(context.get('subscription_scope_excluded')),
                   retry_minutes=interval(row),retry_schedule=context.get('retry_schedule'),daily_unlock_retry=context.get('daily_unlock_retry'),
                   share_fallback=context.get('share_fallback',''),
                   emby_id=context.get('emby_id'),download_added=bool(context.get('downloader_seen')),
                   expected_count=len(context.get('expected') or []),file_count=len(files),history=history,
                   target_account=names.get(str(policy.get('primary_account') or next(iter(policy.get('account_ids') or []),''))),
                   preferred_sources=[names.get(str(cid),'已移除来源') for cid in policy.get('site_ids') or []],
                   candidate={'title':candidate.get('title'),'site':names.get(str(candidate.get('source'))) or candidate.get('site'),
                              'collection':bool(media.candidate_scope(candidate).get('pack')),
                              'size':candidate.get('size'),'seeders':candidate.get('seeders')} if candidate else None,
                   files=[{'name':str(x.get('name') or '')[:250],'size':x.get('size')} for x in files[:20] if isinstance(x,dict)])
        return row

    @app.get('/api/search/poster/{filename}',dependencies=[Depends(admin)])
    def metadata_poster(filename:str):
        import re,httpx
        from fastapi.responses import Response
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,150}\.(jpg|png)',filename):raise HTTPException(400,'无效图片编号')
        with httpx.Client(timeout=20,follow_redirects=False,trust_env=False) as client:
            with client.stream('GET','https://image.tmdb.org/t/p/w342/'+filename) as response:
                if response.status_code!=200:raise HTTPException(404,'海报暂不可用')
                raw=bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw)>2*1024*1024:raise HTTPException(413,'海报过大')
        return Response(bytes(raw),media_type='image/png' if filename.endswith('.png') else 'image/jpeg')
    @app.get('/api/security',dependencies=[Depends(admin)])
    def security_info(request:Request):
        from .admin_accounts import current_name,primary,totp_key
        from . import admin_password_sync
        with db.tx() as c:others=c.execute('SELECT username,enabled,created_at FROM administrators ORDER BY created_at').fetchall()
        name=current_name(request)
        sync=admin_password_sync.summary(db.setting(admin_password_sync.SETTING,{})) if name==primary() else None
        return {'username':name,'totp_enabled':bool(db.setting(totp_key(request))),'backup_administrators':others,'emby_password_sync':sync}

    def confirm_security(conn, body, request):
        from . import admin_accounts,admin_password_sync
        primary=admin_password_sync.read(conn,'admin_username','admin')
        session=conn.execute('SELECT username FROM sessions WHERE token_hash=%s AND expires_at>now()',
                             (digest(request.cookies.get('jw_admin','')),)).fetchone()
        if not session:raise HTTPException(401,'管理会话已过期，请重新登录')
        name=session['username'] or primary
        record=admin_accounts.credential(name)
        if not record or not password_check(body.password,record['password_hash']):
            raise HTTPException(403,'当前密码不正确')
        otp=admin_password_sync.read(conn,'admin_totp' if name==primary else 'admin_totp:'+name,record.get('totp',''))
        if otp and not verify_otp(unseal(otp)['secret'],body.otp):
            raise HTTPException(403,'动态验证码不正确')
        return name,primary

    @app.put('/api/security/emby-admin-sync',dependencies=[Depends(admin)])
    def emby_admin_sync(body:EmbyAdminSync,request:Request):
        from . import admin_password_sync
        with admin_password_sync.serialized() as c, c.transaction():
            name,primary=confirm_security(c,body,request)
            if name!=primary:raise HTTPException(403,'仅主管理员可配置原生管理员密码同步')
            admin_password_sync.configure(c,body.enabled,body.password)
            message='已启用 Emby 原生管理员密码同步' if body.enabled else '已关闭 Emby 原生管理员密码同步'
            db.audit('security',message,conn=c)
        return {'ok':True,'message':message}

    @app.put('/api/security/account',dependencies=[Depends(admin)])
    def account(body:Account,request:Request):
        from . import admin_accounts,admin_password_sync
        if body.new_password and len(body.new_password)<12:raise HTTPException(400,'新密码至少 12 位')
        synced=False
        with admin_password_sync.serialized() as c:
            name,primary=confirm_security(c,body,request)
            new_hash=password_hash(body.new_password) if body.new_password else ''
            if name!=primary:
                if body.username!=name:raise HTTPException(400,'备用管理员用户名固定；可以修改独立密码')
                if new_hash:
                    c.execute('UPDATE administrators SET password_hash=%s WHERE username=%s',(new_hash,name))
            else:
                if body.username!=name and admin_accounts.credential(body.username):
                    raise HTTPException(409,'该管理员用户名已存在')
                state=admin_password_sync.read(c,admin_password_sync.SETTING,{})
                if state.get('pending') and not new_hash:
                    raise HTTPException(409,'请先用相同的新密码完成待确认的同步')
                if new_hash and state.get('binding'):
                    admin_password_sync.synchronize(c,state,body,new_hash)
                    admin_password_sync.write(c,admin_password_sync.SETTING,{'binding':state['binding']})
                    synced=True
                if body.username!=name:
                    previous_email=admin_password_sync.read(c,'recovery_email:'+name,'')
                    if previous_email:admin_password_sync.write(c,'recovery_email:'+body.username,previous_email)
                    admin_password_sync.write(c,'admin_username',body.username)
                if new_hash:admin_password_sync.write(c,'admin_hash',new_hash)
            c.execute("DELETE FROM sessions WHERE username=%s OR (%s AND coalesce(username,'')='')",(name,name==primary))
            c.execute('DELETE FROM recovery_codes WHERE username=ANY(%s)',([name,body.username],))
            message='Lite 和 Emby 原生管理员密码已同步，Emby 新密码登录已验证' if synced else '管理账号已更新'
            db.audit('security',message,conn=c)
            c.commit()
        return {'ok':True,'emby_password_synced':synced,'message':message}

    @app.post('/api/security/totp/prepare',dependencies=[Depends(admin)])
    def totp_prepare(body:OTPChange,request:Request):
        from . import admin_accounts
        if not admin_accounts.check(request,body.password):raise HTTPException(403,'当前密码不正确')
        secret=base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')
        db.save_setting('totp_pending:'+admin_accounts.current_name(request),seal({'secret':secret,'until':int(time.time())+600}))
        return {'secret':secret,'uri':'otpauth://totp/Jianwei:'+db.setting('admin_username','admin')+'?secret='+secret+'&issuer=Jianwei'}

    @app.post('/api/security/totp/{operation}',dependencies=[Depends(admin)])
    def totp_action(operation:str,body:OTPChange,request:Request):
        from . import admin_accounts
        if not admin_accounts.check(request,body.password):raise HTTPException(403,'当前密码不正确')
        pending=unseal(db.setting('totp_pending:'+admin_accounts.current_name(request),'')) if operation=='enable' else unseal(db.setting(admin_accounts.totp_key(request),''))
        if not pending.get('secret') or pending.get('until',int(time.time())+1)<time.time() or not verify_otp(pending['secret'],body.otp):raise HTTPException(403,'动态验证码不正确或设置已过期')
        if operation not in ('enable','disable'):raise HTTPException(400,'未知操作')
        db.save_setting(admin_accounts.totp_key(request),seal({'secret':pending['secret']}) if operation=='enable' else '')
        db.save_setting('totp_pending:'+admin_accounts.current_name(request),'')
        db.audit('security','已'+('启用' if operation=='enable' else '关闭')+'管理动态验证码')
        return {'ok':True}

    @app.post('/api/search/resources',dependencies=[Depends(admin)])
    def search_resources(body:Search):return content_search(body)

    @app.get('/api/search/metadata',dependencies=[Depends(admin)])
    def search_metadata(q:str='',kind:str='tv',source:str='tmdb'):
        from . import catalog
        return catalog.search(q,kind,source)
    @app.get('/api/search/providers',dependencies=[Depends(admin)])
    def search_providers():
        from . import catalog
        return {'items':catalog.available()}
    class Auxiliary(BaseModel):
        source:str
        media_id:str
        kind:str='tv'
    @app.post('/api/search/resolve',dependencies=[Depends(admin)])
    def resolve_metadata(body:Auxiliary):
        from . import catalog
        return catalog.resolve_aux(body.source,body.media_id,body.kind)
    @app.get('/api/metadata/providers',dependencies=[Depends(admin)])
    def metadata_providers():
        from .providers import CATALOG
        rows=db.connectors(enabled=False)
        return {'items':[dict(kind=kind,**data,connections=[{'id':r['id'],'name':r['name'],'enabled':r['enabled'],'health':r['health'],'configured':bool(r['secret']) or kind in ('bangumi','tvmaze','openlibrary','musicbrainz')} for r in rows if r['kind']==kind]) for kind,data in CATALOG.items()], 'fallback':['TMDB 对应图片角色','手工绑定的辅助资料源','限量提取真实首帧','横竖版备用图；清晰标明非原始剧照']}

    @app.post('/api/metadata/providers/enable-public',dependencies=[Depends(admin)])
    def enable_public_metadata():
        from .providers import public_defaults
        public_defaults();db.audit('metadata_config','已开启公开 Bangumi、TVmaze、Open Library 与 MusicBrainz')
        return {'ok':True}

    @app.post('/api/search/execute',dependencies=[Depends(admin)])
    def search_execute(body:Execute):
        with db.tx() as c:row=c.execute('SELECT secret FROM search_results WHERE id=%s AND expires_at>now()',(body.result_id,)).fetchone()
        if not row:raise HTTPException(410,'检索结果已过期，请重新搜索')
        data=unseal(row['secret'])
        from .operations import storage_policy,storage_summary
        selected_quality=media.quality(data['candidate']['title'])['resolution']
        selected_source={k:v for k,v in data.get('source_policy',{}).items() if k in ('source_mode','site_ids')}
        chosen_policy=storage_policy(body.policy|selected_source)|{'quality':selected_quality if selected_quality!='unknown' else data['quality'],'upgrade':body.upgrade}
        try:identity=selected_identity(data['identity'],search_scope(data['candidate']),collection_only=body.collection_only)
        except ValueError as error:raise HTTPException(400,str(error)) from None
        if body.subscribe and (identity.get('media_type')!='tv' or not identity.get('season')):raise HTTPException(400,'追新需指定剧集季数')
        if body.collection_only:chosen_policy['collection_only']=True
        candidate=dict(data['candidate'])
        effective=storage_summary(chosen_policy)
        from . import sources
        source=sources.catalog().get(str(candidate['source']))
        if source and source['kind']=='dianying' and not candidate.get('kind'):candidate['kind']='cloud_share'
        if (candidate.get('kind')=='cloud_share' and data['identity'].get('media_type')=='tv'
                and not candidate.get('dian_unlocked') and not search_scope(candidate).get('start')):
            raise HTTPException(409,'分享未列明覆盖集数，请重新检索明确的单集或合集')
        if candidate.get('kind')=='cloud_share' and effective['mode']!='cloud_direct':
            raise HTTPException(400,'当前资源是网盘分享，请选择云端直存；也可返回检索选择其他下载来源')
        mode=sources.delivery_mode(source,candidate,{'mode':effective['mode'],'_storage_inherited':effective['inherited']})
        if source and candidate.get('kind')!='cloud_share' and not mode:
            raise HTTPException(400,'当前资源需要下载器，请选择本地保留或先下后传')
        if source and sources.reason(source):raise HTTPException(409,sources.reason(source))
        if mode and mode!=effective['mode']:
            chosen_policy.update(mode=mode,delete_after_upload=mode=='upload_then_delete')
        if candidate.get('url'):candidate['url_secret']=seal({'url':candidate.pop('url')})
        marker=str(body.result_id)
        with db.tx() as c:
            # Subscription polling locks the subscription before creating an
            # episode job. Keep the same lock order when a search does both.
            subscription_id=None
            if body.subscribe:
                from .subscription_plan import save
                ident=dict(identity);start=ident.pop('episode',ident.get('episode_start',1))
                if body.collection_only and identity.get('episode'):ident.update(episode_start=start,episode_end=start)
                elif not body.collection_only:ident.pop('episode_start',None);ident.pop('episode_end',None)
                sid=uuid.uuid5(uuid.NAMESPACE_URL,'jianwei-subscription:'+media.asset_key(ident))
                subscription_id,_=save(c,sid,data['title'],ident,chosen_policy|{'start_episode':start,
                    'subscription_mode':'collection' if body.collection_only else 'episodes',
                    'source_mode':'prefer','site_ids':[candidate['source']]},True)
            job=workflow.create_job(data['title'],identity,chosen_policy,conn=c,recheck_completed=True,
                context={'selected_candidate':candidate,'manual_run':True,'search_result_id':marker})
            submitted=job['state']=='searching' and job['context'].get('search_result_id')==marker
            if submitted:db.audit('manual_execute','已选定资源站点候选，仍先核实已有资源',job['id'],conn=c)
        message='已排队，先核实已有资源' if submitted else '已关联同媒体任务，保留原任务及来源'
        return {'id':job['id'],'state':job['state'],'subscription_id':subscription_id,
                'storage':storage_summary({k:job['policy'][k] for k in ('mode','primary_account','account_ids') if k in job['policy']}),'message':message}

    @app.post('/api/jobs/{jid}/attach',dependencies=[Depends(admin)])
    def job_attach(jid:uuid.UUID,body:Attach):return attach(jid,body)

    @app.post('/api/resources/{rid}/organize',dependencies=[Depends(admin)])
    def resource_organize(rid:uuid.UUID):
        from .recognition import queue_resource
        return queue_resource(rid)

    def execute_job(jid:uuid.UUID,source_selection=None):
        with db.tx() as c:
            job=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(jid,)).fetchone()
            if not job:raise HTTPException(404,'任务不存在')
            if job['state'] in ('completed','cancelled','failed'):raise HTTPException(409,'任务已结束，请新建任务或在Lite重试求片')
            if job['cancel_requested'] or job['archived_at']:raise HTTPException(409,'任务已取消或移入回收站，不能执行')
            linked=c.execute('SELECT status FROM requests WHERE job_id=%s',(jid,)).fetchall()
            if linked and not any(x['status'] in ('accepted','downloading') for x in linked):raise HTTPException(409,'Lite已结束或撤回此求片，不能继续执行')
            state=job['context'].get('_resume_state','searching') if job['state']=='blocked' else job['state']
            if source_selection is not None:
                from . import sources
                selected=sources.normalize(job['policy']|source_selection)
                changes={k:selected[k] for k in ('source_mode','site_ids')}
                if any(job['policy'].get(k)!=v for k,v in changes.items()):
                    if state!='searching' or job.get('lease_until') and job['lease_until'].timestamp()>time.time() or any(job['context'].get(k) for k in ('selected_candidate','candidate','torrent_hash','dian_feed_id')):
                        raise HTTPException(409,'任务已开始检索或下单，不能覆盖下载源；请结束原任务后重试，避免重复下载与保种冲突')
                    if any(sid not in sources.catalog() for sid in changes['site_ids']):raise HTTPException(409,'所选下载来源已移除，请刷新后重新选择')
                    c.execute('UPDATE jobs SET policy=policy||%s WHERE id=%s',(Jsonb(changes),jid))
                    db.audit('request_source','求片下载来源已明确选择；仍执行分享率、暂停、季集和容量保护',jid,changes,conn=c)
            c.execute("UPDATE jobs SET state=%s,next_run=now(),attempt=0,last_error=%s,context=(context-'subscription_scope_excluded'-'subscription_check_only')||%s WHERE id=%s",(state,'',Jsonb({'manual_run':True,'dispatch_hold':False,'execution_confirmed':True}),jid))
            if job['context'].get('dian_feed_id'):
                fid=uuid.UUID(job['context']['dian_feed_id'])
                c.execute("UPDATE feeds SET manual_requested=(config->>'intake_scan_complete' IS DISTINCT FROM 'true'),next_run=now() WHERE id=%s AND config->>'deleted' IS DISTINCT FROM 'true'",(fid,))
                c.execute("UPDATE feed_entries SET manual_run=true,next_run=now() WHERE feed_id=%s AND state IN ('pending','transferring')",(fid,))
        db.audit('manual_execute','已提交立即执行，仍遵守账号限速和容量限制',jid)
        return {'ok':True}

    @app.post('/api/jobs/{jid}/execute',dependencies=[Depends(admin)])
    def job_execute(jid:uuid.UUID):return execute_job(jid)

    @app.post('/api/requests/{key}/execute',dependencies=[Depends(admin)])
    def request_execute(key:str,body:RequestExecution|None=None):
        from . import tracking
        with db.tx() as c:request=c.execute('SELECT * FROM requests WHERE require_key=%s',(key,)).fetchone()
        if not request or not request['job_id']:raise HTTPException(409,'请求尚未审核或缺少已确认的 TMDB / TVDB 编号')
        if request['status'] not in ('accepted','downloading') or request['archived_at']:raise HTTPException(409,'求片已结束或删除，不能执行')
        selection=body.model_dump(mode='json',exclude_none=True) if body else {}
        return execute_job(request['job_id'],selection or None)

    @app.post('/api/jobs/{jid}/{action}',dependencies=[Depends(admin)])
    def archive_job(jid:uuid.UUID,action:str):
        if action not in ('archive','restore'):raise HTTPException(404,'未知操作')
        with db.tx() as c:
            job=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(jid,)).fetchone()
            if not job or job['state'] not in workflow.TERMINAL:raise HTTPException(409,'只能清理已结束任务的记录')
            if c.execute('SELECT 1 FROM outbox WHERE job_id=%s AND sent_at IS NULL',(jid,)).fetchone():raise HTTPException(409,'状态回执尚未完成，请稍后清理')
            c.execute('UPDATE jobs SET archived_at='+('now()' if action=='archive' else 'NULL')+' WHERE id=%s',(jid,))
            db.audit('record_cleanup','任务记录'+('已移至回收站' if action=='archive' else '已恢复')+'；媒体文件保留',jid,conn=c)
        return {'ok':True}

    @app.get('/api/operations',dependencies=[Depends(admin)])
    def operations(kind:str='',archived:bool=False,page:int=1,q:str='',state:str=''):
        page=max(1,min(page,100000));where="(%s='' OR kind=%s) AND (archived_at IS NOT NULL)=%s AND title ILIKE %s AND (%s='' OR state=%s)";args=(kind,kind,archived,'%'+q[:200]+'%',state,state)
        with db.tx() as c:
            rows=c.execute('SELECT * FROM media_operations WHERE '+where+' ORDER BY created_at DESC LIMIT 30 OFFSET %s',args+((page-1)*30,)).fetchall()
            total=c.execute('SELECT count(*) AS n FROM media_operations WHERE '+where,args).fetchone()['n']
        return {'items':rows,'total':total,'page':page,'page_size':30}

    @app.post('/api/operations/{oid}/{action}',dependencies=[Depends(admin)])
    def operation_archive(oid:uuid.UUID,action:str,confirmation:str=''):
        if action not in ('archive','restore','purge'):raise HTTPException(400,'未知操作')
        if action=='purge' and confirmation!='清理记录':raise HTTPException(400,'请确认永久清理处理记录')
        with db.tx() as c:
            row=c.execute('SELECT state,archived_at FROM media_operations WHERE id=%s FOR UPDATE',(oid,)).fetchone()
            if not row:raise HTTPException(404,'处理记录不存在')
            if row['state'] not in ('completed','failed','skipped'):raise HTTPException(409,'运行中的处理记录不能清理')
            if action=='purge':
                if not row['archived_at']:raise HTTPException(409,'请先归档处理记录')
                c.execute('DELETE FROM media_operations WHERE id=%s',(oid,))
            else:c.execute('UPDATE media_operations SET archived_at='+('now()' if action=='archive' else 'NULL')+' WHERE id=%s',(oid,))
            db.audit('operation_record',{'archive':'归档','restore':'恢复','purge':'永久清理'}[action]+'处理记录；不删除资源、元数据及映射',oid,conn=c)
        return {'ok':True}

    @app.delete('/api/jobs/{jid}',dependencies=[Depends(admin)])
    def purge_job(jid:uuid.UUID):
        with db.tx() as c:
            job=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(jid,)).fetchone()
            if not job or not job['archived_at'] or job['state'] not in workflow.TERMINAL:raise HTTPException(409,'请先将已结束任务移至回收站')
            if c.execute('SELECT 1 FROM outbox WHERE job_id=%s AND sent_at IS NULL',(jid,)).fetchone():raise HTTPException(409,'仍有未完成的状态回执')
            c.execute('DELETE FROM outbox WHERE job_id=%s',(jid,))
            c.execute('DELETE FROM cleanup_receipts WHERE job_id=%s',(jid,))
            c.execute('UPDATE requests SET job_id=NULL,job_record_state=%s,job_record_id=%s WHERE job_id=%s',(job['state'],jid,jid))
            c.execute('UPDATE feed_entries SET job_id=NULL WHERE job_id=%s',(jid,))
            c.execute('DELETE FROM jobs WHERE id=%s',(jid,))
            db.audit('record_purge','已永久清理归档任务的队列记录；媒体文件、资源映射与元数据保留',jid,conn=c)
        return {'ok':True}

    @app.get('/api/gateway/status',dependencies=[Depends(admin)])
    def gateway_status():
        with db.tx() as c:
            leases=c.execute("SELECT connector_id,item_id,state,count(*) AS viewers,max(expires_at) AS expires_at FROM playback_leases WHERE expires_at>now() GROUP BY connector_id,item_id,state").fetchall()
            hot=c.execute("SELECT item_id,count(DISTINCT viewer) AS viewers FROM playback_leases WHERE expires_at>now() AND state='playing' GROUP BY item_id ORDER BY viewers DESC LIMIT 20").fetchall()
        with db.tx() as c:
            loads=c.execute("SELECT c.id,(SELECT count(*) FROM playback_starts s WHERE s.connector_id=c.id AND s.created_at>now()-coalesce((c.config->>'play_window_seconds')::int,60)*interval '1 second') AS starts,(SELECT count(*) FROM account_leases a WHERE a.connector_id=c.id AND a.scope='download' AND a.expires_at>now()) AS downloads,(SELECT count(*) FROM account_leases a WHERE a.connector_id=c.id AND a.scope LIKE 'probe:%%' AND a.expires_at>now()) AS probes,(SELECT count(*) FROM proxy_transfers t WHERE t.connector_id=c.id AND t.expires_at>now()) AS transfers FROM connectors c WHERE c.kind='openlist'").fetchall()
            active_transfers=c.execute('SELECT count(*) AS count FROM proxy_transfers WHERE expires_at>now()').fetchone()['count']
        from .scheduling import PROFILES,profile
        from .mirror_directories import snapshot
        return {'directory_pool':snapshot(),'account_load':loads,'active_transfers':active_transfers,'leases':leases,'hot':hot,'profiles':[profile(k) for k in PROFILES],'settings':db.setting('gateway_policy',{'overflow':'retry','retry_after':10,'hot_threshold':3,'max_replicas':3,'auto_replicate':False})}

    @app.put('/api/gateway/accounts/{cid}',dependencies=[Depends(admin)])
    def gateway_account(cid:uuid.UUID,body:GatewaySettings):
        if body.mirror_empty_directories==1:raise HTTPException(400,'空目录储备请选择0自动或2–24个')
        if body.reserved_slots>=body.max_concurrent:raise HTTPException(400,'预留槽位必须小于总播放槽位')
        total=body.max_concurrent-body.reserved_slots
        if total<1 or body.playback_limit is not None and body.playback_limit>total or body.background_limit is not None and body.background_limit>total:raise HTTPException(400,'可用总槽位至少1，播放/后台各自上限不能超过可用总槽位')
        if body.probe_limit is not None and body.probe_limit>min(total,body.background_limit or total):raise HTTPException(400,'资料探测上限不能超过共享后台上限')
        with db.tx() as c:current=c.execute("SELECT * FROM connectors WHERE id=%s AND kind='openlist'",(cid,)).fetchone()
        if not current:raise HTTPException(404,'网盘账号不存在')
        if body.native_id_links and current['config'].get('driver')!='115 Cloud':raise HTTPException(409,'稳定编号取源目前仅适用于已验证的115 Cloud驱动')
        from .tv_playback import only_proxy
        if body.delivery_mode in ('direct','auto') and (not current['config'].get('redirect_compatible') or only_proxy(current['config'])):
            raise HTTPException(409,'请先用该账号的样本完成302直链验证，再选择包含直链的策略')
        if body.delivery_mode is not None:body.stream_proxy_enabled=body.delivery_mode in ('proxy','auto')
        proxy_result={}
        if body.stream_proxy_enabled is not None and body.stream_proxy_enabled!=bool(current['config'].get('stream_proxy_enabled')):
            from . import cloud
            try:proxy_result=cloud.sync_stream_proxy(cid,body.stream_proxy_enabled)
            except Exception:raise HTTPException(409,'未能同步挂载的原生代理能力，账号开关未保存；请检查授权和挂载') from None
        cfg={'mirror_trigger':body.mirror_trigger,'play_max_concurrent':body.max_concurrent,'play_reserved_slots':body.reserved_slots,'background_reserved_slots':body.background_reserved_slots,'play_window_seconds':body.window_seconds,'play_max_starts':body.max_starts,'weight':body.weight,'link_ttl':body.link_ttl}
        if body.mirror_empty_directories is not None:cfg['mirror_empty_directories']=body.mirror_empty_directories
        cfg|={'playback_limit':body.playback_limit or min(total,int(current['config'].get('playback_limit',total))),'background_limit':body.background_limit or min(total,int(current['config'].get('background_limit',1)))}
        if body.probe_limit is not None:cfg['probe_limit']=body.probe_limit
        if body.native_id_links is not None:cfg['native_id_links']=body.native_id_links
        if body.relay_max_transfers is not None:cfg['relay_max_transfers']=body.relay_max_transfers
        if body.relay_limit_kib is not None:
            if 0<body.relay_limit_kib<256:raise HTTPException(400,'网盘每路限速至少2.1 Mbps，或填0沿用全局')
            cfg['relay_limit_kib']=body.relay_limit_kib
        for key in ('interval_seconds','concurrency'):
            if getattr(body,key) is not None:cfg[key]=getattr(body,key)
        if body.stream_proxy_enabled is not None:cfg['stream_proxy_enabled']=body.stream_proxy_enabled
        if body.delivery_mode is not None:cfg['delivery_mode']=body.delivery_mode
        elif body.stream_proxy_enabled is not None:cfg['delivery_mode']='proxy' if body.stream_proxy_enabled else 'direct' if current['config'].get('redirect_compatible') else 'off'
        with db.tx() as c:
            if not c.execute("UPDATE connectors SET config=config||%s WHERE id=%s AND kind='openlist' RETURNING id",(Jsonb(cfg),cid)).fetchone():raise HTTPException(404,'网盘账号不存在')
            if any(cfg.get(key,current['config'].get(key))!=current['config'].get(key) for key in ('delivery_mode','stream_proxy_enabled','native_id_links','link_ttl')):
                c.execute('DELETE FROM link_cache WHERE connector_id=%s',(cid,))
            db.audit('gateway_config','已更新账号播放槽位、时间窗口与权重；不改变驱动接口并发',cid,conn=c)
        return {'ok':True,**proxy_result}
