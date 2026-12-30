"""Bound native episode reads to the requested paths or a verified single number."""
from .adapters import Deferred, UpstreamError

FIELDS = 'Path,ProviderIds,MediaSources,MediaStreams'
PAGE = 128
PAGE_LIMIT = 32
PRIVATE_ROOT = '/media/jianwei/private/'


def paths(item):
    values = [item.get('Path'), *(s.get('Path') for s in item.get('MediaSources') or [])]
    return {p for p in values if isinstance(p, str) and p}


def in_library(item, roots=None):
    """A private copy must not satisfy a public search or ordinary ingest."""
    if roots is not None:
        return any((item.get('Path') or '').startswith(root.rstrip('/') + '/') for root in roots)
    return not any(p.startswith(PRIVATE_ROOT) for p in paths(item))


def episode_matches(item, series, season):
    if item.get('Type', 'Episode') != 'Episode' or not item.get('Id'):
        return False
    if item.get('SeriesId') and str(item['SeriesId']) != str(series):
        return False
    return not season or int(item.get('ParentIndexNumber') or season) == season


def contains_number(item, number):
    first = int(item.get('IndexNumber') or 0)
    return first == number or (first > 0 and number == first + 1 and str(item.get('IndexNumberEnd')) == str(number))


def lookup(emby, series, season, *, native_paths=None, number=None, roots=None):
    """Do not materialize a series. Only retain entries for the current job."""
    from . import playback_intake
    wanted = set(native_paths or ())
    if not wanted and not number:
        return []
    season = int(season or 0)
    number = int(number or 0)
    endpoint = '/Shows/' + str(series) + '/Episodes'
    params = {'Fields': FIELDS, 'EnableTotalRecordCount': 'true'}
    if season:
        params['Season'] = season

    # Most imports are one new file, even in series with thousands of entries.
    # Some Emby releases ignore Path or StartIndex. Never trust row position.
    if len(wanted) == 1 or (number > PAGE and season):
        if wanted:
            url = '/Items'
            query = params | {'ParentId': str(series), 'IncludeItemTypes': 'Episode', 'Recursive': 'true',
                              'Path': next(iter(wanted)), 'Limit': 2}
            query.pop('Season', None)
        else:
            url = endpoint
            query = params | {'StartIndex': number - 1, 'Limit': 1}
        try:
            result = emby.api('GET', url, params=query).json()
        except UpstreamError as exc:
            if exc.status not in (400, 404) or isinstance(exc, Deferred):
                raise
        else:
            rows = result.get('Items') or []
            if len(rows) == 1 and episode_matches(rows[0], series, season):
                if wanted and wanted <= paths(rows[0]):
                    return rows
                if number and contains_number(rows[0], number) and in_library(rows[0], roots):
                    return rows

    matched = []
    missing = wanted.copy()
    start = 0
    seen = set()
    # A relay step gets at most one fallback page after the exact path /
    # number query. An incomplete season must never count as a missing file.
    for _ in range(1 if playback_intake.proxy_episode.get() else PAGE_LIMIT):
        data = emby.api('GET', endpoint, params=params | {'StartIndex': start, 'Limit': PAGE}).json()
        rows = data.get('Items')
        if not isinstance(rows, list):
            break
        total = data.get('TotalRecordCount')
        if not rows and total is not None and start < total:
            break
        for item in rows:
            item_id = str(item.get('Id') or '')
            if not item_id or item_id in seen:
                raise Deferred('Emby 剧集分页重复或缺少编号，等待重新核实', retry_after=90)
            seen.add(item_id)
            if not episode_matches(item, series, season):
                continue
            if wanted:
                hits = wanted & paths(item)
                if hits:
                    matched.append(item)
                    missing.difference_update(hits)
            elif contains_number(item, number) and in_library(item, roots):
                matched.append(item)
        start += len(rows)
        if (wanted and not missing) or (number and matched):
            return matched
        if (total is not None and start >= total) or (total is None and len(rows) < PAGE):
            return matched
    raise Deferred('Emby 剧集分页暂未读全，未将未核实集数视为缺集', retry_after=120)
