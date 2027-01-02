"""Partial cloud collections are browse-only until the user picks an exact segment."""
import pytest
from orchestrator import management, media, sources

TV={'media_type':'tv','source':'tmdb','media_id':123,'season':1}
QUERY=TV|{'episode_start':289,'episode_end':290}


def card(label,raw='S01E01.mp4 etc 290 files'):
    return {'id':'pack','kind':'cloud_share','source':'site','dian_unlocked':False,
            'dian_raw_title':raw,'dian_scope':label,'title':f'完美世界 {raw} {label} 2160p',
            'size':500,'seeders':1}


@pytest.mark.parametrize('label,expected',[
    ('第1季 · 第1-289集',[289]),
    ('第1季 · 第1-288、290集',[290]),
    ('第1季 · 第1-288集',[]),
    ('第1季 · 第1-288、291集',[]),
    ('第2季 · 第1-289集',[]),
    ('第1季',[]),
])
def test_intersection_never_authorizes_an_incomplete_pack(label,expected):
    candidate=card(label)
    assert not media.matches(candidate,QUERY,['完美世界'])
    targets=media.browse_targets(candidate,QUERY,['完美世界'])
    assert targets==[TV|{'episode_start':n,'episode_end':n} for n in expected]
    for target in targets:
        narrowed=management.selected_identity(target,management.search_scope(candidate))
        assert narrowed==TV|{'episode':target['episode_start']}
        assert media.matches(candidate,narrowed,['完美世界'])


def test_browse_overlap_respects_identity_and_storage_boundaries():
    candidate=card('第1季 · 第1-289集')
    assert not media.browse_targets(candidate,QUERY,['其他作品'])
    assert not media.browse_targets(candidate|{'dian_raw_title':'[tmdb=999] S01E01.mp4'},QUERY,['完美世界'])
    assert not media.browse_targets(candidate,TV|{'episode':290},['完美世界'])
    assert not media.browse_targets({'title':'完美世界.S01E001-E289.2160p'},QUERY,['完美世界'])


@pytest.mark.parametrize('cached',[False,True])
def test_only_search_can_offer_a_partial_collection(monkeypatch,cached):
    from orchestrator import rss_rules
    candidate=card('第1季 · 第1-289集')|{'dian_unlocked':True}
    rows={'site':{'kind':'dianying','id':'site','config':{},'enabled':True}}
    monkeypatch.setattr(sources,'catalog',lambda:rows)
    monkeypatch.setattr(sources,'acquired_collections',lambda *_:[candidate] if cached else [])
    monkeypatch.setattr(sources,'query',lambda *a:[] if cached else [candidate])
    monkeypatch.setattr(rss_rules,'candidates',lambda *_:[])
    args=(QUERY,'完美世界',['完美世界'],{'mode':'cloud_direct'})
    assert sources.collect(*args,browse_only=True)==[candidate]
    assert sources.collect(*args)==[]
    assert sources.collect(*args,selected=candidate)==[]
