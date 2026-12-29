"""Bounded confirmation of unreadable Matroska payloads after a native probe fails."""
import re
from pathlib import PurePosixPath
from urllib.parse import urljoin,urlsplit

import httpx
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from . import background_budget,db,probe_guard
from .adapters import Deferred,OpenList,UpstreamError
from .security import GuardError,endpoint

INVALID_MKV='已复核网盘 MKV 开头和中段为零数据，缺少媒体头；请更换此文件后重新入库'
INVALID_HEADER='两次核验均未能解码，MKV 文件开头 4 KiB 为零且中段有数据，缺少媒体头；请核对或更换片源'
INVALID_ORIGINAL='原文件无法解码，当前副本的大小和强散列完全相同；请更换有效片源'
CHUNK=4096


def range_bytes(client,reference,start,size):
    url=reference['url'];origin=urlsplit(url).hostname
    headers=reference['headers']|{'Range':f'bytes={start}-{start+CHUNK-1}','Accept-Encoding':'identity'}
    for _ in range(3):
        with client.stream('GET',url,headers=headers) as response:
            if response.status_code in (301,302,303,307,308):
                url=urljoin(url,response.headers.get('location',''))
                if urlsplit(url).hostname!=origin:
                    if urlsplit(url).scheme!='https':return None
                    endpoint(url)
                    headers={k:v for k,v in headers.items() if k.lower() in ('range','accept-encoding','user-agent')}
                continue
            if response.status_code!=206 or response.headers.get('Content-Encoding','identity').casefold()!='identity':return None
            span=re.fullmatch(r'bytes (\d{1,19})-(\d{1,19})/(\d{1,19})',response.headers.get('Content-Range',''))
            if not span or (int(span[1]),int(span[2]))!=(start,start+CHUNK-1) or int(span[3])<=int(span[2]):return None
            result=bytearray()
            for chunk in response.iter_raw(CHUNK):
                result.extend(chunk)
                if len(result)>CHUNK:return None
            if len(result)!=CHUNK:return None
            if int(span[3])!=size:
                # A different total is evidence of an unusable response,
                # never evidence that the on-disk file itself was damaged.
                if not start and reference.get('diagnose_length'):return ('length',int(span[3]))
                return None
            return bytes(result)
    return None


def suspect_zero(resource):
    if (PurePosixPath(resource['path']).suffix.lower()!='.mkv' or resource['size']<CHUNK*4 or not resource['provider_hash']
            or not resource.get('connector_id') or background_budget.busy()):return False
    account=next((r for r in db.connectors('openlist') if r['id']==resource['connector_id']),None)
    if not account:return False
    from .reconcile import fingerprint
    try:
        with probe_guard.permission(resource['emby_item_id']),probe_guard.resolving(resource):
            cloud=OpenList(account)
            info=cloud.stat(resource['path'])
            if int(info.get('size') or 0)!=resource['size'] or fingerprint(info)[1]!=resource['provider_hash']:return False
            reference=(cloud.proxy_reference(resource['path'],info) if 'sign' in info
                       else cloud.proxy_link(resource['path'],'JianweiMedia/1.0'))
            with httpx.Client(timeout=8,trust_env=False,follow_redirects=False) as client:
                if background_budget.playback_active():return False
                head=range_bytes(client,reference|{'diagnose_length':True},0,resource['size'])
                if isinstance(head,tuple):return head
                if head!=bytes(CHUNK):return False
                if background_budget.playback_active():return False
                middle=range_bytes(client,reference,resource['size']//2,resource['size'])
                if not middle or len(middle)!=CHUNK:return False
                return 'both' if middle==bytes(CHUNK) else 'header'
    except (UpstreamError,httpx.HTTPError,HTTPException,GuardError):return False


def check_after_no_tracks(resource):
    finding=suspect_zero(resource)
    if not finding or isinstance(finding,tuple):return finding
    message=INVALID_HEADER if finding=='header' else INVALID_MKV
    with db.tx() as c:
        row=c.execute("""SELECT labels FROM resources WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s
          AND emby_item_id=%s AND available AND retired_at IS NULL FOR UPDATE""",
          (resource['id'],resource['path'],resource['size'],resource['provider_hash'],resource['emby_item_id'])).fetchone()
        if not row:return
        prior=row['labels'].get('probe_zero')
        confirmed=prior==finding or (prior is True and finding=='both')
        flag={'invalid_media':True} if confirmed else {'probe_zero':finding}
        c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb(flag),resource['id']))
        if confirmed and not row['labels'].get('invalid_media'):
            db.audit('media_header_invalid',message,resource['id'],conn=c)
    if confirmed:raise UpstreamError(message,permanent=True)
    raise Deferred('网盘 MKV 文件头返回零数据，将再复核一次文件头与中段',retry_after=300)

def relay_mismatch(ticket,row,response):
    if (not ticket.get('system_probe') and row['config'].get('driver')!='115 Cloud'
            or not row['size'] or not row.get('provider_hash') or response.status_code not in (200,206)):
        return False
    if response.status_code==206:
        span=re.fullmatch(r'bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})',response.headers.get('content-range',''))
        if not span or not (int(span[1])<=int(span[2])<int(span[3])):return False
        total=int(span[3])
    else:
        length=response.headers.get('content-length','')
        if not re.fullmatch(r'[0-9]{1,19}',length):return False
        total=int(length)
    if not total or total==row['size']:return False
    if ticket.get('system_probe'):
        # Single-use receipt. The worker and relay live in separate processes.
        key=f"codec-size:{ticket['resource']}:{row['mapping_version']}"
        with db.tx() as c:
            c.execute("""INSERT INTO operation_leases(key,owner,expires_at)
                VALUES(%s,%s,now()+interval '2 minutes')
                ON CONFLICT(key) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at""",
                (key,str(total)))
    return True


def take_receipt(resource):
    if resource.get('mapping_version') is None:return None
    key=f"codec-size:{resource['id']}:{resource['mapping_version']}"
    with db.tx() as c:
        row=c.execute('DELETE FROM operation_leases WHERE key=%s AND expires_at>now() RETURNING owner',(key,)).fetchone()
    if row and row['owner'].isdigit():return ('length',int(row['owner']))


def probe_failed(ctx,resource,reason):
    """Count only completed native inspections. Quota and playback waits skip this path."""
    scope=[str(resource['id']),resource.get('mapping_version'),resource['emby_item_id'],resource['emby_source_id'],
           resource['size'],resource.get('provider_hash') or '']
    last=ctx.get('codec_review') or {}
    if last.get('scope')!=scope:last={}
    count=int(last.get('count',0))+1
    current={'scope':scope,'count':count}
    finding=take_receipt(resource) or check_after_no_tracks(resource)
    ctx['codec_review']=current
    if isinstance(finding,tuple):
        actual=finding[1]
        current['received']=actual
        reason=f"网盘目录 {resource['size']} 字节，实际取流 {actual} 字节，长度不符"
        if actual==last.get('received'):
            with db.tx() as c:
                updated=c.execute("""UPDATE resources SET labels=labels||%s
                    WHERE id=%s AND provider_hash=%s AND size=%s AND mapping_version=%s
                    AND available AND retired_at IS NULL AND emby_item_id=%s AND emby_source_id=%s""",
                    (Jsonb({'stream_mismatch':actual}),resource['id'],resource['provider_hash'],resource['size'],
                     resource['mapping_version'],resource['emby_item_id'],resource['emby_source_id']))
                if not updated.rowcount:
                    ctx.pop('codec_review',None)
                    raise Deferred('复核过程中映射已更换，等待新版本',retry_after=30)
            raise UpstreamError('已两次核实'+reason+'；保留原文件和映射，请检查网盘原件或转存完整版本后重试',permanent=True)
    if count>=5:
        raise UpstreamError('连续 5 次编码核验未通过，已暂停自动尝试；'+reason.split('，保留资源')[0]+'。请核对来源后点立即处理',permanent=True)
    raise Deferred(f'第 {count} 次编码核验未通过：'+reason.split('，保留资源')[0]+'，将自动复核',
                   retry_after=(90,300,900,1800)[count-1])
