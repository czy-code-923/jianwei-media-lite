"""Exact release spellings with independent directory and filename evidence."""
from __future__ import annotations

from pathlib import PurePosixPath
import re
from typing import TYPE_CHECKING
from unicodedata import normalize

from . import series_release, title_identity

if TYPE_CHECKING:
    from .release_proof import Order


# Dated Chinese series directory, season -> provider, release year, count,
# exact group/title pattern. The two years have different meanings for sequels.
ANIMATED = {
    ('汉化日记', 2019, 2): (94209, 2020, 12,
        r'\[GM-Team\]\[国漫\]\[汉化日记\+第2季\]\[God\+Troubles\+Me\+II\]\[2020\]\[{}\]\[AVC\]\[GB\]\[1080P\]'),
    ('汉化日记', 2019, 3): (94209, 2022, 12,
        r'\[GM-Team\]\[国漫\]\[汉化日记\+第3季\]\[God\+Troubles\+Me\+III\]\[2022\]\[{}\]\[AVC\]\[GB\]\[1080P\]'),
    ('大理寺日志', 2020, 2): (97878, 2022, 12,
        r'\[GM-Team\]\[国漫\]\[大理寺日志 第2季\]\[White Cat Legend 2nd Season\]\[2022\]\[{}\]\[AVC\]\[GB\]\[1080P\]'),
    ('散华礼弥', 2012, 1): (62742, 2012, 12,
        r'\[DHR&Hakugetsu\]\[Sankarea\]\[{}\]\[BDrip\]\[1080P\]\[AVC_Hi10P_FLAC_AAC\]'),
    ('时钟机关之星', 2017, 1): (70636, 2017, 12,
        r'\[SumiSora\]\[clockwork_planet\]\[{}\]\[x265_aac\]\([A-Fa-f0-9]{8}\)'),
    # The release also contains a thirteenth file. Only numbered episodes
    # 01–12 belong to the provider's first season.
    ('枪的假面舞会', 2015, 1): (64078, 2015, 12,
        r"\[EMD\]\[Lance N' Masques\]\[{}\]\[GB_BIG5\]\[X264_AAC\]\[1280X720\]\[[A-Fa-f0-9]{8}\]"),
    ('杀戮的天使', 2018, 1): (80477, 2018, 12,
        r'\[DHR&MakariHoshiyume\]\[Satsuriku no Tenshi\]\[{}\]\[BIG5\]\[BDRip\]\[1080P\]\[HEVC_P10_AAC\]'),
    ('末日时在做什么?有没有空?可以来拯救吗?', 2017, 1): (70639, 2017, 12,
        r'\[KxIX\]Shuumatsu Nani Shitemasuka Isogashii Desuka Sukutte Moratte Ii Desuka {}\[GB\]\[1080P\]'),
}

# Bilingual release directory, season year and season -> exact TMDB order.
LEAGUE = {
    ('超感猎杀', 'Sense8', 2017, 2): (61664, '超感猎杀', 2015, 12),
    ('窈窕淑女', 'Trinkets', 2020, 2): (89852, 'Trinkets', 2019, 10),
    ('卧底', 'Undercover', 2020, 2): (86942, '卧底', 2019, 10),
    ('眼镜蛇', 'Cobra.Kai', 2021, 3): (77169, 'Cobra Kai', 2018, 10),
    ('眼镜蛇', 'Cobra.Kai', 2021, 4): (77169, 'Cobra Kai', 2018, 10),
    ('布兰奇区', 'Zone.Blanche', 2017, 1): (70613, '深山茫区', 2017, 8),
    ('布兰奇区', 'Zone.Blanche', 2019, 2): (70613, '深山茫区', 2017, 8),
    ('真相', 'True.Story', 2021, 1): (134029, '真相', 2021, 7),
    ('马里布救生队', 'Malibu.Rescue', 2019, 1): (85958, '马里布救生队：剧集版', 2019, 8),
    ('性解密', 'Sex.Explained', 2020, 1): (96815, '性爱解密', 2020, 5),
}
PACK = re.compile(
    r'(?:【League】|〖LeagueNF〗)?([^.]+)\.([A-Za-z0-9.]+)\.(\d{4})\.S(\d{2})\.'
    r'((?:V2\.)?1080p\.(?:NF\.)?WEB-DL\.H264\.DDP5\.1-LeagueNF)')

# Only these two complete, uniquely identified releases have no dates.
# Require another episode of the very same release via Order.corroborated.
KOREAN = {
    'Dear My Friends': (66434, '我亲爱的朋友们', 2016, 'ExREN', '1080p.NF.WEB-DL.DDP2.0.x264-ExREN'),
    'Beyond Evil': (116612, '怪物', 2021, 'LAMBiC', '1080p.WEB.h264-LAMBiC'),
}


def candidate(path, parsed) -> Order | None:
    from . import naming
    from .release_proof import Order

    season, episode = parsed.get('season'), parsed.get('episode')
    if (parsed.get('media_type') != 'tv' or parsed.get('manual_reason') or parsed.get('media_id')
            or parsed.get('season_evidence') or not parsed.get('file_evidence') or not isinstance(parsed.get('title'), str)
            or type(season) is not int or season < 1 or type(episode) is not int or episode < 1):
        return None
    file = PurePosixPath(normalize('NFKC', path.replace('\\', '/')))
    if (file.suffix.lower() not in ('.mkv', '.mp4') or title_identity.sample(str(file))
            or naming.PROVIDER_TAG.search(str(file))):
        return None
    parent = file.parent.name
    root = series_release.DATED.fullmatch(file.parent.parent.name)
    title, year, leaf = parsed.get('title'), parsed.get('year'), parsed['file_evidence']
    pair = f'S{season:02d}E{episode:02d}'
    if root:
        name, premiere = root[1], int(root[2])
        rule = ANIMATED.get((name, premiere, season))
        if rule:
            mid, broadcast, count, pattern = rule
            if (title == name and year == broadcast and episode <= count
                    and parent in (f'S{season:02d}', f'Season {season}')
                    and re.fullmatch(pattern.replace('{}', pair), file.stem)
                    # Match the raw release above, then reproduce the parser's
                    # evidence after it strips recognized credits (GM-Team).
                    and naming.title_evidence(series_release.clean(file.stem, dated=True)) == leaf):
                return Order(mid, name, premiere, season, count, episode)
            return None
        if (name, premiere, season) == ('天降之物', 2009, 2) and episode <= 12:
            if (parent == 'S02.1080p-VCB' and title == 'S02' and year is None and leaf == 'Sora no Otoshimono II'
                    and file.stem == f'[VCB-Studio] Sora no Otoshimono II [{pair}][Hi10p_1080p][x264_2flac]'):
                return Order(37437, name, premiere, season, 12, episode)
            return None
        if (name, premiere, season) == ('大王饶命', 2021, 1) and episode <= 12:
            prefix = '大王饶命.Your.Majesty.Spare.Your.Life.'
            tail = '.2160p.WEB-DL.AAC.H.265-HappyWEB'
            if (parent == prefix + 'S01' + tail and file.stem == prefix + pair + tail
                    and year in (None, premiere) and leaf == '大王饶命 Your Majesty Spare Your Life'
                    and title in (name, leaf)):
                return Order(146339, name, premiere, season, 12, episode)
            return None
    pack = PACK.fullmatch(parent)
    if pack:
        local, slug, date, number, tail = pack.groups()
        rule = LEAGUE.get((local, slug, int(date), int(number)))
        foreign = slug.replace('.', ' ')
        if (not rule or season != int(number) or year != int(date)
                or title not in (local, local + ' ' + foreign)):
            return None
        mid, canonical, premiere, count = rule
        if root and (root[1] not in (local, canonical, foreign) or int(root[2]) != premiere):
            return None
        expected = f'{slug}.{date}.{pair}.{tail}'
        # One release has a duplicated title and encode suffix. The whole
        # spelling is required, never a substring match on the second title.
        if mid == 77169 and season == 3 and leaf == 'Cobra Kai TeaCobra Kai':
            expected = 'Cobra.Kai.Tea' + expected + '.1080p.NF.WEB-DL.x264.DDP5.1-LeagueNF'
        elif leaf != foreign:
            return None
        if episode <= count and file.stem == expected:
            return Order(mid, canonical, premiere, season, count, episode, animation=False)
    if season != 1 or title != leaf:
        return None
    if title == 'The Crew' and year == 2021 and episode <= 10:
        tail = '.1080p.NF.WEB-DL.DD+5.1.Atmos.x264-iKA'
        if (parent == 'The.Crew.2021.S01' + tail
                and (not root or root[1] in ('The Crew', '维修狂人') and root[2] == '2021')
                and re.fullmatch(r'The\.Crew\.' + pair + r"(?:\.[A-Za-z']+){1,20}" + re.escape(tail), file.stem)
                and not re.search(r'(?i)\.(?:sample|preview|trailer|teaser|bonus|extras?|featurette|deleted\.scenes)\.', file.stem)):
            return Order(116736, '维修狂人', 2021, 1, 10, episode, animation=False)
    if title in KOREAN and episode <= 16:
        mid, canonical, premiere, group, tail = KOREAN[title]
        if year not in (None, premiere) or root and (root[1] not in (title, canonical) or int(root[2]) != premiere):
            return None
        slug = title.replace(' ', '.')
        if (parent == f'{slug}.S01.1080p.NF.WEB-DL.DDP2.0.x264-{group}'
                and file.name == f'{slug}.{pair}.{tail}.mkv'):
            witness = f'{slug}.S01E{1 if episode == 16 else 16:02d}.{tail}.mkv'
            return Order(mid, canonical, premiere, 1, 16, episode, animation=False, witness=witness)
    return None
