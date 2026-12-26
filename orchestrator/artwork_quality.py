"""Artwork profiles and storage estimates for a mixed movie/episode library."""

from functools import lru_cache
from typing import NamedTuple

from . import db


class Format(NamedTuple):
    width: int
    height: int
    kib: int


PROFILES = {
    'compact': {
        'label': '省空间', 'detail': '适合手机和小屏幕，优先节省空间。',
        'poster': Format(720, 1080, 96), 'backdrop': Format(960, 640, 96),
        'episode': Format(960, 640, 96),
    },
    'tv': {
        'label': '电视均衡', 'detail': '适合约 55–75 英寸电视，优先提高整屏背景清晰度。',
        'poster': Format(960, 1440, 152), 'backdrop': Format(1600, 960, 184),
        'episode': Format(1280, 800, 128),
    },
    'large': {
        'label': '大屏清晰', 'detail': '适合大尺寸电视和近距离观看，需要更多磁盘空间。',
        'poster': Format(1280, 1920, 224), 'backdrop': Format(2560, 1440, 320),
        'episode': Format(1600, 1000, 160),
    },
    'ultra': {
        'label': '超清 4K', 'detail': '优先使用原图，背景最高 3840 × 2160，分集最高 1080p。原图不足不放大，复杂画面会按容量缩小。',
        'poster': Format(1600, 2400, 320), 'backdrop': Format(3840, 2160, 512),
        'episode': Format(1920, 1080, 216),
    },
}


def selected():
    key = db.setting('artwork_quality', {}).get('profile', 'compact')
    return key if key in PROFILES else 'compact'


def estimate(profile, count, movie_fraction):
    """Budget by unique image roles, with room for sidecars and native image data."""
    sizes = PROFILES[profile]
    movie = sizes['poster'].kib + sizes['backdrop'].kib
    # Episodes share series and season images. Allow one shared set per ten.
    episode = sizes['episode'].kib + (2 * sizes['poster'].kib + sizes['backdrop'].kib) / 10
    artwork = count * (movie * movie_fraction + episode * (1 - movie_fraction)) * 1024
    # Allow for a mix of sidecars, legacy native files and hardlink aliases.
    return round(artwork * 1.18 + count * 64 * 1024)


def effective_sizes(profile, refresh):
    """Account for mixed profiles while the existing library is being changed."""
    start=refresh.get('baseline') or {}
    end=PROFILES.get(refresh.get('profile'),PROFILES[profile])
    total=refresh.get('total') or 0
    part=min(1,max(0,refresh.get('checked',0)/total)) if total else 1
    return {role:start.get(role,end[role].kib)*(1-part)+end[role].kib*part
            for role in ('poster','backdrop','episode')}


def measured_estimate(profile, selected_profile, count, target, usage, cache_budget, baseline=None):
    """Scale observed recurring files; budget expendable cache once per disk."""
    measured=usage['artwork_bytes']
    recurring=usage['allocated']-usage['reclaimable_cache_bytes']
    changed=0
    for role in ('poster','backdrop','episode'):
        ratio=PROFILES[profile][role].kib/((baseline or {}).get(role) or PROFILES[selected_profile][role].kib)
        changed+=measured[role]*(ratio-1)
    return round((recurring+changed)*target/count+cache_budget)


def summary():
    profile=selected()
    state=db.setting('artwork_refresh',{})
    if state.get('status')=='running':
        from .automation import settings
        if not settings()['media_artwork']:state=state|{'last_error':'片库封面已关闭，队列保留'}
    return {'profile':profile,'profiles':{key:{'label':v['label']} for key,v in PROFILES.items()},'refresh':state}


def _media_mix():
    with db.tx() as c:
        return c.execute("""SELECT count(*) AS total, count(*) FILTER (WHERE movie) AS movies FROM (
            SELECT bool_or(media_type='movie') AS movie FROM resource_search_names
            WHERE mapped AND media_type IN ('movie','tv')
            GROUP BY item,source) AS mapped""").fetchone()


@lru_cache(maxsize=1)
def _measured_mix(root, measured_at):
    """Keep two counts for the lifetime of one displayed disk measurement."""
    return _media_mix()


def overview(*, display=False):
    from .capacity import status
    from .config import ROOT
    from .lite_storage import inventory
    import shutil

    report = inventory(display=display)
    if report.get('pending_initial'):
        return summary()|report
    mix = _measured_mix(ROOT,int(report['measured_at']//30)) if display else _media_mix()
    count = mix['total']
    fraction = mix['movies'] / count if count else 0.65
    usage = report['allocated']
    disk = shutil.disk_usage(ROOT)
    reserve = status()['reserve']
    basic = summary()
    current_profile = basic['profile']
    target = 30000
    # Use the actual disk, plus a 30 GiB comparison that includes its other data.
    other_used=disk.used-min(disk.used,usage)
    room=max(0,min(disk.total,30*1024**3)-other_used-reserve)
    live_room=max(0,disk.total-other_used-reserve)
    budget = db.setting('lite_storage', {})
    configured = int(budget.get('metadata_budget_mib', 0))
    if configured:
        room = min(room, configured * 1024**2)
        live_room = min(live_room, configured * 1024**2)
    cache_budget = max(16,min(1024,int(budget.get('image_cache_mib',128))))*1024**2
    observed=round(usage*target/count) if count else 0
    measured=count>=40
    baseline=effective_sizes(current_profile,basic['refresh'])
    profiles = {}
    for key, spec in PROFILES.items():
        forecast = (measured_estimate(key,current_profile,count,target,report,cache_budget,baseline)
                    if measured else estimate(key,target,fraction)+cache_budget)
        existing = (measured_estimate(key,current_profile,count,count,report,cache_budget,baseline)
                    if measured else estimate(key,count,fraction)+cache_budget)
        profiles[key] = {'label':spec['label'], 'detail':spec['detail'], 'forecast_bytes':forecast,
                         'projected_fit':forecast<=room, 'fits_installation':forecast<=live_room,
                         'fits_current_library':max(usage,existing)<=live_room,
                         'sizes':{role:spec[role]._asdict() for role in ('poster','backdrop','episode')}}
    return {'profile':current_profile, 'profiles':profiles, 'target_count':target, 'mapped':count,
            **{k:report[k] for k in ('checking','failed','pending','processed','incremental','checked_at') if k in report},
            'allocated_bytes':usage, 'reclaimable_cache_bytes':report['reclaimable_cache_bytes'],'measured_at':report['measured_at'],
            'linear_bytes':observed, 'basis':'measured' if measured else 'default',
            'projected_room_bytes':room, 'installation_room_bytes':live_room,
            'refresh':basic['refresh']}
