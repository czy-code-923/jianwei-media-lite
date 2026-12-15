"""Small in-process range cache for authenticated OpenList relays."""
from collections import OrderedDict
import re
import threading
import time

_entries=OrderedDict()
_lock=threading.Lock()
_used=0
MAX_RANGE=128*1024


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
    # Cache only startup and file-tail probes used by container readers.
    if start>=MAX_RANGE and size-start>MAX_RANGE:return None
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
        if key in _entries:
            _entries.move_to_end(key)
            return _entries[key][1:]


def store(key,payload,headers,capacity,seconds):
    global _used
    if len(payload)>capacity:return
    now=time.monotonic()
    with _lock:
        prior=_entries.pop(key,None)
        _used+=len(payload)-(len(prior[1]) if prior else 0)
        _entries[key]=(now+seconds,payload,headers)
        _trim(capacity,now)
