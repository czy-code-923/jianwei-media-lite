"""Conservative crosswalk for the four dated OurTV mainland Pokémon volumes.

Use TMDB aired season/episode numbers, never an episode group's list index.
Different broadcast edits have the same total length in volume one. Where
they disagree, or a pair of files represents one catalog item, do not guess.
"""
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
import re

from .release_proof import Order

# Year, last local episode (including specials), first TMDB season, counts.
EDITIONS = {
    1: (1997, 271, 1, (82, 36, 41, 52, 65)),
    2: (2002, 188, 6, (40, 52, 53, 46)),
    3: (2006, 185, 10, (52, 52, 53, 34)),
    4: (2010, 144, 14, (48, 49, 45)),
}

# Fingerprints of the ordered episode IDs, independent of translation and art.
# If a provider renumbers, splits or replaces an episode, fail closed until
# this particular season is checked again, even if its count did not change.
ORDERS = {
    1: '1babcf8dc18332a8749bf0ca', 2: 'a9185778225df2d8325c0e47',
    3: '2433c1e957d5de765b5ed133', 4: 'a463eecd0f0f1f82c2011b64',
    5: '54c64453e056077753ea03ab', 6: 'a187ac0850535ca6ded387e2',
    7: 'cd83306cb0206eb2389e3573', 8: '0adc906f6f30c452f5765db1',
    9: '0a88820ad6ac0da113f7166d', 10: '688d81f4d35d84cdfde05793',
    11: 'beeb2fa5baaea6b35989c848', 12: '3d437e92345cfd4756dc6bd2',
    13: '686f954b6a6c53151694db66', 14: '042b2de9140e34f9bc2f0e7a',
    15: '30b8ad0691e0c78aebacaab9', 16: '34c121a8ab88d0136890f284',
}
FILE = re.compile(r'Pokemon\.(\d{4})\.S0([1-4])\.?E([0-9]{3})\.WEB-DL\.720p\.H264\.AAC-OurTV\x7f?\.mp4')
AMBIGUOUS = '该发行版存在删集、合并集或特别篇差异，请核对实际分集内容后指定，未按文件序号猜测'


def target(volume, episode):
    _, limit, first, lengths = EDITIONS[volume]
    if not 1 <= episode <= limit:
        return None
    if volume == 1:
        # Two 271-episode cuts. Their missing holiday / island episodes differ.
        if 64 <= episode <= 97:
            return None
        episode += 0 if episode <= 37 else 1 if episode <= 63 else 4 if episode <= 247 else 5
    elif volume == 2:
        # Three omitted episodes and a recap. Two Deoxys parts share one ID.
        if episode in (167, 168):
            return None
        episode += 0 if episode <= 12 else 1 if episode <= 19 else 4 if 117 <= episode <= 166 else 3
    elif volume == 3:
        # Omitted 23/24, recap 48, 80/81 and recap 120 in aired numbering.
        episode += sum(delta for after, delta in ((22, 2), (45, 1), (76, 2), (114, 1)) if episode > after)
    # Volume four ends with two specials. Gaps in the drive never shift offsets.
    for season, count in enumerate(lengths, first):
        if episode <= count:
            return season, episode, count
        episode -= count
    return None


def edition(path):
    file = PurePosixPath(path)
    match = FILE.fullmatch(file.name)
    if not match:
        return None
    year, volume, episode = map(int, match.groups())
    label = '一二三四'[volume-1]
    name = rf'神奇宝贝第{label}季\.?Pokemon\.{year}\.S0{volume}\.Complete\.WEB-DL\.720p\.H264\.AAC-OurTV国语中字'
    if year != EDITIONS[volume][0] or not re.fullmatch(name, file.parent.name):
        return None
    return volume, episode


@dataclass(frozen=True)
class EditionOrder(Order):
    def corroborated(self, resource, *, connection=None):
        from . import db
        file = PurePosixPath(resource['path'])
        volume, episode = edition(file)
        last = EDITIONS[volume][1]
        # Only indexed sibling paths. No directory list or open of video files.
        # Some copies of the second volume mix a literal DEL immediately
        # before .mp4 and a plain suffix. Compare evidence only: never use a
        # normalized path to fetch, move, merge or delete a resource.
        stem = file.stem.removesuffix('\x7f')
        groups = []
        for n in {1, last, episode}:
            prefix = stem.replace(f'E{episode:03d}.', f'E{n:03d}.', 1)
            groups.append({str(file.with_name(prefix + suffix)) for suffix in ('.mp4', '\x7f.mp4')})
        witnesses = sorted(set().union(*groups))
        with (db.tx() if connection is None else nullcontext(connection)) as conn:
            # Match resource_cloud_path's collation. A default-collation ANY
            # would read the entire drive once per episode in the queue.
            found = conn.execute("""SELECT path FROM resources
                WHERE connector_id=%s AND path COLLATE "C"=ANY(%s::text[]) AND available AND size>0
                AND retired_at IS NULL AND missing_since IS NULL
                AND (expires_at IS NULL OR expires_at>now())
                AND NOT labels ?| array['invalid_media','content_changed','library_detached',
                    'stream_mismatch','primary_deleted','mapping_quarantine']""",
                (resource.get('connector_id'), witnesses)).fetchall()
        paths = {row['path'] for row in found}
        return (str(file) in paths and len(paths) == len(found) == len(groups)
                and all(len(group & paths) == 1 for group in groups))

    def confirms(self, meta):
        if not super().confirms(meta):
            return False
        rows = sorted(meta['_season']['episodes'], key=lambda e: e['episode_number'])
        if not all(type(e.get('id')) is int and e.get('show_id', 60572) == 60572 for e in rows):
            return False
        ids = ','.join(str(e['id']) for e in rows)
        return sha256(ids.encode('ascii')).hexdigest()[:24] == ORDERS[self.season]


def candidate(path, parsed):
    local = edition(path)
    if not local:
        return None
    volume, episode = local
    if (parsed.get('media_type') != 'tv' or parsed.get('media_id') or parsed.get('manual_reason')
            or parsed.get('season') != volume or parsed.get('episode') != episode
            or parsed.get('year') != EDITIONS[volume][0] or parsed.get('file_evidence') != 'Pokemon'
            or parsed.get('title') not in ('Pokemon', '神奇宝贝')):
        return None
    mapped = target(volume, episode)
    if mapped:
        season, number, count = mapped
        return EditionOrder(60572, '宝可梦', 1997, season, count, number)
