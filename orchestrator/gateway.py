"""独立请求级择盘网关；鉴权与真实播放回传归旧后台。"""
import hashlib
import mimetypes
import hmac
import re
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit,urljoin

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import RedirectResponse,Response
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb
from . import config, db, play_capacity
from .adapters import OpenList, UpstreamError, Deferred,DirectFileDenied,CloudObjectMissing
from .security import digest, endpoint, seal, unseal, playback_dns
from . import stream_proxy,drive_capabilities
from .network_pool import range_client

def shared_secret():
    return unseal(db.setting('gateway_secret','')).get('token','')

@asynccontextmanager
async def lifespan(app):
    db.migrate()
    yield

app=FastAPI(title='见微播放调度网关',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)

class Resolve(BaseModel):
    emby_item_id: str=Field(min_length=1,max_length=100,pattern=r'^[A-Za-z0-9_-]+$')
    ua: str=Field(default='',max_length=1000)
    ip: str=Field(default='',max_length=100)
    method: str=Field(default='GET',pattern=r'^(GET|HEAD)$')
    viewer: str=Field(default='',max_length=64,pattern=r'^[a-f0-9]*$')
    media_source_id:str=Field(default='',max_length=100,pattern=r'^[A-Za-z0-9_-]*$')
    source_item_id:str=Field(default='',max_length=100,pattern=r'^[A-Za-z0-9_-]*$')

def _reserve(connector,item_id,viewer,media_source_id='',resource_id=None):
    """同账号事务串行分配；API 并发和实际播放槽位分别计算。"""
    from . import play_capacity
    with db.tx() as c:
        account=c.execute('SELECT config,enabled,circuit_until FROM connectors WHERE id=%s FOR UPDATE',(connector,)).fetchone()
        # choose() may hold a snapshot taken just before an administrator starts
        # removing an account. Check the locked current row before leasing it.
        if not account or not account['enabled'] or account['config'].get('deleting') or account['config'].get('deleted') or account['config'].get('playback_enabled') is False:
            return False
        if account['circuit_until'] and account['circuit_until'].timestamp()>time.time():return False
        if resource_id and not c.execute('SELECT 1 FROM resources WHERE id=%s AND connector_id=%s AND available AND retired_at IS NULL AND (expires_at IS NULL OR expires_at>now()) FOR UPDATE',(resource_id,connector)).fetchone():return False
        cfg=account['config']
        own=c.execute('SELECT * FROM playback_leases WHERE viewer=%s AND item_id=%s FOR UPDATE',(viewer,item_id)).fetchone()
        live=own and str(own['connector_id'])==str(connector) and own['expires_at']>c.execute('SELECT now() AS n').fetchone()['n']
        if live:
            # Same-source URL renewal is not a seek. A source switch gets
            # its own stabilization window even on an existing account.
            c.execute("""UPDATE playback_leases SET media_source_id=%s,expires_at=greatest(expires_at,now()+interval '90 seconds'),
                intake_hold_until=CASE WHEN media_source_id<>%s THEN now()+interval '45 seconds' ELSE intake_hold_until END,
                updated_at=now() WHERE viewer=%s AND item_id=%s""",(media_source_id,media_source_id,viewer,item_id))
            return True
        # Switching a player before a start event must not leave its previous
        # unconfirmed URL occupying the only account slot for ninety seconds.
        # Leases backed by actual playback events remain authoritative.
        c.execute("""DELETE FROM playback_leases l WHERE connector_id=%s AND viewer=%s AND item_id<>%s
            AND state='reserved' AND (delivery<>'proxy' OR NOT EXISTS(
                SELECT 1 FROM proxy_transfers t WHERE t.viewer=l.viewer AND t.connector_id=l.connector_id
                    AND t.expires_at>now()))""",(connector,viewer,item_id))
        starts=c.execute("SELECT count(*) AS n FROM playback_starts WHERE connector_id=%s AND created_at>now()-%s*interval '1 second'",(connector,int(cfg.get('play_window_seconds',60)))).fetchone()['n']
        capacity,play_limit,_=play_capacity.limits(cfg)
        used=play_capacity.usage(c,connector)
        if starts>=int(cfg.get('play_max_starts',30)) or used['playing']>=play_limit:return False
        # The background lease can end between SQL statements. Use the same
        # observation for capacity and for deciding whether playback must wait.
        if used['playing']+used['background']>=capacity:
            if used['background'] and used['playing']<capacity:
                play_capacity.demand(c,connector,viewer,item_id)
                return None
            return False
        play_capacity.clear(c,connector,viewer,item_id)
        c.execute("""INSERT INTO playback_leases(viewer,item_id,connector_id,media_source_id,expires_at)
            VALUES(%s,%s,%s,%s,now()+interval '90 seconds') ON CONFLICT(viewer,item_id) DO UPDATE SET
            connector_id=excluded.connector_id,media_source_id=excluded.media_source_id,state='reserved',delivery='',
            intake_hold_until=NULL,last_position_ticks=NULL,last_position_at=NULL,created_at=now(),updated_at=now(),expires_at=excluded.expires_at""",
            (viewer,item_id,connector,media_source_id))
        c.execute('INSERT INTO playback_starts(connector_id,item_id) VALUES(%s,%s)',(connector,item_id))
        return True

def reserve(connector,item_id,viewer,media_source_id='',resource_id=None,wait_background=True):
    # A background reader must close before its capacity is handed to playback.
    # Never delete its lease speculatively or overbook a single-channel account.
    from .play_deadline import remaining
    left=remaining()
    deadline=time.monotonic()+min(5,max(0,left-.5) if left is not None else 5)
    while True:
        result=_reserve(connector,item_id,viewer,media_source_id,resource_id)
        if result is not None:return result
        if not wait_background:return None
        if time.monotonic()>=deadline:return False
        time.sleep(.15)


def release(connector,item_id,viewer):
    with db.tx() as c:
        # A failed new link must not erase a lease backed by real Emby playing
        # events. Existing transfers are released by stop events or expiry.
        c.execute("DELETE FROM playback_leases WHERE connector_id=%s AND item_id=%s AND viewer=%s AND state='reserved' AND delivery=''",(connector,item_id,viewer))

def verified_direct_url(target,ua):
    """Resolve a bounded CDN chain without sending account credentials."""
    with range_client() as client:
        for _ in range(4):
            if hasattr(client,'cookies'):client.cookies.clear()
            if urlsplit(target).scheme!='https':raise UpstreamError('直链跳转不是HTTPS')
            endpoint(target)
            from .play_deadline import timeout
            bounded=timeout()
            with client.stream('GET',target,headers={'User-Agent':ua,'Range':'bytes=0-0','Accept-Encoding':'identity'},**({'timeout':bounded} if bounded else {})) as response:
                if response.status_code in (301,302,303,307,308):
                    if not response.headers.get('location'):raise UpstreamError('直链缺少跳转地址')
                    target=urljoin(target,response.headers['location']);continue
                if response.status_code in (401,403):raise DirectFileDenied(response.status_code)
                if response.status_code not in (200,206):raise UpstreamError('候选直链探测失败',response.status_code,120)
                kind=response.headers.get('content-type','').lower()
                stream=response.iter_bytes(chunk_size=1)
                first=next(stream,b'')
                if any(t in kind for t in ('text/html','application/json','mpegurl')) or not first:
                    raise UpstreamError('候选链接不是有效的原文件字节流')
                # Complete an honest one-byte Range response so its TCP/TLS
                # connection can be reused. Never drain a server's full video.
                if response.status_code==206 and response.headers.get('content-length')=='1':
                    if next(stream,b''):raise UpstreamError('上游单字节范围响应长度不符')
                return target
    raise UpstreamError('网盘直链跳转次数超过限制')

def same_playback_file(a,b):
    """Only verified exact replicas can shorten timeouts or resume a failed stream."""
    sha=a.get('provider_hash','')
    return bool(a.get('verified_at') and b.get('verified_at') and re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}',sha)
                and sha==b.get('provider_hash') and a['size']==b['size']
                and a['emby_source_id']==b['emby_source_id'])


def choose(item_id,ua,ip,viewer='',enforce=True,media_source_id='',delivery=False,method='GET',connector_id=None,source_item_id='',route_mode='auto',warming=False,open_relay=None,local_proxy='',*,connector_ids=(),admit_direct=None):
    from .play_deadline import budget,SlowResolution
    try:
        with budget(),playback_dns():return _choose(item_id,ua,ip,viewer,enforce,media_source_id,delivery,method,connector_id,source_item_id,route_mode=route_mode,warming=warming,open_relay=open_relay,local_proxy=local_proxy if route_mode=='direct' else '',connector_ids=connector_ids,admit_direct=admit_direct)
    except SlowResolution:raise HTTPException(503,'网盘直链签发暂慢，请稍后重试；没有回退到VPS视频代理',headers={'Retry-After':'2'}) from None

def new_ready_mapping(item_id,media_source_id,known):
    with db.tx() as c:
        return bool(c.execute("SELECT 1 FROM resources r JOIN connectors a ON a.id=r.connector_id WHERE r.emby_item_id=%s AND (%s='' OR r.emby_source_id=%s) AND NOT(r.id=ANY(%s)) AND r.available AND r.retired_at IS NULL AND NOT r.labels ?| array['invalid_media','content_changed','library_detached'] AND r.verified_at IS NOT NULL AND (r.expires_at IS NULL OR r.expires_at>now()) AND a.enabled AND a.config->>'playback_enabled' IS DISTINCT FROM 'false' AND a.config->>'redirect_compatible'='true' AND (a.circuit_until IS NULL OR a.circuit_until<now()) LIMIT 1",(item_id,media_source_id,media_source_id,known)).fetchone())

def _choose(item_id,ua,ip,viewer='',enforce=True,media_source_id='',delivery=False,method='GET',connector_id=None,source_item_id='',_spillover_waited=False,_mapping_refreshed=False,route_mode='auto',warming=False,open_relay=None,local_proxy='',_repair_attempted=False,*,connector_ids=(),admit_direct=None):
    from . import disc
    if source_item_id and not media_source_id:raise HTTPException(400,'指定版本属主时必须包含准确来源ID')
    from .tv_playback import only_proxy
    policy_settings=db.setting('gateway_policy',{})
    redirect_only=bool(policy_settings.get('redirect_only')) or route_mode=='direct'
    viewer=viewer or digest(ip+'\0'+ua)
    allowed=[connector_id] if connector_id is not None else list(connector_ids) or None
    with db.tx() as c:
        rows=c.execute("""SELECT r.*,c.config,c.secret,c.health,c.failures,c.enabled,c.circuit_until
            FROM resources r JOIN connectors c ON c.id=r.connector_id WHERE r.emby_item_id=%s
            AND (%s='' OR r.emby_source_id=%s) AND (%s::uuid[] IS NULL OR r.connector_id=ANY(%s::uuid[]))
            AND r.available AND r.retired_at IS NULL AND NOT r.labels ?| array['invalid_media','content_changed','library_detached'] AND (r.expires_at IS NULL OR r.expires_at>now())
            AND c.enabled AND (c.circuit_until IS NULL OR c.circuit_until<now())
            ORDER BY c.failures,r.mapping_version DESC LIMIT 20""",(source_item_id or item_id,media_source_id,media_source_id,allowed,allowed)).fetchall()
    if not media_source_id and any(r['labels'].get('primary_source') for r in rows):
        rows=[r for r in rows if r['labels'].get('primary_source')]
    recovery_scope=''
    if open_relay and enforce and method=='GET' and (not allowed or len(allowed)>1) and viewer and route_mode!='direct':
        recovery_scope=stream_proxy.recovery_scope(viewer,item_id,media_source_id)
        interrupted=stream_proxy.interrupted_origins(recovery_scope,source_item_id or item_id,media_source_id)
        if interrupted:
            excluded={r['connector_id'] for r in interrupted}
            rows=[r for r in rows if r['connector_id'] not in excluded and same_playback_file(interrupted[0],r)]
            if not rows:raise HTTPException(503,'原流中断，已验证的同文件副本暂不可用',headers={'Retry-After':'2'})
    if method!='HEAD' and enforce:
        from . import primary_lifecycle
        primary_lifecycle.touch(rows)
    prepare_after_link=False
    if enforce and method!='HEAD' and not allowed and route_mode!='proxy':
        from . import dynamic_mirrors,replicas
        eligible=[r for r in rows if not r['labels'].get('disc_image') and r['config'].get('redirect_compatible') and drive_capabilities.mode(r['config']) in ('direct','auto')]
        # A background reader can yield through reserve()'s existing foreground
        # demand protocol. Do not spend the whole copy wait before asking that
        # reader to close, leaving no budget to sign the available origin URL.
        mirror_policy=replicas.policy() if eligible else None
        dynamic=bool(mirror_policy and mirror_policy['dynamic_enabled'])
        ready=dynamic and dynamic_mirrors.ready_capacity(rows,viewer,allow_background=True)
        # With a usable origin slot, first resolve its link. Publishing a copy
        # demand here races this very request for the single account API slot.
        # Full-pool demands still start immediately and wait for a ready copy.
        preparing=dynamic and dynamic_mirrors.request(eligible,viewer,client={'ua':ua,'ip':ip,'item_id':item_id},
                                                     plan_only=ready,policy=mirror_policy)
        prepare_after_link=bool(ready and preparing)
        if preparing and not _spillover_waited and not ready:
            from .play_deadline import remaining
            dynamic_mirrors.request([r for r in rows if r['config'].get('redirect_compatible') and drive_capabilities.mode(r['config']) in ('direct','auto')],viewer,urgent=True,client={'ua':ua,'ip':ip,'item_id':item_id})
            seconds=min(18,int(policy_settings.get('spillover_wait_seconds',0)))
            until=time.monotonic()+min(seconds,max(0,(remaining() or 19)-1))
            known=[r['id'] for r in rows]
            # Wait only on a local verified mapping; never call copy APIs in the
            # HTTP request. A slow transfer cannot exhaust the playback budget.
            while time.monotonic()<until:
                if dynamic_mirrors.ready_capacity(rows,viewer):
                    return _choose(item_id,ua,ip,viewer,enforce,media_source_id,delivery,method,connector_id,source_item_id,True,route_mode=route_mode,open_relay=open_relay,local_proxy=local_proxy,_repair_attempted=_repair_attempted,connector_ids=connector_ids,admit_direct=admit_direct)
                ready=new_ready_mapping(source_item_id or item_id,media_source_id,known)
                if ready:return _choose(item_id,ua,ip,viewer,enforce,media_source_id,delivery,method,connector_id,source_item_id,True,route_mode=route_mode,open_relay=open_relay,local_proxy=local_proxy,_repair_attempted=_repair_attempted,connector_ids=connector_ids,admit_direct=admit_direct)
                time.sleep(.2)
    available=[]
    for row in rows:
        if row['config'].get('playback_helper_for') or row['config'].get('playback_enabled') is False:continue
        policy=drive_capabilities.mode(row['config'])
        direct=route_mode!='proxy' and policy in ('direct','auto') and row['config'].get('redirect_compatible',False) and not only_proxy(row['config']) and row['health'].get('direct_backoff_until',0)<=time.time()
        proxy=delivery and not redirect_only and policy in ('proxy','auto') and row['config'].get('stream_proxy_enabled',False)
        if row['labels'].get('disc_image'):
            direct=False;proxy=proxy and disc.projection(row) is not None
        if not direct and not proxy:continue
        available.append((row,direct,proxy))
    loads={}
    if available:
        ids=list({row['connector_id'] for row,_,_ in available})
        with db.tx() as c:
            loads={load['connector_id']:load for load in c.execute("""SELECT a.connector_id,p.n+b.n AS n,p.sticky
                FROM unnest(%s::uuid[]) AS a(connector_id)
                CROSS JOIN LATERAL (SELECT count(*) AS n,bool_or(item_id=%s AND viewer=%s) AS sticky
                    FROM playback_leases WHERE connector_id=a.connector_id AND expires_at>now()) AS p
                CROSS JOIN LATERAL (SELECT count(*) AS n FROM account_leases WHERE connector_id=a.connector_id
                    AND (scope='download' OR scope LIKE 'probe:%%') AND expires_at>now()) AS b""",(ids,item_id,viewer))}
    candidates=[]
    for row,direct,proxy in available:
        load=loads[row['connector_id']]
        count=load['n']
        capacity=max(1,int(row['config'].get('play_max_concurrent',2))-int(row['config'].get('play_reserved_slots',0)))
        weight=float(row['config'].get('weight',1))/(1+4*count/capacity+row['failures']*3+row['health'].get('latency_ms',0)/1000)
        for mode in (['redirect'] if direct else [])+(['proxy'] if proxy else []):
            # Delivery class precedes affinity: a sticky proxy must never win
            # over a healthy direct replica on another account.
            candidates.append(((mode=='redirect',bool(load['sticky']),weight),row,mode))
    candidates.sort(key=lambda x:x[0],reverse=True)
    capacity=False;denied=False;slow=False;missing=False
    viewer=viewer or digest(ip+'\0'+ua)
    # Try all already-ready accounts before waiting for background I/O on one.
    # A slow background lease must not hide an immediately free equivalent copy.
    immediate_count=len(candidates)
    relay_failed=None
    short_link_failed=None
    for index,(score,r,mode) in enumerate(candidates):
        from .play_deadline import budget,remaining,SlowResolution
        try:remaining()
        except SlowResolution:slow=True;break
        if relay_failed and (r['connector_id']==relay_failed['connector_id'] or not same_playback_file(relay_failed,r)):
            continue
        if short_link_failed and (r['connector_id']==short_link_failed['connector_id'] or not same_playback_file(short_link_failed,r)):
            continue
        alternate=any(other['connector_id']!=r['connector_id'] and same_playback_file(r,other)
                      for _,other,_ in candidates[index+1:immediate_count])
        if method=='HEAD' and r['size']>0 and (mode=='redirect' or r['verified_at']):
            if view:=disc.projection(r):return {'mode':'metadata','size':view['length'],'content_type':disc.FORMATS[view['extension']]}
            return {'mode':'metadata','size':r['size'],'content_type':mimetypes.guess_type(r['path'])[0] or 'application/octet-stream'}
        wait_background=index>=immediate_count or immediate_count==1
        admitted=reserve(r['connector_id'],item_id,viewer,r['emby_source_id'],r['id'],wait_background=wait_background) if enforce else True
        if not admitted:
            capacity=True
            if admitted is None and index<immediate_count:candidates.append((score,r,mode))
            if not allowed and route_mode!='proxy':
                # Re-check after the serialized admission decision. Concurrent
                # requests can all have observed an empty pool before reserve().
                from . import dynamic_mirrors
                dynamic_mirrors.request([x for x in rows if x['config'].get('redirect_compatible') and drive_capabilities.mode(x['config']) in ('direct','auto')],viewer,urgent=True,client={'ua':ua,'ip':ip,'item_id':item_id})
            continue
        # 缓存隔离至账号、资源、UA、客户端 IP 和映射版本。
        # OpenList proxy references are server-side and never leave Lite. The
        # viewer still receives a separate bound ticket after normal admission.
        from . import link_flight
        key=link_flight.cache_key(r['id'],r['mapping_version'],mode,viewer,ua,ip,local_proxy)
        def result(value):
            if not delivery:return value['url']
            if mode=='redirect':return {'mode':'redirect','url':value['url'],'ttl':30,'link_source':value.get('source','openlist')}
            ticket=value|{'mode':'proxy','expires':int(time.time())+180,'viewer':viewer,'ua':ua,'ip':ip,'resource':str(r['id']),'connector':str(r['connector_id']),'mapping_version':r['mapping_version'],'item':item_id,'system_probe':not enforce,'cache_key':key,'recovery_scope':recovery_scope if alternate else ''}
            return {'mode':'proxy','ticket':seal(ticket),'ttl':30}
        connector={'id':r['connector_id'],'kind':'openlist','config':r['config'],'secret':r['secret']}
        def build():
            try:
                priority=enforce or warming
                from . import cloud_links
                target=None
                if not r['labels'].get('disc_image') and connector['config'].get('native_id_links') and r.get('provider_hash'):
                    stale=False
                    try:
                        # Let the only usable direct source finish its anonymous
                        # Range check after a brief account queue wait. The
                        # equivalent-copy and outer request deadlines still win.
                        options={}
                        seconds=6 if mode=='redirect' and not alternate else 4
                        if local_proxy and mode=='redirect' and not alternate:
                            from .local_signing import LAN_BUDGET
                            seconds+=LAN_BUDGET
                            options['local_proxy']=local_proxy
                        with budget(seconds):
                            target=cloud_links.prepared(r,connector,ua,priority=priority,relay=mode=='proxy',**options)
                    except (UpstreamError,httpx.TransportError) as error:
                        if getattr(error,'status',0) in (401,429):raise
                        # A stale optional hint is not proof that the indexed
                        # native file disappeared. Let the existing path check decide.
                        stale=isinstance(error,(CloudObjectMissing,DirectFileDenied))
                    if target is None and enforce and (stale or cloud_links.PENDING not in r['labels']):
                        cloud_links.queue_hint(r,connector,invalidate=stale)
                if mode=='proxy':
                    if target:
                        return {'url':str(target),'headers':{},'host':urlsplit(target).hostname,'native_relay':True}
                    return OpenList(connector).proxy_link(r['path'],ua,priority=priority)
                source=getattr(target,'source','115-id') if target is not None else 'openlist'
                if target is None:target=OpenList(connector).link(r['path'],ua,priority=priority)
                from .adapters import VerifiedMediaURL
                return {'url':str(target) if isinstance(target,VerifiedMediaURL) else verified_direct_url(target,ua),'source':source}
            except DirectFileDenied:return {'direct_denied':True}
            except CloudObjectMissing:return {'object_missing':True}
            except httpx.TransportError:
                if warming:raise
                return {'temporary_wait':True}
            except Deferred as error:
                from .play_deadline import SlowResolution
                if isinstance(error,SlowResolution) and not warming:return {'temporary_wait':True}
                raise
        try:
            ttl=min(600,max(5,int(r['config'].get('link_ttl',180))))
            if alternate:
                with budget(2.5):value,hit=link_flight.get(key,r['connector_id'],r['mapping_version'],ttl,build)
            else:value,hit=link_flight.get(key,r['connector_id'],r['mapping_version'],ttl,build)
            if value.get('temporary_wait'):
                from .play_deadline import SlowResolution
                raise SlowResolution()
            if value.get('object_missing'):
                missing=True
                if warming:continue
                if enforce:release(r['connector_id'],item_id,viewer)
                with db.tx() as c:
                    changed=c.execute("UPDATE resources SET available=false,missing_since=coalesce(missing_since,now()),mapping_version=mapping_version+1 WHERE id=%s AND path=%s AND available AND retired_at IS NULL RETURNING id",(r['id'],r['path'])).fetchone()
                    if changed:
                        from . import path_repair
                        path_repair.enqueue(r,conn=c)
                        from . import directory_checks
                        from posixpath import dirname
                        directory_checks.request(c,r['connector_id'],dirname(r['path']))
                        c.execute('DELETE FROM link_cache WHERE connector_id=%s',(r['connector_id'],))
                        db.audit('gateway_resource_missing','此版本路径暂未找到，保留原生ID、元数据和强散列用于增量重新定位；账号与其他文件继续可用',r['id'],conn=c)
                continue
            if value.get('direct_denied'):
                denied=True
                if enforce:release(r['connector_id'],item_id,viewer)
                if not hit:db.audit('gateway_file_denied','网盘拒绝此原文件；仅对当前资源和客户端短暂退避',r['id'])
                continue
            if not hit:
                with db.tx() as c:
                    c.execute('UPDATE resources SET verified_at=now() WHERE id=%s',(r['id'],))
                    db.audit('resolve','已签发播放引用；实际播放以 Emby 事件为准',r['id'],{'account':str(r['connector_id']),'mode':mode},conn=c)
            if prepare_after_link:
                try:dynamic_mirrors.request(eligible,viewer,client={'ua':ua,'ip':ip,'item_id':item_id},after_admission=True)
                except Exception:
                    # Optional warming cannot turn an already-proven origin
                    # URL into a failed playback request. A subsequent request
                    # can plan again; no copy success is fabricated here.
                    try:db.audit('mirror_wait','主盘直链已就绪，副本规划暂未完成，后续请求自动复核',r['id'])
                    except Exception:pass
                prepare_after_link=False
            resolved=result(value)
            if mode=='redirect' and enforce and method=='GET':
                drive=(r['connector_id'],r['emby_source_id'],'direct')
                if admit_direct:admit_direct(drive=drive)
                else:
                    with db.tx() as c:play_capacity.delivered(c,viewer,item_id,*drive)
            if mode=='proxy' and open_relay:
                try:
                    resolved['response']=open_relay(resolved['ticket'],alternate)
                    if enforce and resolved['response'].status_code>=400:release(r['connector_id'],item_id,viewer)
                except HTTPException as error:
                    if error.status_code!=503 or not alternate:raise
                    if enforce:release(r['connector_id'],item_id,viewer)
                    relay_failed=r
                    continue
            if enforce and method=='GET' and (value.get('source') in ('115-id','115-sichuan') or value.get('native_relay')):
                from . import path_repair
                try:path_repair.check_played_path(r)
                except Exception:pass
            return resolved|{'cache_hit':hit} if delivery else resolved
        except Exception as e:
            if isinstance(e,HTTPException):
                if enforce:release(r['connector_id'],item_id,viewer)
                raise
            from .play_deadline import SlowResolution
            if isinstance(e,httpx.TransportError):e=SlowResolution()
            auto_fallback=mode=='redirect' and delivery and not redirect_only and drive_capabilities.mode(r['config'])=='auto' and r['config'].get('stream_proxy_enabled') and not isinstance(e,Deferred) and getattr(e,'status',0) not in (401,403,429)
            if enforce and not auto_fallback and not getattr(e,'shared_wait',False):release(r['connector_id'],item_id,viewer)
            if isinstance(e,Deferred):
                if isinstance(e,SlowResolution):
                    slow=True
                    if alternate and short_link_failed is None:short_link_failed=r
                else:capacity=True
                continue
            if warming:continue
            with db.tx() as c:
                if auto_fallback:
                    c.execute('UPDATE connectors SET health=health||%s WHERE id=%s',(Jsonb({'direct_backoff_until':int(time.time())+120}),r['connector_id']))
                    db.audit('gateway_proxy_fallback','直链暂不可用，按已开启策略尝试VPS代理',r['id'],conn=c)
                else:
                    c.execute("UPDATE connectors SET failures=failures+1,circuit_until=now()+interval '120 seconds' WHERE id=%s",(r['connector_id'],))
                    c.execute('DELETE FROM link_cache WHERE connector_id=%s',(r['connector_id'],))
                    db.audit('gateway_failover','候选直链不可用，尝试健康副本',r['id'],{'exception':type(e).__name__,'status':getattr(e,'status',0)},conn=c)
    # A copy can commit between the last 200ms wait observation and this
    # terminal capacity response. Re-read local mappings once in the SAME
    # deadline. Cached, byte-proven replica links need no second cloud call.
    if (capacity or slow) and enforce and method=='GET' and not allowed and not (_mapping_refreshed or relay_failed or short_link_failed):
        from .play_deadline import remaining,SlowResolution
        try:left=remaining()
        except SlowResolution:left=0
        if (left is None or left>.5) and new_ready_mapping(source_item_id or item_id,media_source_id,[r['id'] for r in rows]):
            return _choose(item_id,ua,ip,viewer,enforce,media_source_id,delivery,method,connector_id,source_item_id,True,True,route_mode=route_mode,open_relay=open_relay,local_proxy=local_proxy,_repair_attempted=_repair_attempted,connector_ids=connector_ids,admit_direct=admit_direct)
    if enforce and method=='GET' and not warming and not _repair_attempted and (missing or not rows):
        from . import path_repair
        constraint={'connector_ids':connector_ids} if connector_ids else {}
        if path_repair.playback_repair(source_item_id or item_id,media_source_id,connector_id,**constraint):
            return _choose(item_id,ua,ip,viewer,enforce,media_source_id,delivery,method,connector_id,source_item_id,True,True,
                           route_mode=route_mode,open_relay=open_relay,local_proxy=local_proxy,_repair_attempted=True,connector_ids=connector_ids,admit_direct=admit_direct)
    if relay_failed:raise HTTPException(503,'原视频取流暂不可用，已尝试同文件的已验证副本',headers={'Retry-After':'2'})
    if slow:raise HTTPException(503,'网盘直链签发暂慢，已保留授权；稍后重试或选择健康等价副本',headers={'Retry-After':'2'})
    if missing:raise HTTPException(409,'网盘原路径不可用，已排队核对移动或删除，请稍后重试播放')
    if denied:raise HTTPException(424,'网盘拒绝此文件的原文件直链权限，请检查会员、授权或切换已验证副本；未使用VPS视频代理')
    if capacity:
        headers={'Retry-After':'2'}
        if method=='GET' and pending_native_copy([r['id'] for r in rows]):headers['X-JW-Replica-Pending']='1'
        raise HTTPException(429,'网盘同播、共享槽位或起播频率已达限制，请稍后重试或选择可用副本',headers=headers)
    if rows and not candidates:
        if any(row['labels'].get('disc_image') for row in rows):raise HTTPException(409,'ISO 正片需要已启用的流式代理和代理或自动线路')
        raise HTTPException(409,'当前没有可用302副本；全局仅302策略已关闭VPS视频代理' if redirect_only else '当前副本没有已验证302能力，且未开启流式代理；请配置代理或使用兼容副本/本地留存')
    raise HTTPException(404,'没有已验证可用于 302 的健康副本')

def pending_native_copy(source_ids):
    """A trusted, media-scoped hint; never retry provider bans or a full pool."""
    if not source_ids:return False
    with db.tx() as c:
        rows=c.execute("SELECT a.id,a.config,a.health FROM replica_tasks t JOIN connectors a ON a.id=t.target_id WHERE t.source_id=ANY(%s) AND t.state NOT IN ('completed','failed','expired') AND t.next_run<=now()+interval '5 seconds' AND coalesce((t.context->>'playback_priority_at')::bigint,0)>extract(epoch FROM now())-90 AND t.context->>'method' IN ('share115','cloud115') AND a.enabled AND (a.circuit_until IS NULL OR a.circuit_until<now())",(source_ids,)).fetchall()
        for a in rows:
            cfg=a['config'];health=a['health']
            if cfg.get('playback_enabled') is False or cfg.get('receive_mirror') is False or not cfg.get('redirect_compatible'):continue
            if health.get('ok') is False or health.get('direct_backoff_until',0)>time.time():continue
            used=play_capacity.usage(c,a['id']);_,limit,_=play_capacity.limits(cfg)
            if used['playing']<limit:return True
    return False

@app.get('/health')
def health():
    with db.tx() as c:
        c.execute('SELECT 1')
    return {'ok':True,'version':config.VERSION,'role':'gateway'}

@app.post('/internal/resolve')
def resolve(body:Resolve,x_jw_resolver:str=Header(default='')):
    secret=shared_secret()
    if len(secret)<32 or not hmac.compare_digest(secret,x_jw_resolver):
        raise HTTPException(403,'内部网关验证失败')
    return choose(body.emby_item_id,body.ua,body.ip,body.viewer,body.method!='HEAD',body.media_source_id,delivery=True,method=body.method,source_item_id=body.source_item_id)

@app.post('/internal/proxy')
def proxy(body:stream_proxy.Request,x_jw_resolver:str=Header(default='')):
    secret=shared_secret()
    if len(secret)<32 or not hmac.compare_digest(secret,x_jw_resolver):raise HTTPException(403,'内部网关验证失败')
    return stream_proxy.response(body)

class PlaybackEvent(BaseModel):
    viewer:str=Field(min_length=32,max_length=64,pattern=r'^[a-f0-9]+$')
    item_id:str=Field(min_length=1,max_length=100,pattern=r'^[A-Za-z0-9_-]+$')
    event:str=Field(pattern=r'^(start|progress|stop)$')

@app.post('/internal/playback')
def playback(body:PlaybackEvent,x_jw_resolver:str=Header(default='')):
    secret=shared_secret()
    if len(secret)<32 or not hmac.compare_digest(secret,x_jw_resolver):
        raise HTTPException(403,'内部网关验证失败')
    with db.tx() as c:
        confirmed=play_capacity.event(c,body.viewer,body.item_id,stop=body.event=='stop',seeking=body.event=='start')
        if body.event!='stop':
            from . import hot_pool
            for row in confirmed:hot_pool.record(c,body.viewer,row['item_id'],row['media_source_id'])
    return {'ok':True}

class MediaInfo(BaseModel):
    ids:list[str]=Field(max_length=200)

@app.post('/internal/media-info')
def media_info(body:MediaInfo,x_jw_resolver:str=Header(default='')):
    from . import disc
    secret=shared_secret()
    if len(secret)<32 or not hmac.compare_digest(secret,x_jw_resolver):
        raise HTTPException(403,'内部网关验证失败')
    with db.tx() as c:
        rows=c.execute("SELECT emby_item_id,emby_source_id,size,path,labels,provider_hash,(available AND retired_at IS NULL AND (expires_at IS NULL OR expires_at>now())) AS available FROM resources WHERE emby_item_id=ANY(%s) AND verified_at IS NOT NULL ORDER BY coalesce((labels->>'primary_source')::boolean,false),mapping_version",(body.ids,)).fetchall()
    items={}
    for r in rows:
        entry={'size':r['size'],'extension':r['path'].rsplit('.',1)[-1].lower(),'labels':r['labels'],'available':r['available']}
        if view:=disc.projection(r):entry.update(size=view['length'],extension=view['extension'])
        old=items.setdefault(r['emby_item_id'],{'sources':{}})
        usable=old.get('available',False) or entry['available']
        old.update(entry);old['available']=usable
        if r['emby_source_id']:
            entry=entry|{'available':entry['available'] or old['sources'].get(r['emby_source_id'],{}).get('available',False)}
            old['sources'][r['emby_source_id']]=entry
    return {'items':items}

@app.api_route('/internal/source/{rid}',methods=['GET','HEAD'])
def source(rid:uuid.UUID,request:Request,sig:str=''):
    from . import disc
    secret=shared_secret()
    expected=hmac.new(secret.encode(),str(rid).encode(),hashlib.sha256).hexdigest()
    if len(secret)<32 or not hmac.compare_digest(expected,sig):
        raise HTTPException(403,'无效源引用')
    with db.tx() as c:
        row=c.execute("SELECT emby_item_id,emby_source_id,size,path,connector_id,labels,provider_hash FROM resources WHERE available AND retired_at IS NULL AND (expires_at IS NULL OR expires_at>now()) AND (id=%s OR labels->>'strm_anchor'=%s OR labels->>'replica_of'=%s) ORDER BY (id=%s) DESC LIMIT 1",(rid,str(rid),str(rid),rid)).fetchone()
    if not row or not row['emby_item_id']:
        raise HTTPException(503,'资源尚未映射')
    if request.method=='HEAD' and row['size']>0:
        if view:=disc.projection(row):return Response(headers={'Content-Length':str(view['length']),'Content-Type':disc.FORMATS[view['extension']],'Accept-Ranges':'bytes','Cache-Control':'no-store'})
        return Response(headers={'Content-Length':str(row['size']),'Content-Type':mimetypes.guess_type(row['path'])[0] or 'application/octet-stream','Accept-Ranges':'bytes','Cache-Control':'no-store'})
    from .probe_guard import resolving
    ua=request.headers.get('user-agent','');ip=request.client.host
    with resolving(row):
        result=choose(row['emby_item_id'],ua,ip,enforce=False,media_source_id=row['emby_source_id'],delivery=True,connector_id=row['connector_id'])
    if result['mode']=='proxy':
        return stream_proxy.response(stream_proxy.Request(ticket=result['ticket'],method=request.method,range=request.headers.get('range',''),if_range=request.headers.get('if-range',''),viewer=digest(ip+'\0'+ua),ua=ua,ip=ip))
    return RedirectResponse(result['url'],302,
                            headers={'Cache-Control':'no-store'})

@app.api_route('/internal/source/{rid}/{filename}',methods=['GET','HEAD'])
def named_source(rid:uuid.UUID,filename:str,request:Request,sig:str=''):
    # Preserve a real media suffix so Emby can identify the stream container.
    from pathlib import PurePosixPath
    from .media import VIDEO
    if PurePosixPath(filename).suffix.lower() not in VIDEO:
        raise HTTPException(400,'无效媒体文件名')
    return source(rid,request,sig)
