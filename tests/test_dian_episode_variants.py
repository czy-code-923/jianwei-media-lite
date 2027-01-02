"""Use the same episode evidence when choosing a card and reading its files."""
import pytest

from orchestrator import dian_browser, feeds, media


TV={'source':'tmdb','media_id':123,'media_type':'tv','season':1}
FEED={'kind':'share','name':'完美世界','config':{
    'identity':TV|{'episode_start':289,'episode_end':290},
    'title_hint':'完美世界','intake_titles':['Perfect World','完美世界动画版'],
    'dian_candidate':{'id':'sample'},'collection_only':True}}


def candidate(label,raw='S01E01等290个文件'):
    card=dian_browser.card_value({'text':f'作者\n{raw}\n{label}\n115\n4K\n324 GB',
                                  'titles':[raw],'unlocked':False})
    return {'kind':'cloud_share','title':'完美世界 (2021) '+raw+' '+card['scope'],
            'dian_raw_title':raw,'dian_scope':card['scope'],'dian_unlocked':False}


@pytest.mark.parametrize('label,expected',[
    ('第1季\n·\n第 1～290 集',{288,289,290}),
    ('第1季 · 第289集至第290集',{289,290}),
    ('第1季\n·\n第 289 集－第 290 集',{289,290}),
    ('第1季 · 第 289 集\n第 290 集',{289,290}),
    ('第1季 · 第 1-288 集\n第1季 · 第 290 集',{288,290}),
    ('第1季 · 第 1-288 集 | 第 290 集',{288,290}),
    ('第1季 · 第 1-288 集 / 第 290 集',{288,290}),
    ('第1季 · 第1集至第288集 / 第290集',{288,290}),
    ('第1季 · 第1-288+290集',{288,290}),
    ('第1季 · 第289+290集',{289,290}),
    ('第1季 · 第290集至第289集',set()),
    ('第1季 · 第 1-288 集\n第2季 · 第 290 集',set()),
    ('第1季',set()),
])
def test_separate_badges_do_not_invent_coverage(label,expected):
    row=candidate(label)
    assert {n for n in range(288,292) if media.matches(row,TV|{'episode':n},['完美世界'])}==expected


@pytest.mark.parametrize('token,expected',[
    ('S01EP289+EP291',{289,291}),('S01E289,E291',{289,291}),
    ('S01E289E290E291',{289,290,291}),('S01EP289-EP291',{289,290,291}),
])
def test_release_number_list_is_distinct_from_range(token,expected):
    raw=f'Perfect.World.{token}.2160p'
    row=candidate('第1季',raw)
    assert {n for n in range(288,293) if media.matches(row,TV|{'episode':n},['完美世界'])}==expected
    assert not feeds.entry_identity(FEED,raw+'.mkv')


@pytest.mark.parametrize('leaf',[
    '完美世界 - S01E289 - 289.mp4','完美世界.S01E289-S01E289.mp4',
    '完美世界.第1季.第289~289集.mkv','Perfect.World.S01EP289.2160p.mkv',
    '完美世界动画版.S1EP289.mkv','完美世界.EP289-2160p.mkv',
    'Perfect.World.S01E289-2026-01-02.2160p.mkv',
    'Perfect.World.S01E289-2026.2160p.mkv',
])
def test_same_number_is_one_episode_from_card_to_share(leaf):
    row=candidate('第1季',leaf)
    assert media.matches(row,TV|{'episode':289},['完美世界'])
    assert not media.matches(row,TV|{'episode':290},['完美世界'])
    assert not media.candidate_scope(row)['pack']
    assert feeds.entry_identity(FEED,'S01E01等290个文件/'+leaf)==TV|{'episode':289}


@pytest.mark.parametrize('leaf',[
    '其他剧.S01EP289.mp4','其他剧.EP289.mkv','完美世界.S01EP289.第2季.mp4',
    '完美世界.S01EP289.EP290.mkv','完美世界.S01EP289-EP290.mkv',
    '完美世界.S01EP289-S02EP289.mkv','完美世界.S01E289 - 290.mp4',
    '完美世界.S01E289 - 第290集.mp4','完美世界.第1季.第289集至第290集.mkv',
])
def test_never_transfer_conflicting_or_multi_episode_leaf_as_one(leaf):
    assert not feeds.entry_identity(FEED,leaf)
