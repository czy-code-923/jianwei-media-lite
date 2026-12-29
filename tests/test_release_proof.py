import pytest
from orchestrator import naming,release_proof as proof


@pytest.mark.parametrize('path,expected',[
    ('乱马(1989)/Season 1/S01E161.mkv',(57706,1,161)),
    ('七龙珠 (1986)/Season 1.日语/七龙珠.S01E014.h265.1080p.FLAC.mkv',(76666,2,1)),
    ('七龙珠 (1986)/Season 1.国语/七龙珠 - S01E153 - 1080p AAC h264.mp4',(76666,6,21)),
    ('火影忍者(2002)/Season 3/S03E01.mp4',(46260,3,105)),
    ('火影忍者(2002)/Season 2/S02E52.mp4',(46260,2,104)),
    ('一念永恒 (2020)/A.Wil.Eternal.S01.2160p.WEB-DL.AAC.H265/A.Wil.Eternal.S01E003.2160p.WEB-DL.mp4',(107371,1,3)),
    ('虹猫蓝兔武侠系列 (2006)/S02.虹猫仗剑走天涯.The.Story.of.HongMao.and.LanTu.Complete.S02.2008.720p.WEB-DL.AAC.H264-OurTV/The.Story.of.HongMao.and.LanTu.S02.E1.天外飞仙.2008.720p.WEB-DL.AAC.H264-OurTV.mp4',(103270,3,1)),
    ('请回答.Reply.1994.S01.1080p.NF.WEB-DL/Reply.1994.S01E21.1080p.NF.WEB-DL.mkv',(58761,1,21)),
])
def test_verified_release_order(path,expected):
    path='/cloud/pack/'+path
    rule=proof.candidate(path,naming.parse(path))
    assert rule and (rule.provider_id,rule.season,rule.episode)==expected
    season={'season_number':rule.season,'name':rule.season_name,
            'episodes':[{'episode_number':rule.start+i} for i in range(rule.count)]}
    meta={'id':rule.provider_id,'name':rule.canonical,'first_air_date':str(rule.premiere),
          'genres':[{'id':16}],'_season':season}
    assert rule.confirms(meta)
    assert not rule.confirms(meta|{'id':42})
    assert not rule.confirms(meta|{'first_air_date':'1900'})
    assert not rule.confirms(meta|{'_season':season|{'episodes':season['episodes'][1:]}})
    season['episodes'][0]['episode_number']+=1
    assert not rule.confirms(meta)


@pytest.mark.parametrize('path',[
    '乱马(2024)/Season 1/S01E01.mkv','乱马(1989)/Season 1/其他剧.S01E01.mkv',
    '火影忍者(2002)/Season 2/S02E53.mkv','七龙珠 (1986)/Season 1.国语/七龙珠.S01E154.mp4',
    '七龙珠 (1986)/Season 1.国语/七龙珠Z.S01E100.mp4','乱马(1989)/Season 1/S01E01-E04.mp4',
    '火影忍者(2002)/Season 2/S03E01.mp4','七龙珠 (1986)/特殊篇/S00E01.mp4',
    '神奇宝贝第一季/Pokemon.1997.S01E083.WEB-DL.mp4',
])
def test_different_order_or_insufficient_evidence(path):
    path='/cloud/'+path
    assert not proof.candidate(path,naming.parse(path))



def test_ambiguous_title_requires_same_folder_and_verified_season():
    path='/cloud/生命树 (2026)/Season 1/生命树 - S01E05 - 第 5 集.mkv'
    r=proof.candidate(path,naming.parse(path))
    assert r and r.witness=='生命树 - S01E40 - 第 40 集.mkv'
    assert not r.confirms({'id':340542,'name':'生命树','first_air_date':'2026-02-07'})
    release='/cloud/动漫 已经整理/斗**********/Fights.Break.Sphere.S05.2160p/Fights.Break.Sphere.S05E63.2160p.WEB-DL.mp4'
    rule=proof.candidate(release,naming.parse(release))
    assert rule and rule.provider_id==79481 and rule.episode==63
    assert not proof.candidate(release.replace('动漫','剧集'),naming.parse(release))


def test_release_number_and_season_must_agree():
    path='/cloud/不死者之王 (2015)/Season 2/[ReinForce] Overlord II 01 (BDRip 1920x1080 x264 FLAC).mkv'
    rule=proof.candidate(path,naming.parse(path))
    assert rule and (rule.provider_id,rule.season,rule.episode)==(64196,2,1)
    other=path.replace('II','III')
    assert proof.candidate(other,naming.parse(other)) is None
    path='/pack/刀剑神域第二季.Sword.Art.Online.II.S01.1080p/Sword.Art.Online.II.S01E03.1080p.mkv'
    rule=proof.candidate(path,naming.parse(path))
    assert rule and (rule.provider_id,rule.season,rule.episode)==(45782,2,3)
    assert not proof.candidate(path.replace('第二季','第一季'),naming.parse(path))
