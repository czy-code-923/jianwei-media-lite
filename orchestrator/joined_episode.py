"""A physical two-episode file is distinct from a release covering a range."""
import re
from pathlib import PurePosixPath

from .release_names import normalize, scope


_PAIR = re.compile(r'(?i)(?<![a-z0-9])S(\d{1,3})E(\d{1,4})(-?)E(\d{1,4})(?![a-z0-9])')


def parse(name, *, canonical=False):
    """Require explicit adjacent E tokens; allow the Emby spelling on output."""
    stem = normalize(PurePosixPath(name).stem)
    match = _PAIR.search(stem)
    if not match or (match[3] and not canonical):
        return None
    season, first, last = map(int, (match[1], match[2], match[4]))
    if not season or not first or last != first + 1:
        return None
    # Treat a second season token, an extra episode or a pack label as
    # ambiguous. Never extend S01E01E02 to e.g. S01E01E02-E10.
    if re.match(r'\s*[-~至到+,、]\s*\d+(?![a-zA-Z0-9])', stem[match.end():]):
        return None
    if scope(stem[:match.start()] + ' ' + stem[match.end():]):
        return None
    return season, first, last


def span(identity):
    if identity.get('media_type') not in ('tv', 'series') or not identity.get('joined_through'):
        return None
    if any(identity.get(k) is not None for k in ('episode_start', 'episode_end', 'season_start', 'season_end')):
        return None
    try:
        season, first, last = (int(str(identity[k])) for k in ('season', 'episode', 'joined_through'))
    except (KeyError, TypeError, ValueError):
        return None
    if 1 <= season <= 999 and 1 <= first < last <= 9999 and last == first + 1:
        return season, first, last
    return None


def numbers(identity):
    if 'joined_through' in identity:
        pair = span(identity)
        return pair[1:] if pair else ()
    return (int(identity['episode']),) if identity.get('episode') else ()


def matches(identity, name):
    pair = span(identity)
    return bool(pair and pair == parse(name, canonical=True))


def native_matches(identity, item):
    pair = span(identity)
    return bool(pair and tuple(str(n) for n in pair) == tuple(
        str(item.get(k)) for k in ('ParentIndexNumber', 'IndexNumber', 'IndexNumberEnd')))
