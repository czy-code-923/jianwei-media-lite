"""Small in-process range cache for authenticated OpenList relays."""
from collections import OrderedDict
import re
import threading
import time

_entries=OrderedDict()
_lock=threading.Lock()
_used=0
MAX_RANGE=512*1024


def scope(row,ticket,body):
    if body.if_range or body.method!='GET' or ticket.get('system_probe') or not row['verified_at'] or not row['provider_hash']:
        return None
    span=re.fullmatch(r'bytes=(\d{1,18})-(\d{0,18})',body.range)
    if not span:return None
    size=row['size']
    start=int(span[1])
    end=min(int(span[2]),size-1) if span[2] else size-1
    length=end-start+1
    if not 0<length<=MAX_RANGE:return None
    # Repeat seeks also reuse short exact spans. The same global byte cap
    # covers startup, seeks and container-tail reads.
    return (ticket['resource'],ticket['mapping_version'],row['provider_hash'],size,start,end)


def _trim(capacity,now):
    global _used
    for key,(expiry,payload,_headers) in list(_entries.items()):
        if expiry<=now:
            _entries.pop(key)
            _used-=len(payload)
    while _used>capacity:
        _used-=len(_entries.popitem(last=False)[1][1])


def get(key,capacity):
    with _lock:
        _trim(capacity,time.monotonic())
        if key is None:return None
        found=key if key in _entries else next((other for other in reversed(_entries)
            if other[:-2]==key[:-2] and other[-2]<=key[-2]<=key[-1]<=other[-1]),None)
        if found is None:return None
        _entries.move_to_end(found)
        _,payload,headers=_entries[found]
        if found==key:return payload,headers
        total,start,end=key[-3:]
        return payload[start-found[-2]:end-found[-2]+1],headers|{
            'content-range':f'bytes {start}-{end}/{total}','content-length':str(end-start+1)}


def store(key,payload,headers,capacity,seconds):
    global _used
    if len(payload)>capacity:return
    now=time.monotonic()
    with _lock:
        prior=_entries.pop(key,None)
        _used+=len(payload)-(len(prior[1]) if prior else 0)
        _entries[key]=(now+seconds,payload,headers)
        _trim(capacity,now)
