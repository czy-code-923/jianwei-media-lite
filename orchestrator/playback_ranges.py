"""Small in-process range cache for authenticated OpenList relays."""
from collections import OrderedDict
import re
import threading
import time

_entries=OrderedDict()
_lock=threading.Lock()
_used=0
_pending=0
MAX_RANGE=512*1024


def byte_span(value,size):
    # Container indexes are often requested as a suffix instead of an
    # absolute offset. Both forms must address the exact same verified bytes.
    match=re.fullmatch(r'bytes=(\d{0,18})-(\d{0,18})',value)
    if not match or size<=0:return None
    if not match[1]:
        if not match[2] or not int(match[2]):return None
        return max(0,size-int(match[2])),size-1
    start=int(match[1])
    end=min(int(match[2]),size-1) if match[2] else size-1
    return (start,end) if start<=end else None


def scope(row,ticket,body):
    if body.if_range or body.method!='GET' or ticket.get('system_probe') or not row['verified_at'] or not row['provider_hash']:
        return None
    size=row['size']
    span=byte_span(body.range,size)
    if not span:return None
    start,end=span
    length=end-start+1
    if not 0<length<=MAX_RANGE:return None
    # Repeat seeks also reuse short exact spans. The same global byte cap
    # covers startup, seeks and container-tail reads.
    return (ticket['resource'],ticket['mapping_version'],row['provider_hash'],size,start,end)


def capture_scope(row,ticket,body,headers):
    """Keep the verified first part of real large or open-ended Range reads."""
    if body.if_range or body.method!='GET' or ticket.get('system_probe') or not row['verified_at'] or not row['provider_hash']:
        return None
    span=byte_span(body.range,row['size'])
    actual=re.fullmatch(r'bytes (\d{1,18})-(\d{1,18})/(\d{1,18})',headers.get('content-range',''))
    if not span or not actual:return None
    size=row['size']
    start,end=span
    if tuple(map(int,actual.groups()))!=(start,end,size) or not 0<=start<=end:return None
    return (ticket['resource'],ticket['mapping_version'],row['provider_hash'],size,start,min(end,start+MAX_RANGE-1))


def _trim(capacity,now):
    global _used
    for key,(expiry,payload,_headers) in list(_entries.items()):
        if expiry<=now:
            _entries.pop(key)
            _used-=len(payload)
    # Small metadata probes must not turn a byte cap into millions of keys.
    while _used>capacity or len(_entries)>256:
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


class PrefixCapture:
    def __init__(self,key,headers,capacity,seconds):
        self.key=key
        self.length=key[-1]-key[-2]+1
        self.headers=headers|{'content-range':f'bytes {key[-2]}-{key[-1]}/{key[-3]}',
                              'content-length':str(self.length)}
        self.capacity=capacity
        self.seconds=seconds
        self.payload=bytearray()
        self.closed=False
        self.lock=threading.Lock()

    def append(self,data,capacity=None,seconds=None):
        with self.lock:
            if self.closed:return
            if capacity is not None:self.capacity=capacity
            if seconds is not None:self.seconds=seconds
            self.payload.extend(data[:self.length-len(self.payload)])
            if len(self.payload)==self.length:
                try:store(self.key,bytes(self.payload),self.headers,self.capacity,self.seconds)
                finally:self.finish()

    def finish(self):
        global _pending
        with _lock:
            if self.closed:return
            self.closed=True
            _pending-=self.length
        self.payload.clear()

    def close(self):
        with self.lock:self.finish()


def start_capture(key,headers,capacity,seconds):
    global _pending
    if not key:return None
    length=key[-1]-key[-2]+1
    with _lock:
        if length+_pending>capacity:return None
        _pending+=length
    return PrefixCapture(key,headers,capacity,seconds)
