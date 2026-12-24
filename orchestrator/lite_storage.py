"""Bounded metadata growth; canonical metadata is never evicted automatically."""
import shutil
import threading
import time
from . import config, db

_usage = {'at': 0, 'size': 0, 'root': '', 'report': {}}
_lock = threading.RLock()
BUDGET_WAIT = 'SSD元数据预算或磁盘保底不足，请调整存储预算后继续'


def inventory():
    with _lock:
        if _usage['root'] != str(config.ROOT) or time.monotonic() - _usage['at'] > 60:
            total=allocated=logical=count=unique=0
            linked=set()
            from .media import VIDEO, DISC_IMAGES
            for folder in ('metadata', 'library'):
                for p in (config.ROOT / folder).rglob('*'):
                    if p.suffix.lower() in VIDEO|DISC_IMAGES or p.is_symlink():continue
                    try:
                        if not p.is_file():continue
                        info=p.stat()
                    except FileNotFoundError:continue
                    logical+=info.st_size;count+=1
                    if info.st_nlink>1:
                        key=(info.st_dev,info.st_ino)
                        if key in linked:continue
                        linked.add(key)
                    total += info.st_size
                    allocated+=getattr(info,'st_blocks',(info.st_size+511)//512)*512;unique+=1
            report={'allocated':allocated,'logical':logical,'files':count,'unique_files':unique,'bounded':False}
            _usage.update(at=time.monotonic(), size=total, root=str(config.ROOT),report=report)
        return dict(_usage['report'])


def sizes():
    with _lock:
        inventory()
        return _usage['size']


def admit(amount):
    cfg = db.setting('lite_storage', {})
    configured = int(cfg.get('metadata_budget_mib', 0))
    floor = max(5, float((config.DEFAULT_POLICY | db.setting('policy', {}))['min_free_gb'])) * 1024**3
    with _lock:
        if shutil.disk_usage(config.ROOT).free - amount < floor:
            return False
        if configured:
            budget=max(64,min(32768,configured))*1024**2
            if sizes()+amount>budget:return False
            _usage['size']+=amount
        return True


def wake_metadata_waits(c):
    global _usage
    c.execute("UPDATE jobs SET next_run=least(next_run,now()) WHERE state IN ('importing','verifying') AND archived_at IS NULL AND NOT cancel_requested AND (lease_until IS NULL OR lease_until<now()) AND last_error=%s",(BUDGET_WAIT,))
    c.execute("UPDATE resource_automation SET next_run=least(next_run,now()) WHERE state IN ('queued','running') AND (lease_until IS NULL OR lease_until<now()) AND last_error=%s",(BUDGET_WAIT,))
    _usage['at']=0


def maintain():
    cfg = db.setting('lite_storage', {})
    cap = max(16, min(1024, int(cfg.get('image_cache_mib', 128)))) * 1024**2
    folder = config.ROOT / 'metadata/_images'
    files=[]
    for p in folder.glob('*.jpg'):
        if p.is_symlink():continue
        try:info=p.stat()
        except FileNotFoundError:continue
        # A cache name hardlinked to a live poster or still takes no extra blocks.
        if info.st_nlink==1:files.append((info.st_mtime,p,info))
    files.sort()
    total=sum(info.st_size for _,_,info in files)
    freed=0
    oldest=time.time()-24*3600
    for updated,p,previous in files:
        if total <= cap and updated>=oldest:break
        try:
            info=p.stat()
            if p.is_symlink() or (info.st_dev,info.st_ino,info.st_mtime_ns,info.st_nlink)!=(
                    previous.st_dev,previous.st_ino,previous.st_mtime_ns,1):continue
            p.unlink();total-=info.st_size;freed+=info.st_size
        except FileNotFoundError:continue
    with db.tx() as c:
        if freed>=1024**2:wake_metadata_waits(c)
        c.execute('DELETE FROM lite_sessions WHERE expires_at<now()')
        c.execute('DELETE FROM lite_emby_member_sessions WHERE expires_at<now()')
        c.execute("DELETE FROM audit WHERE created_at<now()-interval '30 days'")
        c.execute("DELETE FROM outbox WHERE sent_at<now()-interval '7 days'")
        c.execute('DELETE FROM lite_disk_reservations WHERE expires_at<now()')
    return True


def reserve_transfer(key,expected,occupied=0):
    from .capacity import status,usage
    from .adapters import Deferred
    limit=float((config.DEFAULT_POLICY|db.setting('policy',{})).get('local_max_file_gb',4))*1024**3
    if expected<=0 or expected>limit:raise Deferred('服务器复制超过本地单文件预算；请使用云端转存或调整预算',retry_after=600)
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922119)')
        reserved=c.execute('SELECT coalesce(sum(bytes),0) AS n FROM lite_disk_reservations WHERE key<>%s AND expires_at>now()',(key,)).fetchone()['n']
        for job in c.execute("SELECT j.id,r.bytes FROM disk_reservations r JOIN jobs j ON j.id=r.job_id WHERE j.state IN ('downloading','uploading','verifying','importing')").fetchall():
            used=sum(usage(config.ROOT/name/str(job['id'])) for name in ('downloads','staging'))
            reserved+=max(0,job['bytes']-used)
        cost=max(0,int(expected)*3-int(occupied))
        if cost+reserved>status()['usable']:raise Deferred('服务器复制需要源文件、暂存及磁盘保底空间，请等待或改用云端转存',retry_after=600)
        c.execute("INSERT INTO lite_disk_reservations VALUES(%s,%s,now()+interval '2 hours') ON CONFLICT(key) DO UPDATE SET bytes=excluded.bytes,expires_at=excluded.expires_at",(key,cost))
