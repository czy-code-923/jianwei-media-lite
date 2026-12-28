"""Shared host budget telemetry and one heavy operation across app/collector."""
import contextlib
import json
import os
from pathlib import Path
import time

TELEMETRY=Path('/run/jianwei-lite-budget/resources.json')
BROWSER_SWITCH=TELEMETRY.with_name('browser-state')
LANE=Path('/run/jianwei-lite-heavy/operation.lock')
BROWSER_ARGS=['--disable-dev-shm-usage','--renderer-process-limit=2']


class ResourceBusy(RuntimeError):
    pass

def browser_enabled():
    try:
        return BROWSER_SWITCH.read_text().strip() != 'off'
    except FileNotFoundError:
        # Older/manual Compose deployments had no marker.
        return True
    except OSError:
        return False


def snapshot(reclaim_clean_cache=False, *, browser=False):
    shared=None
    try:
        saved=json.loads(TELEMETRY.read_text())
        if 0<=time.time()-float(saved['at'])<=15:shared=saved
    except (OSError,ValueError,KeyError,TypeError):pass
    if shared is None:
        shared={'shared_ready':False}
    else:shared=dict(shared,shared_ready=True)
    amounts=[]
    if browser and shared.get('browser_available_bytes') is not None:
        shared['available_bytes']=shared['browser_available_bytes']
    if shared.get('available_bytes') is not None:
        shared['shared_available_bytes']=int(shared['available_bytes'])
        amounts.append(shared['shared_available_bytes'])
    try:
        root=Path('/sys/fs/cgroup')
        maximum=(root/'memory.max').read_text().strip()
        if maximum!='max':
            stats=dict(line.split() for line in (root/'memory.stat').read_text().splitlines())
            memory=int((root/'memory.current').read_text())
            reclaimable=int(stats.get('inactive_file',0))
            if reclaim_clean_cache:
                # Chromium's sandbox and libraries remain in active file
                # cache after closing. Clean file-backed pages can be evicted
                # within this collector's cgroup; shmem and dirty pages cannot.
                clean=int(stats.get('file',0))-sum(int(stats.get(k,0)) for k in ('shmem','file_dirty','file_writeback'))
                reclaimable=max(reclaimable,clean)
            reclaimable=min(memory,reclaimable+int(stats.get('slab_reclaimable',0)))
            amounts.append(int(maximum)-memory+reclaimable)
    except (OSError,ValueError):pass
    try:
        available=next(int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))
        amounts.append(max(0,available-128*1024**2))
    except (OSError,ValueError,StopIteration):pass
    shared['available_bytes']=max(0,min(amounts)) if amounts else None
    return shared


@contextlib.contextmanager
def heavy_lane(required_mib, *, reclaim_clean_cache=False, browser=False):
    # Unit tests use an explicitly disposable DB; deployed containers never set it.
    if os.getenv('JW_TEST_MODE')=='disposable':
        yield
        return
    import fcntl
    state=snapshot(reclaim_clean_cache,browser=True) if browser else snapshot(reclaim_clean_cache)
    if os.getenv('JW_RESOURCE_SHARED')=='1' and not state.get('shared_ready'):
        raise ResourceBusy('共享资源监测未就绪，保留任务等待本机管理服务恢复')
    if state['available_bytes'] is None or state['available_bytes']<required_mib*1024**2:
        raise ResourceBusy('共享内存预算不足，保留任务并等待空闲后重试')
    try:
        fd=os.open(LANE,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    except OSError:
        raise ResourceBusy('重型任务调度通道未就绪，请检查本机管理服务') from None
    with os.fdopen(fd,'w') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ResourceBusy('另一个浏览器或封面解码任务正在运行，请稍后重试') from None
        # Recheck after acquiring the cross-process lease.
        state=snapshot(reclaim_clean_cache,browser=True) if browser else snapshot(reclaim_clean_cache)
        if state['available_bytes'] is None or state['available_bytes']<required_mib*1024**2:
            raise ResourceBusy('共享内存预算不足，保留任务并等待空闲后重试')
        yield
