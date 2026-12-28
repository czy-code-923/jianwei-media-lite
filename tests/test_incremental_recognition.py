"""Incremental recognition changes must improve evidence, not relax identity checks."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from orchestrator import (catalog, db, library_routes, media, metadata_policy,
                          naming, recognition, series_release, title_identity)

NO_MATCH='已按资料源优先级检索，未唯一确认片名；请手动指定资料'
MISMATCH='文件夹与文件名片名不一致，需人工选择，不自动格式化'
CHECK='剧名、年份、发布别名或季数未能交叉核实，保留原文件待确认'
NO_NUMBER='已识别剧名，但单个文件缺少明确集数；请手动指定季集'
ROOT='/cloud/星河之旅 (2018)/'
PACK='Star.Journey.2020.S01.1080p.WEB-DL/'
LEAF='Star.Journey.2020.S01E02.1080p.WEB-DL.mkv'
SCOPE='/cloud/星河之旅/S1/S1EP02.mkv'


def resource(path,reason=NO_MATCH,**old):
    parsed={'title':'星河之旅','media_type':'tv','season':1,'episode':2,**old}
    return {'id':'row','available':True,'retired_at':None,'emby_item_id':'','identity':{},
            'path':path,'size':100,'labels':{'recognition':{'state':'manual','reason':reason,'parsed':parsed}}}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(db,'tx',lambda:pytest.fail('unexpected database access'))
    monkeypatch.setattr(title_identity,'alternative_aliases',lambda *_:None)


@pytest.mark.parametrize('name', ['S1EP02','s01ep002','S01.EP02','S01E02 - S01E02'])
def test_unambiguous_number_with_existing_season_directory(name):
    path=f'/cloud/星河之旅/S1/{name}.mkv'
    parsed=naming.parse(path)
    assert (parsed['title'],parsed['season'],parsed['episode'])==('星河之旅',1,2)
    assert not parsed['file_evidence'] and naming.file_evidence(path) is None
    assert recognition.retry_evidence(resource(path,MISMATCH,episode=None))
    assert not recognition.retry_evidence(resource(path,MISMATCH,**parsed))


@pytest.mark.parametrize('name', ['S1EP01-EP02','S1EP01-E02','S1EP01-S2EP02',
                                 'S1EP01-S1EP02','S1EP01 S1EP03','S01E01 - S01E02',
                                 'S1EP00','S2EP01','S0EP01','S1EP01EP02','S1EP02 EP03',
                                 'S1EP02,EP03','S1EP02 第3集','S1EP02.第3季','S1EP02+03',
                                 'S1EP01.1x02','S1EP02.S03'])
def test_repeated_or_variant_number_never_takes_first_of_many(name):
    path=f'/cloud/星河之旅/S1/{name}.mkv'
    assert not naming.parse(path).get('episode')
    assert not recognition.retry_evidence(resource(path,NO_NUMBER,episode=None))


@pytest.mark.parametrize('season', ['Season 1 (2018)','Season 1  (2018)','S01.国语',
                                   'S01.粤日双语','S01.480p.日语'])
def test_decorated_season_requires_an_independent_dated_show(season):
    path=ROOT+season+'/S01E02.mkv'
    result=naming.parse(path)
    assert (result['title'],result['year'],result['episode'])==('星河之旅',2018,2)
    assert recognition.retry_evidence(resource(path,title='Season 1',file_evidence=''))
    assert not recognition.retry_evidence(resource(path,**result))
    assert not series_release.season_directory(season,'星****** (2018)')
    assert not series_release.season_directory(season,'星河之旅')
    assert not series_release.season_directory('S01 (2019)','星河之旅 (2018)')
    assert not series_release.season_directory('S01.其他作品','星河之旅 (2018)')


@pytest.mark.parametrize('release',[
    '[GreenSub&BLUE][Star_Journey][S01E02][1080p]',
    '[LY-RAW][BDRip][Star_Journey][S01E02][720P]',
    '[晨光字幕组&STAR_TEAM] Star Journey S01E02 [1080p]',
    '[Kamigami] Star Journey S1 - 02 [BD 1080p]',
    '[Kamigami] Star Journey - 02 [1920×1080 x264 AAC]',
    '[Kamigami] Star Journey - 02 [WebRip 1080p HEVC]',
])
def test_dated_fansub_needs_same_alias_and_season(release):
    path=ROOT+'Season 1/'+release+'.mkv'
    parsed=naming.parse(path)
    assert (parsed['year'],parsed['season'],parsed['episode'])==(2018,1,2)
    assert parsed['file_evidence']=='Star Journey'
    assert parsed['series_anchor']=={'name':'星河之旅','year':2018}
    assert recognition.retry_evidence(resource(path,CHECK,file_evidence='Credit | Star Journey'))
    assert not recognition.retry_evidence(resource(path,CHECK,**parsed))


def test_unrecognized_brackets_and_secondary_titles_are_preserved():
    assert series_release.clean('[GreenSub&BLUE][Star Journey]')=='[GreenSub&BLUE][Star Journey]'
    for group in ('Other','OTHER','GreenSub&Another Work'):
        path=ROOT+f'Season 1/[{group}][Star Journey][S01E02].mkv'
        assert group in naming.parse(path)['file_evidence']
    parsed=naming.parse(ROOT+'S1/[GM-Team][国漫][星河之旅][Wrong Show][S01E02].mp4')
    assert parsed['file_evidence']=='星河之旅 | Wrong Show'
    assert not title_identity.matches_names(parsed['file_evidence'],['星河之旅','Star Journey'])


def test_preserves_single_letter_before_independent_release_year():
    path='/cloud/韩剧：星河之旅.Journey.with.an.E.2018.S01/Journey.with.an.E.2018.S01E02.mkv'
    parsed=naming.parse(path)
    assert parsed['series_anchor']=={'name':'星河之旅','season_year':2018}
    assert parsed['file_evidence']=='Journey with an E'
    assert recognition.retry_evidence(resource(path,CHECK,file_evidence='Journey with an'))
    assert naming.parse('/cloud/Journey.with.an.E02.1080p.mkv')['episode']==2


@pytest.mark.parametrize('label',['content_changed','invalid_media','library_detached','disc_image'])
def test_retry_does_not_override_a_hold_or_existing_identity(label):
    row=resource(SCOPE,MISMATCH,episode=None)
    assert recognition.retry_evidence(row)
    assert not recognition.retry_evidence(row|{'labels':row['labels']|{label:True}})
    for change in ({'identity':{'media_id':99}}, {'emby_item_id':'mapped'},
                   {'available':False},{'retired_at':'2025-09-01'},{'labels':{}}):
        assert not recognition.retry_evidence(row|change)


def test_retry_only_allows_known_reasons_and_actual_new_information():
    assert not recognition.retry_evidence(resource('/cloud/名***********/S01.国语/S01E002.国语.mp4',title='S01 国语'))
    assert not recognition.retry_evidence(resource(ROOT+'S01/S01E02.mkv'))
    assert not recognition.retry_evidence(resource(ROOT+PACK+LEAF,episode=3))
    for reason in ('新的待确认原因','资料源没有该季集，保留原名并等待人工核实',
                   '资料源 tmdb 返回同名多部，请手动指定，未使用后续资料源猜测'):
        assert not recognition.retry_evidence(resource(SCOPE,reason,episode=None))
    row=resource(SCOPE,MISMATCH,episode=None)
    row['labels']['recognition']['state']='waiting'
    assert not recognition.retry_evidence(row)


def test_cross_year_requires_the_same_dated_release_and_explicit_season():
    path=ROOT+PACK+LEAF
    parsed=naming.parse(path)
    assert parsed['series_anchor']=={'name':'星河之旅','year':2018,'broadcast_year':2020}
    assert recognition.retry_evidence(resource(path,file_evidence='Star Journey'))
    assert not recognition.retry_evidence(resource(path,**parsed))
    for other in (ROOT+PACK+LEAF.replace('2020','2021'),ROOT+PACK+LEAF.replace('Star','Other'),
                  ROOT+PACK.replace('2020','2018')+LEAF,ROOT+PACK.replace('S01','S02')+LEAF,
                  ROOT+LEAF,ROOT+PACK+LEAF.replace('S01','S00')):
        assert not naming.parse(other).get('series_anchor')


@pytest.mark.parametrize('case,expected', [
    ('exact','matched'),('wrong-id','manual'),('wrong-title','manual'),('wrong-season','manual'),
    ('other-year','manual'),('unproven-year','manual'),('missing-episode','manual'),('ambiguous','manual'),
])
def test_cross_year_identification_checks_exact_provider_work_and_episode(monkeypatch,case,expected):
    calls=[]

    @contextmanager
    def tx():
        def execute(sql,args):
            calls.append(sql)
            return SimpleNamespace(fetchone=lambda:{'id':'row'})
        yield SimpleNamespace(execute=execute)

    episodes=[{'episode_number':2,'air_date':'2018-06-01'},{'episode_number':42,'air_date':'2020-01-01'}]
    meta={'id':42,'_title':'星河之旅','name':'星河之旅','original_name':'Star Journey',
          'first_air_date':'2018-05-20','_season':{'season_number':1,'episodes':episodes}}
    if case=='wrong-id':meta['id']=12
    if case=='wrong-title':meta['original_name']='Star Journey 2'
    if case=='wrong-season':meta['_season']['season_number']=2
    if case=='other-year':meta['first_air_date']='2019-01-01'
    if case=='unproven-year':episodes.pop()
    if case=='missing-episode':episodes.pop(0)
    results=[{'id':42,'name':'星河之旅','first_air_date':'2018-05-20'}]
    if case=='ambiguous':results.append(results[0]|{'id':43})
    monkeypatch.setattr(db,'tx',tx)
    monkeypatch.setattr(library_routes,'rules',lambda:[])
    monkeypatch.setattr(metadata_policy,'order',lambda:['tmdb'])
    monkeypatch.setattr(catalog,'available',lambda:[{'id':'tmdb','configured':True}])
    monkeypatch.setattr(catalog,'search',lambda *args,**kwargs:{'items':results})
    monkeypatch.setattr(media,'metadata',lambda *_:meta)
    row=resource(ROOT+PACK+LEAF)
    result=recognition.identify(row)
    assert result['state']==expected
    assert len(calls)==1
    if expected=='matched':
        identity=result['identity']
        assert (identity['media_id'],identity['season'],identity['episode'],identity['year'])==(42,1,2,2018)
        assert 'SET identity=' in calls[0]
    else:
        assert 'SET identity=' not in calls[0]
        assert not recognition.retry_evidence(row|{'labels':{'recognition':result}})
