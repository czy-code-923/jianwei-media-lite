import pytest

from orchestrator import naming, pokemon_release as pk, release_proof


def path(volume, episode):
    digit = '一二三四'[volume-1]
    year = pk.EDITIONS[volume][0]
    series = f'Pokemon.{year}.S0{volume}'
    folder = f'神奇宝贝第{digit}季.{series}.Complete.WEB-DL.720p.H264.AAC-OurTV国语中字'
    suffix = '\x7f' if volume == 2 else ''
    return f'/cloud/{folder}/{series}.E{episode:03d}.WEB-DL.720p.H264.AAC-OurTV{suffix}.mp4'


def test_all_local_numbers_preserve_offsets_without_duplicate_or_special():
    admitted = set()
    for volume, (_, count, _, _) in pk.EDITIONS.items():
        for i in range(1, count+1):
            f = path(volume, i)
            candidate = release_proof.candidate(f, naming.parse(f))
            if (volume == 1 and 64 <= i <= 97 or volume == 2 and i in (167, 168)
                    or volume == 4 and i > 142):
                assert not candidate
                continue
            assert candidate and candidate.provider_id == 60572 and candidate.premiere == 1997
            assert candidate.season > 0 and 1 <= candidate.episode <= candidate.count
            assert (candidate.season, candidate.episode) not in admitted
            admitted.add((candidate.season, candidate.episode))
    assert len(admitted) == 750


@pytest.mark.parametrize("vol,local,season,episode", [
    (1,37,1,37),(1,38,1,39),(1,63,1,64),(1,98,2,20),(1,247,5,40),(1,248,5,42),
    (1,271,5,65),(2,12,6,12),(2,13,6,14),(2,19,6,20),(2,20,6,23),(2,38,7,1),
    (2,116,8,27),(2,117,8,29),(2,166,9,25),(2,169,9,27),(2,188,9,46),
    (3,22,10,22),(3,23,10,25),(3,45,10,47),(3,46,10,49),(3,76,11,27),
    (3,77,11,30),(3,114,12,15),(3,115,12,17),(3,185,13,34),
    (4,40,14,40),(4,49,15,1),(4,76,15,28),(4,98,16,1),(4,142,16,45),
])
def test_cuts_and_season_boundaries(vol, local, season, episode):
    assert pk.target(vol, local)[:2] == (season, episode)


def test_edition_and_metadata_reject_conflicts(monkeypatch):
    f = path(3, 46)
    parsed = naming.parse(f)
    for alternate in (f.replace('第三季', '第四季'), f.replace('2006', '2007'),
                      f.replace('OurTV', 'Other'), f.replace('E046', 'E046-E047')):
        assert not pk.candidate(alternate, parsed)
    for conflict in ({'episode': 47}, {'season': 2}, {'media_id': 22}, {'manual_reason': 'conflict'}):
        assert not pk.candidate(f, parsed | conflict)
    rule = pk.candidate(f, parsed)
    ids = list(range(100, 152))
    monkeypatch.setitem(pk.ORDERS, rule.season, pk.sha256(','.join(map(str, ids)).encode()).hexdigest()[:24])
    rows = [{'id': v, 'episode_number': i+1, 'season_number': 10} for i, v in enumerate(ids)]
    meta = {'id': 60572, 'first_air_date': '1997-04-01', 'name': '宝可梦', 'genres': [{'id':16}],
            '_season': {'season_number': 10, 'episodes': rows}}
    assert rule.confirms(meta)
    rows[12]['id'] += 1
    assert not rule.confirms(meta)
