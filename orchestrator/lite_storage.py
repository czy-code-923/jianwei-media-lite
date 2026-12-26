"""Bounded metadata growth; canonical metadata is never evicted automatically."""
import shutil
import os
import stat
import threading
import time
from . import storage_meter
from . import config, db

_usage = {'at': 0, 'size': 0, 'root': '', 'report': {}}
_lock = threading.RLock()
BUDGET_WAIT = 'SSD元数据预算或磁盘保底不足，请调整存储预算后继续'
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.avif'}


def measured_files(root, exclude_cache=False):
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if not (exclude_cache and entry.name == '_images'):
                        yield from measured_files(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    yield entry
    except FileNotFoundError:
        pass


def file_info(entry):
    # Windows enumeration can omit the file ID and number of hard links.
    info=entry.stat(follow_symlinks=False)
    if not info.st_ino or not info.st_nlink:
        info=os.stat(entry.path,follow_symlinks=False)
    return info


def artwork_role(name):
    stem, _ = os.path.splitext(name.casefold())
    if stem.endswith(('backdrop', '-landscape', '-fanart')):
        return 'backdrop'
    if stem.endswith('-thumb') or stem.startswith('s') and stem[1:3].isdigit() and stem[3:4] == 'e':
        return 'episode'
    if stem.endswith('poster'):
        return 'poster'
    return 'other'


def inventory(*, display=False):
    if display:
        current=storage_meter.snapshot()
        if current is not None:return current
    with _lock:
        # Only a read-only display can reuse a five-minute measurement.
        # Disk admission and settings validation keep their shorter interval.
        if not _usage['at'] or _usage['root'] != str(config.ROOT) or time.monotonic() - _usage['at'] > (300 if display else 60):
            total=allocated=logical=count=unique=0
            linked=set()
            image_bytes=dict.fromkeys(('poster', 'backdrop', 'episode', 'other'), 0)
            spare_cache=0
            from .media import VIDEO, DISC_IMAGES
            metadata=config.ROOT/'metadata'
            for folder in (metadata,config.ROOT/'library',metadata/'_images'):
                for entry in measured_files(folder, exclude_cache=folder==metadata):
                    suffix=os.path.splitext(entry.name)[1].lower()
                    if suffix in VIDEO|DISC_IMAGES:continue
                    try:
                        info=file_info(entry)
                    except FileNotFoundError:continue
                    if not stat.S_ISREG(info.st_mode):continue
                    logical+=info.st_size;count+=1
                    if info.st_nlink>1:
                        key=(info.st_dev,info.st_ino)
                        if key in linked:continue
                        linked.add(key)
                    total += info.st_size
                    used=getattr(info,'st_blocks',(info.st_size+511)//512)*512
                    allocated+=used;unique+=1
                    if folder==metadata/'_images' and info.st_nlink==1:
                        spare_cache+=used
                    elif suffix in IMAGE_EXTENSIONS:
                        image_bytes[artwork_role(entry.name)]+=used
            report={'allocated':allocated,'logical':logical,'files':count,'unique_files':unique,'bounded':False,'measured_at':time.time(),
                    'artwork_bytes':image_bytes,'reclaimable_cache_bytes':spare_cache}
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
    # Automatic disk protection is independent of a live dashboard file walk.
    if not configured:
        return shutil.disk_usage(config.ROOT).free - amount >= floor
    with _lock:
        if shutil.disk_usage(config.ROOT).free - amount < floor:
            return False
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
            storage_meter.unlink(p);total-=info.st_size;freed+=info.st_size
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
