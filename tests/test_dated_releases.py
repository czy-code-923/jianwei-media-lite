"""Cross-check release, localized folder and provider episode order."""
import pytest
from orchestrator import naming,series_release as release,title_identity as titles


@pytest.fixture(autouse=True)
def cached(monkeypatch):
    monkeypatch.setattr(titles,'alternative_aliases',lambda *_:None)


def info(season=2):
    return {'id':42,'name':'星旅行者','first_air_date':'2020-01-02','_aliases':['Star Traveller'],
            '_season':{'season_number':season,'air_date':'2021-01-02'}}


def accepted(parsed,meta):
    return release.confirms(parsed['series_anchor'],parsed['file_evidence'],meta,
        {'media_type':'tv','source':'tmdb','media_id':meta['id'],'season':parsed['season']})


@pytest.mark.parametrize('stem',[
    '[LoliHouse] Star Traveller - S02E03 [WebRip 1080p HEVC-10bit AAC]',
    '[Airota&VCB-Studio][Star_Traveller][S02E03][1080P][GB]',
    '[DMG] Star Traveller S02E03「星」 [BDRip][1080P](12345678)',
    '[Nekomoe kissaten][Star Traveller][S02E03][1080p][CHS]',
    'Star.Traveller.S02E03.1080p.NF.WEB-DL',
])
def test_anchored_season_alias_and_content_checks(stem):
    parsed=naming.parse('/drive/星旅行者 (2020)/Season 2/'+stem+'.mkv')
    assert (parsed['season'],parsed['episode'])==(2,3)
    assert accepted(parsed,info())
    assert not accepted(parsed,info(1))
    assert not accepted(parsed,info()|{'first_air_date':'2021-01-01'})
    assert not accepted(parsed,info()|{'_aliases':['Different Work']})
    assert not accepted(parsed|{'file_evidence':'Star Traveller Returns'},info())


def test_ordinal_only_for_independently_confirmed_directory():
    x=naming.parse('/drive/星旅行者 (2020)/Season 2/03 - 星旅行者 [1080P][AVC AAC].mp4')
    assert x.get('episode')==3 and accepted(x,info())
    for path in ('/drive/星旅行者 (2020)/Season 2/03 - 其他作品 [1080P].mp4',
                 '/drive/星旅行者 (2020)/03 - 星旅行者.mkv',
                 '/drive/星旅行者 (2020)/Season 2/03 - 星旅行者 S02E01-E03.mp4',
                 '/drive/星旅行者 (2020)/Season 2/S01E03.mkv',
                 '/drive/星旅行者 (2020)/Season 2/Unknown.20210101.S02E03.mkv',
                 '/drive/星旅行者 (2020)/Season 2/Star.Traveller.S00E03.mkv',
                 '/drive/星旅行者 (2020)/Season 2/Star.Traveller.2018.S02E03.mkv'):
        assert not naming.parse(path).get('series_anchor')


def test_pack_requires_bilingual_year_and_corresponding_provider_season():
    p='/drive/〖TeamNF〗星旅行者.Star.Traveller.2021.S02.1080p/Star.Traveller.2021.S02E03.mkv'
    x=naming.parse(p)
    assert accepted(x,info())
    assert not accepted(x,info()|{'_season':{'season_number':2,'air_date':'2022-02-03'}})
    assert not naming.parse(p.replace('Star.Traveller.2021.S02E','Other.2021.S02E')).get('series_anchor')
    assert not naming.parse(p.replace('2021.S02E','2019.S02E')).get('series_anchor')


def test_unsupported_bracket_is_not_removed():
    parsed=naming.parse('/drive/星旅行者 (2020)/S02/[Other][Star Traveller][S02E03].mkv')
    assert not accepted(parsed,info())
    assert release.clean('[DMG]')=='[DMG]'
    assert release.clean('DMG S02E03')=='DMG S02E03'


def test_credit_does_not_replace_a_work_or_change_season_numbering():
    parsed=naming.parse('/drive/星旅行者 (2020)/S02/[LoliHouse] Other Story - S02E03 [1080p].mp4')
    assert not accepted(parsed,info())
    assert not naming.parse('/drive/星旅行者 (2020)/Season 2/[DMG] Star Traveller S01E01.mp4').get('series_anchor')
    assert not naming.parse('/drive/星旅行者 (2020)/Season 2/[DMG] Star Traveller S02E01E02.mp4').get('series_anchor')


def test_release_label_is_not_a_global_synonym():
    anchor={'name':'绿箭侠','season_year':2013}
    meta={'id':1412,'name':'绿箭侠','original_name':'Arrow','first_air_date':'2012-10-10',
          '_season':{'season_number':2,'air_date':'2013-10-09'}}
    identity={'source':'tmdb','media_id':1412,'media_type':'tv','season':2}
    assert release.confirms(anchor,'Green Arrow',meta,identity)
    assert not release.confirms(anchor,'Green Arrow',meta,identity|{'media_id':42})
    assert not release.confirms(anchor,'Green Arrow',meta,identity|{'source':'tvdb'})
    assert not release.confirms(anchor,'Green Arrow Returns',meta,identity)
    assert not release.confirms(anchor|{'season_year':2015},'Green Arrow',meta,identity)
    assert not release.confirms(anchor|{'name':'Other Show'},'Green Arrow',meta,identity)
