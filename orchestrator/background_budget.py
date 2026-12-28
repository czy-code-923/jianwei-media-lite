"""Cheap host CPU samples: postpone optional work instead of starving requests."""
import os,time,threading
from pathlib import Path
_lock=threading.Lock();_last=None;_busy=False;_shared_last=None

def playback_active(conn=None):
    from . import db
    query="""SELECT EXISTS(SELECT 1 FROM playback_leases WHERE expires_at>now()) OR
        EXISTS(SELECT 1 FROM playback_demands WHERE expires_at>now()) OR
        EXISTS(SELECT 1 FROM emby_active_devices WHERE expires_at>now()) OR
        EXISTS(SELECT 1 FROM proxy_transfers WHERE expires_at>now() AND NOT system_probe) OR
        EXISTS(SELECT 1 FROM account_waiters WHERE expires_at>now()) AS active"""
    if conn is not None:return conn.execute(query).fetchone()['active']
    with db.tx() as c:return c.execute(query).fetchone()['active']

def io_pressure():
    try:
        lines=Path('/proc/pressure/io').read_text().splitlines()
        return any(line.startswith('full ') and float(dict(x.split('=',1) for x in line.split()[1:])['avg10'])>=20 for line in lines)
    except (OSError,ValueError,KeyError):return False

def busy(*,memory_floor_mib=96,reclaim_clean_cache=False):
    global _last,_busy,_shared_last
    if os.environ.get('JW_TEST_MODE')=='disposable':return False
    from .resource_budget import snapshot
    state=snapshot(reclaim_clean_cache=reclaim_clean_cache)
    if state.get('shared_ready'):
        now=time.monotonic();usage=state.get('cpu_usage_usec',0);prior=_shared_last
        if prior is None or now-prior[0]>=2:
            _shared_last=(now,usage)
            if prior and now>prior[0]:
                load=(usage-prior[1])/((now-prior[0])*max(.25,state.get('cpus') or 1)*1e6)
                _busy=load>.8
        return _busy or state.get('host_cpu_busy',False) or (state.get('available_bytes') or 0)<memory_floor_mib*1024**2 or io_pressure()
    try:
        with _lock:
            now=time.monotonic()
            if _last and now-_last[0]<2:return _busy
            fields=[int(x) for x in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
            total=sum(fields);idle=fields[3]+fields[4]
            if _last and total>_last[1]:_busy=1-(idle-_last[2])/(total-_last[1])>.75 or io_pressure()
            else:_busy=os.getloadavg()[0]>max(1,os.cpu_count() or 1)*.75 or io_pressure()
            _last=(now,total,idle)
            return _busy
    except (OSError,ValueError,IndexError):return False
