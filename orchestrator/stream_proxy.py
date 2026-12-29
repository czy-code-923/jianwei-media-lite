"""Bounded private byte relay. Public authorization stays in the user backend."""
import time,uuid,re,threading,mimetypes
import anyio
import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse,Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel,Field
from . import db, play_capacity, playback_ranges
from .network_pool import RelayTransport
from .security import digest,unseal,endpoint

class Request(BaseModel):
    ticket:str=Field(min_length=30,max_length=20000)
    method:str=Field(default='GET',pattern='^(GET|HEAD)$')
    range:str=Field(default='',max_length=100)
    if_range:str=Field(default='',max_length=250)
    viewer:str=Field(default='',max_length=130)
    ua:str=Field(default='',max_length=1000)
    ip:str=Field(default='',max_length=100)

def settings():return {'max_transfers':1,'limit_kib':4096,'local_enabled':False,'seek_wait_seconds':4,
                       'range_cache_mib':4,'range_cache_seconds':180,'native_cdn_auto':True}|db.setting('stream_proxy',{})

def rate_limit(account,global_limit):
    return min(global_limit,int(account.get('relay_limit_kib') or global_limit))


def pace(next_byte,length,rate):
    now=time.monotonic()
    # Let the first socket read go out immediately. Charge those bytes to the
    # pace of the subsequent reads, and avoid tiny sleeps at high configured rates.
    delay=next_byte-now
    if delay>=.002:time.sleep(delay)
    return max(next_byte,now)+length/(rate*1024)


def relay_chunks(source,batch_bytes=64*1024):
    """Send the first read immediately and coalesce subsequent small TCP reads."""
    source=iter(source)
    first=next(source,None)
    if first is None:return
    yield first
    pending=bytearray()
    sent_at=time.monotonic()
    try:
        for chunk in source:
            if not pending and len(chunk)>=batch_bytes:
                yield chunk
                sent_at=time.monotonic()
                continue
            pending.extend(chunk)
            if len(pending)>=batch_bytes or time.monotonic()-sent_at>=.008:
                yield bytes(pending)
                pending.clear()
                sent_at=time.monotonic()
    except Exception:
        if pending:yield bytes(pending)
        raise
    if pending:yield bytes(pending)


def requested_span(value,size):
    start,stop=value.removeprefix('bytes=').split('-',1) if value else ('0','')
    if not start:
        return max(0,size-int(stop)),size-1
    return int(start),min(int(stop),size-1) if stop else size-1


def recovery_scope(viewer,item,source):
    return 'relay-recovery:'+digest('\0'.join((viewer,item,source)))+':'


def interrupted_origins(scope,item,source):
    with db.tx() as c:
        return c.execute("""WITH failures AS MATERIALIZED (
            SELECT split_part(owner,':',1)::uuid AS id,split_part(owner,':',2) AS version
            FROM operation_leases WHERE key LIKE %s AND expires_at>now() ORDER BY expires_at DESC LIMIT 20
        ) SELECT r.* FROM failures f JOIN resources r ON r.id=f.id AND r.mapping_version::text=f.version
        WHERE r.emby_item_id=%s AND (%s='' OR r.emby_source_id=%s) AND r.verified_at IS NOT NULL""",(scope+'%',item,source,source)).fetchall()


def remember_interruption(ticket):
    # This is a per-session backoff, so a broken response cannot take the whole
    # drive offline for other viewers. Debounced retries reuse the same record.
    with db.tx() as c:
        c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,%s,now()+interval '30 seconds')
            ON CONFLICT(key) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at""",
            (ticket['recovery_scope']+ticket['resource'],f'{ticket["resource"]}:{ticket["mapping_version"]}'))


class RelayResponse(StreamingResponse):
    def __init__(self,body,finish,**kwargs):
        super().__init__(body,**kwargs)
        self.finish=finish

    async def __call__(self,scope,receive,send):
        try:await super().__call__(scope,receive,send)
        finally:
            # ASGI can stop iterating after a client disconnects or an edge
            # proxy completes its probe. Do not leave the relay slot leased.
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self.finish)


def try_transfer(body,ticket,lease,limit):
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922109)')
        row=c.execute("SELECT c.config,c.enabled,r.available,r.retired_at,r.mapping_version,r.expires_at,r.path,r.verified_at,r.size,r.provider_hash,r.labels,r.emby_source_id FROM connectors c JOIN resources r ON r.connector_id=c.id WHERE r.id=%s AND c.id=%s",(ticket['resource'],ticket['connector'])).fetchone()
        if not row or not row['enabled'] or not row['available'] or row['retired_at'] or not row['config'].get('stream_proxy_enabled',False) or row['config'].get('deleting') or row['mapping_version']!=ticket['mapping_version'] or row['expires_at'] and row['expires_at'].timestamp()<=time.time():raise HTTPException(409,'该副本或流式代理已停用，请重新请求播放')
        if not ticket.get('system_probe') and not c.execute('SELECT 1 FROM playback_leases WHERE viewer=%s AND item_id=%s AND connector_id=%s AND expires_at>now()',(body.viewer,ticket['item'],ticket['connector'])).fetchone():raise HTTPException(403,'播放租约已失效')
        active=c.execute("""SELECT count(*) AS n,count(*) FILTER (WHERE connector_id=%s) AS account,
            bool_or(viewer=%s AND connector_id=%s) AS seeking
            FROM proxy_transfers WHERE expires_at>now()""",(ticket['connector'],body.viewer,ticket['connector'])).fetchone()
        account_limit=int(row['config'].get('relay_max_transfers') or play_capacity.limits(row['config'])[1])
        if active['n']>=limit or active['account']>=account_limit:
            return None,active['seeking'] and bool(body.range) and not ticket.get('system_probe')
        c.execute("INSERT INTO proxy_transfers(id,connector_id,viewer,expires_at,system_probe) VALUES(%s,%s,%s,now()+interval '60 seconds',%s)",(lease,ticket['connector'],body.viewer,bool(ticket.get('system_probe'))))
        return row,False


def response(body,admit=None,alternate=False):
    from . import disc
    try:ticket=unseal(body.ticket)
    except Exception:raise HTTPException(403,'代理凭证无效')
    if ticket.get('mode')!='proxy' or ticket.get('expires',0)<time.time() or any(ticket.get(k,'')!=getattr(body,k) for k in ('viewer','ua','ip')):raise HTTPException(403,'代理凭证过期或会话不匹配')
    if body.range and not re.fullmatch(r'bytes=(?:\d+-\d*|-\d+)',body.range):raise HTTPException(416,'仅支持单段字节范围')
    lease=uuid.uuid4();cfg=settings()
    # A rapid drag can replace a request while OpenList is still opening it.
    # Give this same player's Range a short handoff window without overbooking.
    deadline=time.monotonic()+cfg['seek_wait_seconds']
    while True:
        row,seeking=try_transfer(body,ticket,lease,int(cfg['max_transfers']))
        if row:break
        if not seeking or time.monotonic()>=deadline:
            raise HTTPException(429,'服务器流式代理并发已满',headers={'Retry-After':'2' if seeking else '10'})
        time.sleep(.08)
        cfg=settings()
    client=None;upstream=None;capture=None
    closed=False;lock=threading.Lock();sent=0
    view=disc.projection(row)
    key=None if view else playback_ranges.scope(row,ticket,body)
    capacity=cfg['range_cache_mib']*1024**2
    def confirm():
        if ticket.get('system_probe'):return None,None
        drive=(ticket['connector'],row['emby_source_id'],'proxy')
        if admit:return admit(drive=drive)
        with db.tx() as c:
            return play_capacity.delivered(c,body.viewer,ticket['item'],*drive),None
    def cleanup():
        nonlocal closed
        with lock:
            if closed:return
            closed=True
        try:
            if upstream is not None:upstream.close()
        finally:
            try:
                if capture is not None:capture.close()
                if client is not None:client.close()
            finally:
                with db.tx() as c:c.execute('DELETE FROM proxy_transfers WHERE id=%s',(lease,))
    def open_origin(reference,headers):
        nonlocal client,upstream
        target=reference['url']
        native=bool(reference.get('native_relay'))
        endpoint(target,bool(reference.get('allow_private')) and not native,{reference['host']})
        from urllib.parse import urljoin,urlsplit
        parsed=urlsplit(target)
        if (native and parsed.scheme!='https') or (not native and not parsed.path.startswith('/p/')):
            raise HTTPException(403,'代理路径无效')
        explore=body.method=='GET' and (not body.range or body.range.startswith('bytes=0-'))
        client=httpx.Client(transport=RelayTransport(native and cfg['native_cdn_auto'],explore),timeout=httpx.Timeout(20,read=45),follow_redirects=False,trust_env=False)
        request=client.build_request(body.method,target,headers=reference['headers']|headers)
        # httpcore reads this request's timeout for each socket read. Restore the
        # streaming read budget once the upstream has returned its headers.
        timeouts=request.extensions['timeout']
        if alternate or native:
            timeouts.update(connect=3,read=3.5 if alternate else 5,pool=1)
        upstream=client.send(request,stream=True)
        if view:
            for _ in range(3):
                if upstream.status_code not in (301,302,303,307,308):break
                location=upstream.headers.get('Location');upstream.close()
                if not location:raise HTTPException(503,'ISO 原盘范围跳转不完整')
                target=urljoin(target,location)
                if urlsplit(target).scheme!='https':raise HTTPException(503,'ISO 原盘范围入口需要 HTTPS')
                endpoint(target)
                # Only OpenList receives its managed authorization header.
                upstream=client.send(client.build_request(body.method,target,headers=headers),stream=True)
            start,end=requested_span(headers['Range'],row['size'])
            if not disc.exact_range(upstream,start,end,row['size']):raise HTTPException(503,'ISO 原盘上游未返回准确的字节范围')
        timeouts['read']=45
        if upstream.status_code not in (200,206,416):raise HTTPException(503,'网盘代理暂不可用，请稍后重试')
        if not view and not native and body.method=='GET':
            from .media_file_check import relay_mismatch
            if relay_mismatch(ticket,row,upstream):
                raise HTTPException(503,'网盘返回的内容与已核验的原文件大小不匹配')
        if native and upstream.status_code in (200,206):
            if upstream.status_code==206:
                span=re.fullmatch(r'bytes (\d{1,19})-(\d{1,19})/(\d{1,19})',upstream.headers.get('content-range',''))
                beginning,end=requested_span(headers.get('Range',''),row['size'])
                if not span or tuple(map(int,span.groups()))!=(beginning,end,row['size']) or not 0<=beginning<=end:
                    raise HTTPException(503,'115 取流返回的原文件范围不匹配')
            elif upstream.headers.get('content-length')!=str(row['size']):
                raise HTTPException(503,'115 取流返回的原文件大小不匹配')
            kind=upstream.headers.get('content-type','').lower()
            if any(value in kind for value in ('text/html','application/json','mpegurl')) or 'content-encoding' in upstream.headers:
                raise HTTPException(503,'115 取流没有返回原视频')
        if body.range and body.range!='bytes=0-' and upstream.status_code==200 and not body.if_range:
            raise HTTPException(503,'上游未正确响应Range，已停止代理以避免整片误传')

    try:
        spans=[];projected_headers=None;projected_status=200
        if view:
            length=view['length'];etag='"'+digest(ticket['resource']+':'+str(ticket['mapping_version']))+'"'
            asked=body.range if not body.if_range or body.if_range==etag else ''
            start,end=requested_span(asked,length)
            projected_headers={'Content-Type':disc.FORMATS[view['extension']],'Accept-Ranges':'bytes','ETag':etag}
            if start>end:
                cleanup()
                return Response(status_code=416,headers=projected_headers|{'Content-Range':f'bytes */{length}'})
            if asked:
                projected_status=206;projected_headers['Content-Range']=f'bytes {start}-{end}/{length}'
            if body.method=='HEAD':
                cleanup()
                return Response(status_code=projected_status,headers=projected_headers|{'X-JW-Source-Length':str(end-start+1),'Cache-Control':'private, no-store'})
            projected_headers['Content-Length']=str(end-start+1)
            spans=disc.ranges(view,start,end)
            if not spans:raise HTTPException(503,'ISO 正片分段未就绪')
        elif row.get('labels',{}).get('disc_image'):raise HTTPException(409,'ISO 正片尚未核实')
        cached=playback_ranges.get(key,capacity) if key else None
        if cached:
            confirm()
            payload,cached_headers=cached
            def cached_chunks():
                next_byte=time.monotonic()
                rate=rate_limit(row['config'],cfg['limit_kib'])
                for start in range(0,len(payload),16*1024):
                    data=payload[start:start+16*1024]
                    next_byte=pace(next_byte,len(data),rate)
                    yield data
            return RelayResponse(cached_chunks(),cleanup,status_code=206,headers=cached_headers|{'X-JW-Range-Cache':'hit'})
        headers={'User-Agent':body.ua,'Accept-Encoding':'identity'}
        if view:headers['Range']=f'bytes={spans[0][0]}-{spans[0][1]}'
        elif body.range:headers['Range']=body.range
        elif body.method=='HEAD':headers['Range']='bytes=0-0'
        if body.if_range and not view:headers['If-Range']=body.if_range
        origin='openlist'
        try:
            open_origin(ticket,headers)
            if ticket.get('native_relay'):origin='115-id'
        except (HTTPException,httpx.TransportError) as error:
            if not ticket.get('native_relay') or alternate or getattr(error,'status_code',503)!=503 or upstream is not None and upstream.status_code==429:
                raise
            # The optimized upstream is optional. Preserve the working
            # OpenList relay on accounts without another ready copy.
            if upstream is not None:upstream.close()
            if client is not None:client.close()
            from .adapters import OpenList
            from .play_deadline import budget
            with db.tx() as c:
                account=c.execute('SELECT * FROM connectors WHERE id=%s AND enabled',(ticket['connector'],)).fetchone()
                c.execute('DELETE FROM link_cache WHERE cache_key=%s',(ticket.get('cache_key',''),))
            if not account:raise HTTPException(503,'代理账号已停用')
            with budget(7):fallback=OpenList(account).proxy_link(row['path'],body.ua,priority=True)
            open_origin(fallback,headers)
        allowed=('content-type','content-length','content-range','accept-ranges','etag','last-modified')
        response_headers={k:v for k,v in upstream.headers.items() if k.lower() in allowed}
        inferred=('video/x-matroska' if row['path'].casefold().endswith('.mkv') else mimetypes.guess_type(row['path'])[0])
        if inferred and inferred.startswith(('video/','audio/')) and response_headers.get('content-type','application/octet-stream')=='application/octet-stream':
            response_headers['content-type']=inferred
        if projected_headers is not None:response_headers=projected_headers
        response_headers.update({'Cache-Control':'private, no-store','X-JW-Delivery':'cloud-proxy','X-Accel-Buffering':'no','X-JW-Relay-Origin':origin})
        status=projected_status if view else upstream.status_code
        if body.method=='HEAD' or status==416:
            if 'content-length' in response_headers:response_headers['X-JW-Source-Length']=response_headers.pop('content-length')
            if body.method=='HEAD' and not body.range and status==206:
                total=re.fullmatch(r'bytes 0-0/(\d+)',response_headers.get('content-range',''))
                if not total:raise HTTPException(503,'上游HEAD没有返回有效文件长度')
                response_headers['X-JW-Source-Length']=total[1]
                response_headers.pop('content-range',None);status=200
            cleanup();return Response(status_code=status,headers=response_headers)
        started,device=confirm()
        if not view and capacity and status==206 and 'content-encoding' not in upstream.headers:
            captured=playback_ranges.capture_scope(row,ticket,body,response_headers)
            capture=playback_ranges.start_capture(captured,response_headers,capacity,cfg['range_cache_seconds'])
        def chunks():
            nonlocal sent
            last=time.monotonic()
            rate=rate_limit(row['config'],cfg['limit_kib'])
            next_byte=last
            # Flush the first upstream bytes immediately, even when an origin
            # has sent less than the usual 64 KiB transport read size.
            def origin_bytes():
                try:
                    if not view:yield from upstream.iter_raw();return
                    for i,(start,end) in enumerate(spans):
                        if i:
                            upstream.close();client.close()
                            open_origin(ticket,headers|{'Range':f'bytes={start}-{end}'})
                        remaining=end-start+1
                        for block in upstream.iter_raw():
                            if len(block)>remaining:raise httpx.ReadError('ISO original range overflow')
                            remaining-=len(block);yield block
                        if remaining:raise httpx.ReadError('ISO original range too short')
                except httpx.TransportError:
                    if ticket.get('recovery_scope'):remember_interruption(ticket)
                    raise
            # At higher limits, fewer ASGI handoffs improve throughput. Slow
            # origins still flush on the 8 ms boundary and the first read is immediate.
            batch_bytes=max(64*1024,min(256*1024,rate*4))
            for data in relay_chunks(origin_bytes(),batch_bytes):
                now=time.monotonic()
                if now-last>=10:
                    with db.tx() as c:
                        active=c.execute("SELECT c.enabled,c.config FROM connectors c JOIN resources r ON r.connector_id=c.id WHERE c.id=%s AND r.id=%s AND r.available AND r.retired_at IS NULL AND r.mapping_version=%s AND (r.expires_at IS NULL OR r.expires_at>now())",(ticket['connector'],ticket['resource'],ticket['mapping_version'])).fetchone()
                        if not active or not active['enabled'] or not active['config'].get('stream_proxy_enabled'):break
                        if not ticket.get('system_probe') and not play_capacity.renew_transfer(c,body.viewer,ticket['item'],ticket['connector'],started,device):break
                        c.execute("UPDATE proxy_transfers SET expires_at=now()+interval '60 seconds',bytes=%s WHERE id=%s",(sent,lease))
                    rate=rate_limit(active['config'],settings()['limit_kib'])
                    last=now
                sent+=len(data)
                if capture is not None and not capture.closed:
                    if len(capture.payload)+len(data)>=capture.length:
                        current=settings()
                        capture.append(data,current['range_cache_mib']*1024**2,current['range_cache_seconds'])
                    else:
                        capture.append(data)
                next_byte=pace(next_byte,len(data),rate)
                yield data
        def finish():
            cleanup()
            db.audit('stream_proxy_finished','流式代理连接结束',ticket['resource'],{'account':ticket['connector'],'bytes':sent})
        db.audit('stream_proxy','开始流式代理；消耗服务器流量，不执行转码',ticket['resource'],{'account':ticket['connector'],'method':body.method})
        return RelayResponse(chunks(),finish,status_code=status,headers=response_headers)
    except Exception as error:
        cleanup()
        if not view and (not isinstance(error,HTTPException) or error.status_code==503):
            with db.tx() as c:
                status=getattr(upstream,'status_code',None)
                source_conflict=isinstance(error,HTTPException) and error.detail=='网盘返回的内容与已核验的原文件大小不匹配'
                if source_conflict:
                    c.execute('DELETE FROM link_cache WHERE connector_id=%s AND cache_key=%s',
                              (ticket['connector'],ticket.get('cache_key','')))
                    db.audit('source_length_conflict','上游返回的媒体文件大小不符，未将错误内容交给播放器',ticket['resource'],conn=c)
                elif ticket.get('system_probe') and status not in (401,403,429):
                    # A malformed file, a slow CDN node or a rejected range during
                    # ffprobe must not disable the user's entire playback drive.
                    c.execute("""INSERT INTO operation_leases(key,owner,expires_at)
                        VALUES(%s,'codec',now()+interval '15 seconds')
                        ON CONFLICT(key) DO UPDATE SET expires_at=greatest(operation_leases.expires_at,excluded.expires_at)""",
                        ('codec-backoff:'+str(ticket['connector']),))
                    c.execute('DELETE FROM link_cache WHERE connector_id=%s AND cache_key=%s',
                              (ticket['connector'],ticket.get('cache_key','')))
                    db.audit('probe_backoff','编码取流失败，本盘后台探测短暂退避，保留播放通道',ticket['resource'],{'status':status},conn=c)
                else:
                    c.execute("UPDATE connectors SET failures=failures+1,circuit_until=greatest(circuit_until,now()+interval '120 seconds') WHERE id=%s",(ticket['connector'],))
                    c.execute('DELETE FROM link_cache WHERE connector_id=%s',(ticket['connector'],))
                    if not ticket.get('system_probe'):c.execute("DELETE FROM playback_leases WHERE viewer=%s AND item_id=%s AND connector_id=%s AND state='reserved' AND delivery=''",(body.viewer,ticket['item'],ticket['connector']))
                    db.audit('proxy_failure','代理上游暂不可用，保留真实播放租约并尝试健康副本',ticket['resource'],conn=c)
        if isinstance(error,HTTPException):raise
        raise HTTPException(503,'网盘流式代理连接未完成') from None
