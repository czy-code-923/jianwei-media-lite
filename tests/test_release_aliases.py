"""Release aliases must agree with the parsed file, directory and provider."""
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from orchestrator import db, naming, release_aliases as aliases, release_proof


def candidate(path):
    path = '/cloud/' + path
    return aliases.candidate(path, naming.parse(path))


def metadata(order):
    return {
        'id': order.provider_id, 'name': order.canonical, 'first_air_date': str(order.premiere),
        'genres': [{'id': 16}] if order.animation else [],
        '_season': {'season_number': order.season, 'episodes': [
            {'season_number': order.season, 'episode_number': n} for n in range(1, order.count + 1)
        ]},
    }


JOURNAL = ('汉化日记 (2019)/S02/[GM-Team][国漫][汉化日记+第2季]'
           '[God+Troubles+Me+Ⅱ][2020][S02E01][AVC][GB][1080P].mp4')
MASQUES = ("枪的假面舞会 (2015)/S01/[EMD][Lance N' Masques][S01E01]"
           "[GB_BIG5][X264_AAC][1280X720][D0FC7CDF].mkv")


def test_sequel_is_reachable_from_review_and_recognition_before_general_year_check():
    path = '/cloud/' + JOURNAL
    parsed = naming.parse(path)
    assert parsed['year'] == 2020
    order = release_proof.new_evidence(path, parsed)
    assert order.premiere == 2019 and order.season == 2
    assert release_proof.candidate(path, parsed) == order


@pytest.mark.parametrize('path,mid,year,season', [
    (JOURNAL, 94209, 2019, 2),
    ('汉化日记 (2019)/S03/[GM-Team][国漫][汉化日记+第3季]'
     '[God+Troubles+Me+Ⅲ][2022][S03E01][AVC][GB][1080P].mp4', 94209, 2019, 3),
    ('大理寺日志 (2020)/Season 2/[GM-Team][国漫][大理寺日志 第2季]'
     '[White Cat Legend 2nd Season][2022][S02E01][AVC][GB][1080P].mp4', 97878, 2020, 2),
    (MASQUES, 64078, 2015, 1),
    ('散华礼弥 (2012)/S01/[DHR&Hakugetsu][Sankarea][S01E01]'
     '[BDrip][1080P][AVC_Hi10P_FLAC_AAC].mkv', 62742, 2012, 1),
    ('时钟机关之星 (2017)/S01/[SumiSora][clockwork_planet][S01E01]'
     '[x265_aac](BD667118).mkv', 70636, 2017, 1),
    ('杀戮的天使 (2018)/S01/[DHR&MakariHoshiyume][Satsuriku no Tenshi]'
     '[S01E01][BIG5][BDRip][1080P][HEVC_P10_AAC].mp4', 80477, 2018, 1),
    ('末日时在做什么？有没有空？可以来拯救吗？ (2017)/S01/[KxIX]'
     'Shuumatsu Nani Shitemasuka Isogashii Desuka Sukutte Moratte Ii Desuka S01E01[GB][1080P].mp4',
     70639, 2017, 1),
    ('天降之物 (2009)/S02.1080p-VCB/[VCB-Studio] Sora no Otoshimono II '
     '[S02E01][Hi10p_1080p][x264_2flac].mkv', 37437, 2009, 2),
    ('大王饶命 (2021)/大王饶命.Your.Majesty.Spare.Your.Life.S01.2160p.WEB-DL.AAC.H.265-HappyWEB/'
     '大王饶命.Your.Majesty.Spare.Your.Life.S01E01.2160p.WEB-DL.AAC.H.265-HappyWEB.mp4',
     146339, 2021, 1),
])
def test_animated_release_requires_dated_root_and_numbered_season(path, mid, year, season):
    order = candidate(path.replace('E01', 'E12'))
    assert (order.provider_id, order.premiere, order.season, order.episode) == (mid, year, season, 12)
    assert order.animation and order.count == 12
    meta = metadata(order)
    assert order.confirms(meta)
    assert not order.confirms(meta | {'genres': []})
    assert not order.confirms(meta | {'first_air_date': '1901-06-01'})
    meta['_season']['episodes'].pop()
    assert not order.confirms(meta)
    assert candidate(path.replace('E01', 'E13')) is None
    assert candidate(path.replace(f'({year})', '(2000)')) is None
    assert candidate(path.split('/', 1)[1]) is None


def league(label, slug, date, season, episode=1, variant='1080p.NF'):
    release = f'{slug}.{date}.S{season:02d}'
    tail = f'.{variant}.WEB-DL.H264.DDP5.1-LeagueNF'
    return f'{label}.{release}{tail}/{release}E{episode:02d}{tail}.mkv'


@pytest.mark.parametrize('label,slug,year,season,variant,mid,premiere,count', [
    ('【League】超感猎杀', 'Sense8', 2017, 2, 'V2.1080p', 61664, 2015, 12),
    ('超感猎杀', 'Sense8', 2017, 2, '1080p.NF', 61664, 2015, 12),
    ('窈窕淑女', 'Trinkets', 2020, 2, 'V2.1080p.NF', 89852, 2019, 10),
    ('〖LeagueNF〗卧底', 'Undercover', 2020, 2, '1080p.NF', 86942, 2019, 10),
    ('眼镜蛇', 'Cobra.Kai', 2021, 4, '1080p.NF', 77169, 2018, 10),
    ('〖LeagueNF〗布兰奇区', 'Zone.Blanche', 2017, 1, 'V2.1080p', 70613, 2017, 8),
    ('〖LeagueNF〗布兰奇区', 'Zone.Blanche', 2019, 2, 'V2.1080p', 70613, 2017, 8),
    ('真相', 'True.Story', 2021, 1, '1080p.NF', 134029, 2021, 7),
    ('马里布救生队', 'Malibu.Rescue', 2019, 1, '1080p.NF', 85958, 2019, 8),
    ('性解密', 'Sex.Explained', 2020, 1, 'V2.1080p', 96815, 2020, 5),
])
def test_bilingual_pack_repeats_title_date_season_and_release(label, slug, year, season, variant,
                                                              mid, premiere, count):
    path = league(label, slug, year, season, count, variant)
    order = candidate(path)
    assert order.identity() == {'media_type': 'tv', 'media_id': mid, 'source': 'tmdb',
                                'season': season, 'year': premiere}
    assert order.count == order.episode == count and not order.animation
    meta = metadata(order)
    assert order.confirms(meta)
    assert not order.confirms(meta | {'name': '另一部剧'})
    assert not order.confirms(meta | {'id': 1})
    assert not order.confirms(meta | {'_provider': 'tvdb'})
    meta['_season']['episodes'][0]['season_number'] = 0
    assert not order.confirms(meta)
    assert candidate(path.replace(f'E{count:02}', f'E{count+1:02}')) is None
    assert candidate(path.replace(str(year), '2000', 1)) is None
    assert candidate(path.replace('/' + slug, '/Other')) is None
    assert candidate(path.replace('LeagueNF.mkv', 'Other.mkv')) is None
    assert candidate('另一部剧 (2017)/' + path) is None


def test_duplicated_release_name_requires_both_complete_spellings():
    path = league('眼镜蛇', 'Cobra.Kai', 2021, 3, variant='V2.1080p.NF')
    path = path.replace('/', '/Cobra.Kai.Tea').replace('.mkv', '.1080p.NF.WEB-DL.x264.DDP5.1-LeagueNF.mkv')
    order = candidate(path)
    assert (order.provider_id, order.season, order.episode) == (77169, 3, 1)
    assert candidate(path.replace('Tea', 'Other')) is None
    assert candidate(path.replace('.x264.', '.H265.')) is None
    assert candidate(path.replace('S03', 'S04')) is None


@pytest.mark.parametrize('slug,group,encode,mid', [
    ('Beyond.Evil', 'LAMBiC', '1080p.WEB.h264', 116612),
    ('Dear.My.Friends', 'ExREN', '1080p.NF.WEB-DL.DDP2.0.x264', 66434),
])
def test_undated_releases_need_another_episode_on_same_connector(monkeypatch, slug, group, encode, mid):
    folder = f'{slug}.S01.1080p.NF.WEB-DL.DDP2.0.x264-{group}'
    conn = Mock()
    monkeypatch.setattr(db, 'tx', lambda: nullcontext(conn))
    for episode, other in ((1, 16), (16, 1)):
        path = f'/cloud/{folder}/{slug}.S01E{episode:02d}.{encode}-{group}.mkv'
        resource = {'path': path, 'connector_id': 'drive-a'}
        order = aliases.candidate(path, naming.parse(path))
        assert order.provider_id == mid and order.episode == episode
        assert order.witness == f'{slug}.S01E{other:02d}.{encode}-{group}.mkv'
        conn.execute.return_value.fetchone.return_value = None
        assert not order.corroborated(resource)
        assert conn.execute.call_args.args[1] == ('drive-a', f'/cloud/{folder}/{order.witness}')
        conn.execute.return_value.fetchone.return_value = (1,)
        assert order.corroborated(resource)
        assert candidate('其他剧 (2021)' + path.removeprefix('/cloud')) is None
        assert candidate(path.replace(group, 'Other')) is None


def test_dated_release_with_episode_title_excludes_extras():
    tail = '.1080p.NF.WEB-DL.DD+5.1.Atmos.x264-iKA'
    path = f'The.Crew.2021.S01{tail}/The.Crew.S01E07.Ooof.Someone.Throw.a.Robe.on.Grandma{tail}.mkv'
    order = candidate(path)
    assert (order.provider_id, order.season, order.episode, order.count) == (116736, 1, 7, 10)
    for other in ('Trailer', 'Teaser', 'Deleted.Scenes', 'Extras', 'S01E08'):
        assert candidate(path.replace('Ooof', other)) is None
    assert candidate(path.replace('2021.', '')) is None


@pytest.mark.parametrize('path', [
    JOURNAL.replace('Ⅱ', 'Ⅲ'), JOURNAL.replace('[2020]', '[2019]'),
    JOURNAL.replace('GM-Team', 'Other'), JOURNAL.replace('S02/', 'S03/'),
    MASQUES.replace('EMD', 'Other'), MASQUES.replace('D0FC7CDF', '123'),
    MASQUES.replace('.mkv', '.nfo'), MASQUES.replace('E01', 'E01-E02'),
    league('高墙边的混乱', 'Fauda', 2018, 2, variant='V2.1080p.NF'),
    league('权力的堡垒', 'Borgen', 2012, 3),
    league('自由之缰', 'Free.Rein', 2018, 3), league('假如', 'What.If', 2019, 1),
    league('王国', 'The.Kingdom', 2021, 1), league('阴错阳差', 'Mismatched', 2020, 1),
    'Vip.S01.1080p.NF.WEB-DL.DDP2.0.x264-Imagine/Vip.S01E01.1080p.NF.WEB-DL.DDP2.0.x264-Imagine.mkv',
])
def test_conflicting_or_ambiguous_evidence_does_not_pick_an_id(path):
    assert candidate(path) is None


def test_stale_parse_or_manual_evidence_cannot_override_path():
    path = '/cloud/' + JOURNAL
    parsed = naming.parse(path)
    assert aliases.candidate(path, parsed)
    for change in ({'episode': True}, {'season': 3}, {'episode': 2}, {'media_type': 'movie'},
                   {'title': '其他剧'}, {'file_evidence': 'Other'}, {'year': 2019},
                   {'manual_reason': 'conflict'}, {'season_evidence': 'conflict'}, {'media_id': 42}):
        assert aliases.candidate(path, parsed | change) is None
    assert aliases.candidate('/[tmdb-42]' + path, parsed) is None
