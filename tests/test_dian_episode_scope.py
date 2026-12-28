"""Dianying release cards, including cached cards without a separate filename."""
import pytest

from orchestrator import media


TV={'source':'tmdb','media_id':123,'media_type':'tv','season':1}


def card(raw,label='第1季',*,unlocked=False):
    return {'kind':'cloud_share','dian_unlocked':unlocked,'dian_scope':label,'dian_raw_title':raw,
            'title':f'牧神记 (2024) {raw} {label} 2160p','alt_title':f'牧神记 (2024) {label}'}


def matches(row,ep):
    return media.matches(row,TV|{'episode':ep},['牧神记'])


@pytest.mark.parametrize('filename',['牧神记.S01E115.2160p.mkv','牧神记 第115集.mp4','115 4K.mkv','EP115.WEB-DL.mkv'])
@pytest.mark.parametrize('unlocked',[True,False])
def test_season_label_does_not_widen_single_file(filename,unlocked):
    row=card(filename,unlocked=unlocked)
    assert media.candidate_scope(row)=={'season':1,'start':115,'end':115,'pack':False}
    assert matches(row,115) and not matches(row,116)


@pytest.mark.parametrize('filename',['第1季','S01E01.mp4 etc 115 files','2160p.mkv','2024.mkv','[tmdb=123].mkv'])
def test_unknown_pack_needs_file_verification_before_spending(filename):
    row=card(filename)
    assert not matches(row,115)
    assert not media.matches(row,TV|{'episode_start':1,'episode_end':115},['牧神记'])
    assert matches(row|{'dian_unlocked':True},115)


def test_old_cards_use_season_label_and_reuse_already_unlocked_pack():
    old={'kind':'cloud_share','title':'牧神记 (2024)  第1季  第1季','dian_scope':'第1季','dian_unlocked':True}
    assert matches(old,115) and media.candidate_scope(old)['pack']
    old['title']='牧神记 (2024) 牧神记.S01E114.4K.mkv 第1季'
    assert matches(old,114) and not matches(old,115)
    row={'kind':'cloud_share','title':'仙逆 (2023) 仙逆 1-172集 SDR增强版本 第1季 · 第 1-172 集 2160p',
         'dian_scope':'第1季 · 第 1-172 集','dian_unlocked':True}
    assert media.matches(row,TV|{'episode':172},['仙逆'])
    assert not media.matches(row,TV|{'episode':173},['仙逆'])


@pytest.mark.parametrize('episodes',[
    '第 1-3 集 / 第 5-7 集 / 第 9 集',
    '第 1-3、5-7、9 集',
    '第 1-3、5-7 集 / 第 9 集',
    '第 １—３，５～７，９ 集',
])
def test_collection_sample_does_not_fill_holes(episodes):
    row=card('S01E01.mp4 etc 7 files','第1季 · '+episodes)
    assert media.candidate_scope(row)['episodes']==[1,2,3,5,6,7,9]
    assert all(matches(row,n)==(n in [1,2,3,5,6,7,9]) for n in range(1,11))
    assert not media.matches(row,TV|{'episode_start':3,'episode_end':7},['牧神记'])
    assert media.matches(row,TV|{'episode_start':5,'episode_end':7},['牧神记'])


@pytest.mark.parametrize('raw,label',[
    ('S02E115.mkv','第1季 · 第 115 集'),
    ('S01E114.mkv','第1季 · 第 115 集'),
    ('S01E115.mkv','第1季 · 第 115 集 / 第2季 · 第 1 集'),
    ('S01E115.mkv','第1季 · 第 115-110 集'),
    ('[tmdb=999] S01E115.mkv','第1季 · 第 115 集'),
])
def test_reject_contradictions_even_when_alt_title_looks_valid(raw,label):
    assert not matches(card(raw,label)|{'alt_title':'牧神记 第1季 · 第 115 集'},115)


def test_non_dian_release_keeps_primary_episode():
    pt={'kind':'torrent','title':'牧神记.S01E114.2160p','alt_title':'牧神记 第1季 · 第 1-115 集'}
    assert matches(pt,114) and not matches(pt,115)
