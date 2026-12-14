"""Bounded metadata growth; canonical metadata is never evicted automatically."""
import shutil
import time
from . import config, db

_usage = {'at': 0, 'size': 0, 'root': ''}


def sizes():
    if _usage['root'] != str(config.ROOT) or time.monotonic() - _usage['at'] > 60:
        total = 0
        for folder in ('metadata', 'library'):
            for p in (config.ROOT / folder).rglob('*'):
                if p.is_file() and not p.is_symlink() and p.suffix.lower() not in {'.mkv','.mp4','.avi','.m4v','.ts','.m2ts','.mov','.flac','.mp3','.m4a','.aac','.wav','.ape','.ogg','.opus','.dsf'}:
                    total += p.stat().st_size
        _usage.update(at=time.monotonic(), size=total, root=str(config.ROOT))
    return _usage['size']


def admit(amount):
    cfg = db.setting('lite_storage', {})
    budget = max(64, min(8192, int(cfg.get('metadata_budget_mib', 1536)))) * 1024**2
    floor = max(5, float((config.DEFAULT_POLICY | db.setting('policy', {}))['min_free_gb'])) * 1024**3
    if sizes() + amount > budget or shutil.disk_usage(config.ROOT).free - amount < floor:
        return False
    _usage['size'] += amount
    return True


def maintain():
    cfg = db.setting('lite_storage', {})
    cap = max(16, min(1024, int(cfg.get('image_cache_mib', 128)))) * 1024**2
    folder = config.ROOT / 'metadata/_images'
    files = sorted((p for p in folder.glob('*.jpg') if p.is_file() and not p.is_symlink()), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    for p in files:
        if total <= cap:
            break
        total -= p.stat().st_size
        p.unlink()
    with db.tx() as c:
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
