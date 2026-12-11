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
        c.execute("DELETE FROM audit WHERE created_at<now()-interval '30 days'")
        c.execute("DELETE FROM outbox WHERE sent_at<now()-interval '7 days'")
    return True
