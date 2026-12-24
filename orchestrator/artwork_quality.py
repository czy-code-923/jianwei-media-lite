"""Artwork profiles and storage estimates for a mixed movie/episode library."""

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


def overview():
    from .capacity import status
    from .config import ROOT
    from .lite_storage import inventory
    import shutil

    with db.tx() as c:
        mix = c.execute("""SELECT count(*) AS total, count(*) FILTER (WHERE identity->>'media_type'='movie') AS movies
            FROM resources WHERE available AND retired_at IS NULL AND verified_at IS NOT NULL
              AND emby_item_id<>'' AND NOT labels?'invalid_media' AND identity->>'media_type' IN ('movie','tv')""").fetchone()
    count = mix['total']
    fraction = mix['movies'] / count if count else 0.65
    usage = inventory()['allocated']
    disk = shutil.disk_usage(ROOT)
    reserve = status()['reserve']
    # Use the actual disk, plus a 30 GiB comparison that includes its other data.
    other_used=disk.used-min(disk.used,usage)
    room=max(0,min(disk.total,30*1024**3)-other_used-reserve)
    live_room=max(0,disk.total-other_used-reserve)
    configured = int(db.setting('lite_storage', {}).get('metadata_budget_mib', 0))
    if configured:
        room = min(room, configured * 1024**2)
        live_room = min(live_room, configured * 1024**2)
    observed=round(usage*30000/count) if count else 0
    profiles = {}
    for key, spec in PROFILES.items():
        forecast = max(estimate(key, 30000, fraction),observed)
        profiles[key] = {'label':spec['label'], 'detail':spec['detail'], 'forecast_bytes':forecast,
                         'projected_fit':forecast<=room, 'fits_installation':forecast<=live_room,
                         'sizes':{role:spec[role]._asdict() for role in ('poster','backdrop','episode')}}
    state = db.setting('artwork_refresh', {})
    if state.get('status')=='running':
        from .automation import settings
        if not settings()['media_artwork']:state=state|{'last_error':'片库封面已关闭，队列保留'}
        elif db.system()['paused']:state=state|{'last_error':'全局自动化已暂停，队列保留'}
    return {'profile':selected(), 'profiles':profiles, 'target_count':30000, 'mapped':count,
            'allocated_bytes':usage, 'projected_room_bytes':room, 'installation_room_bytes':live_room,
            'refresh':state}
