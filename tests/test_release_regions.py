"""Offline PT filenames, alternate regions and joined episode boundaries."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from orchestrator import (catalog, db, library_routes, media, metadata_policy,
                          naming, recognition, series_release, title_identity)

PACK='/drive/欧美剧/野兽家族/Animal.Kingdom.2016.S01.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-NOGRP[rartv]/'
FILE='Animal.Kingdom.US.S01E03.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-NOGRP.mkv'
PAIR=FILE.replace('E03','E01E02')
AD='【更多电视剧集下载请访问 www.DDHDTV.com】【更多剧集打包下载请访问 www.DDHDTV.com】.MKV'
US=dict(id=66025,name='野兽家族',original_name='Animal Kingdom',first_air_date='2016-06-14',origin_country=['US'])
GB=dict(US,id=42,origin_country=['GB'])


def row(path):
    return dict(id='row',path=path,available=True,size=636976,identity={},labels={},emby_item_id='')


@pytest.fixture
def provider(monkeypatch):
    state=SimpleNamespace(hits=[US],episode_numbers=[1,2,3],metadata={},calls=[],writes=[])

    @contextmanager
    def tx():
        def execute(sql,args):
            state.writes.append(sql)
            return SimpleNamespace(fetchone=lambda:{'id':'row'})
        yield SimpleNamespace(execute=execute)

    def search(query,kind,source,**kwargs):
        state.calls.append(query)
        return {'items':[{k:v for k,v in item.items() if k!='origin_country'} for item in state.hits]}

    def meta(identity,*_):
        item=next(x for x in state.hits if x['id']==identity['media_id'])
        season={'season_number':identity.get('season',1),
                'episodes':[{'episode_number':n} for n in state.episode_numbers]}
        return item|{'_title':item['name'],'_season':season}|state.metadata

    monkeypatch.setattr(db,'tx',tx)
    monkeypatch.setattr(library_routes,'rules',lambda:[])
    monkeypatch.setattr(metadata_policy,'order',lambda:['tmdb'])
    monkeypatch.setattr(catalog,'available',lambda:[{'id':'tmdb','configured':True}])
    monkeypatch.setattr(catalog,'search',search)
    monkeypatch.setattr(media,'metadata',meta)
    monkeypatch.setattr(media,'search_metadata',meta)
    monkeypatch.setattr(title_identity,'alternative_aliases',lambda *_:None)
    return state


@pytest.mark.parametrize('folder', [PACK, '/drive/', '/drive/Other Show (2019)/Season 3/'])
def test_regional_episode_uses_leaf_only_when_unique(provider,folder):
    result=recognition.identify(row(folder+FILE))
    assert result['state']=='matched' and provider.calls==['Animal Kingdom']
    i=result['identity']
    assert (i['media_id'],i['season'],i['episode'])==(66025,1,3)
    assert 'joined_through' not in i and 'S01E03' in result['proposed_name']


def test_full_qualifying_file_precedes_wrong_dated_directory(provider):
    name='Animal.Kingdom.2016.S02E01.Eat.What.You.Kill.1080p.BluRay.mkv'
    result=recognition.identify(row('/drive/Other Show (2016)/Season 2/'+name))
    assert provider.calls==['Animal Kingdom'] and result['state']=='matched'
    assert result['identity']['season']==2 and result['identity']['episode']==1


@pytest.mark.parametrize(('suffix','expected'), [('US',66025),('UK',42)])
def test_same_name_editions_require_unique_origin(provider,suffix,expected):
    provider.hits=[GB,US]
    result=recognition.identify(row(PACK+FILE.replace('.US.',f'.{suffix}.')))
    assert result['state']=='matched' and result['identity']['media_id']==expected


@pytest.mark.parametrize('hits', [[GB],[US,dict(US,id=43)],[dict(US,origin_country=[])],
                                  [dict(US,origin_country=['US','GB'])],[US,dict(GB,origin_country=[])]])
def test_unverified_or_ambiguous_region_cannot_fall_back_to_folder(provider,hits):
    provider.hits=hits
    result=recognition.identify(row(PACK+FILE))
    assert result['state']=='manual' and all('SET identity=' not in sql for sql in provider.writes)


def test_a_subtitle_encoding_is_not_evidence_of_a_uk_release(provider):
    provider.hits=[GB,US]
    assert recognition.identify(row(PACK+FILE.replace('.US.','.GB.')))['state']=='manual'


@pytest.mark.parametrize('override',[dict(id=1),dict(original_name='Animal Kingdom II'),
                                     dict(_season={'season_number':2,'episodes':[{'episode_number':3}]})])
def test_stale_metadata_and_wrong_season_not_accepted(provider,override):
    provider.metadata=override
    assert recognition.identify(row(PACK+FILE))['state']=='manual'


@pytest.mark.parametrize('title',['The Last of Us','THE LAST OF US','THIS IS US','Animal Kingdom 2',
                                  'Animal Kingdom USA','Animal Kingdom | Stranger US','Animal KingdomUS'])
def test_non_edition_words_remain_intact(title):
    assert series_release.regional_title(title) is None


def test_joined_release_requires_both_episode_numbers_and_retains_span(provider):
    result=recognition.identify(row(PACK+PAIR))
    assert result['state']=='matched'
    i=result['identity']
    assert (i['season'],i['episode'],i['joined_through'])==(1,1,2)
    assert 'S01E01-E02' in result['proposed_name']
    for episodes in ([1],[2],[3]):
        provider.episode_numbers=episodes
        assert recognition.identify(row(PACK+PAIR))['state']=='manual'
    assert recognition.identify(row(PACK+PAIR),{'identity':{'source':'tmdb','media_id':66025,'media_type':'tv','season':2}})['state']=='manual'


@pytest.mark.parametrize('scope',['E01-E02','E01-E10','E01E03','E01E02E03','E02E01','E01E02.E04'])
def test_ranges_and_unverified_spans_are_not_joined(provider,scope):
    path=PACK+FILE.replace('E03',scope)
    assert not naming.parse(path).get('joined_through')
    assert recognition.identify(row(path))['state']=='manual'


def test_bumpers_do_not_use_a_provider_or_erase_the_original(provider):
    record=row(PACK+AD)
    assert recognition.identify(record)['state']=='skipped'
    assert not provider.calls and all('SET labels=' in sql for sql in provider.writes)
    assert not recognition.download_ad(record|{'size':1024**3})
    assert not recognition.download_ad(row(PACK+'野兽家族.S01E01.[www.DDHDTV.com].mkv'))
