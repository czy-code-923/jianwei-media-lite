"""Bounded confirmation of unreadable Matroska payloads after a native probe fails."""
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
            if (response.status_code!=206 or response.headers.get('Content-Range')!=f'bytes {start}-{start+CHUNK-1}/{size}'
                    or response.headers.get('Content-Encoding','identity').casefold()!='identity'):return None
            result=bytearray()
            for chunk in response.iter_raw(CHUNK):
                result.extend(chunk)
                if len(result)>CHUNK:return None
            return bytes(result) if len(result)==CHUNK else None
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
            reference=cloud.proxy_link(resource['path'],'JianweiMedia/1.0')
            with httpx.Client(timeout=8,trust_env=False,follow_redirects=False) as client:
                if background_budget.playback_active():return False
                if range_bytes(client,reference,0,resource['size'])!=bytes(CHUNK):return False
                if background_budget.playback_active():return False
                middle=range_bytes(client,reference,resource['size']//2,resource['size'])
                if not middle or len(middle)!=CHUNK:return False
                return 'both' if middle==bytes(CHUNK) else 'header'
    except (UpstreamError,httpx.HTTPError,HTTPException,GuardError):return False


def check_after_no_tracks(resource):
    finding=suspect_zero(resource)
    if not finding:return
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
