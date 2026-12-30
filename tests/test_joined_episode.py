"""One physical video, one STRM, two independently covered episodes."""
from contextlib import nullcontext
from pathlib import PurePosixPath
from types import SimpleNamespace
import os
import time
import uuid
import xml.etree.ElementTree as ET

import pytest
from psycopg.types.json import Jsonb
from orchestrator import (api, db, episode_lookup, joined_episode, media, naming,
                          recognition, request_inventory, subscription_plan, workflow)
from orchestrator.adapters import Deferred
from orchestrator.security import seal
from test_automation import resource, row
from test_playback_intake import drive
from test_workflow import isolated


SERIES = dict(source='tmdb', media_type='tv', media_id=66025, season=1, category='western_tv')
PAIR = SERIES | dict(episode=1, joined_through=2)
RAW = 'Animal.Kingdom.US.S01E01E02.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-NOGRP.mkv'
META = dict(id=66025, _title='野兽家族', _season=dict(season_number=1, episodes=[
    dict(episode_number=1, name='First'), dict(episode_number=2, name='Second')]))


def test_only_explicit_adjacent_pair_is_a_physical_identity():
    assert joined_episode.parse(RAW)==(1,1,2)
    assert joined_episode.parse('Show.s01e09e10.mkv')==(1,9,10)
    for invalid in ('S01E01-E02', 'S01E01E03', 'S01E01E01', 'S01E02E01', 'S01E01E02E03',
                    'S01E01E02.E04', 'S01E01E02.S02', 'S01E01E02-E09', 'S01E01E02+3'):
        assert joined_episode.parse('Show.'+invalid+'.mkv') is None
    name=naming.standard_name(META,PAIR,RAW)
    assert 'S01E01-E02' in name and media.episode_number(name) is None
    assert media.asset_key(PAIR)!=media.asset_key(SERIES|{'episode':1})
    assert media.expected_episodes({},PAIR)=={1,2}
    assert workflow.coverage([{'name':name}],PAIR,[1,2])
    assert not workflow.coverage([{'name':name}],PAIR,[1])
    assert not workflow.coverage([{'name':'Show.S01E01.mkv'}],PAIR,[1,2])
    assert not workflow.coverage([{'name':name}],SERIES,[1,2])
    assert not media.valid_identity(PAIR|{'joined_through':5})
    assert not media.valid_identity(PAIR|{'episode_end':2})
    assert not episode_lookup.contains_number({'IndexNumber':1,'IndexNumberEnd':4},2)
    with pytest.raises(ValueError):workflow.create_job('invalid request',PAIR)


def test_single_strm_pair_requires_native_end_and_counts_twice_only_for_coverage(drive,tmp_path,monkeypatch):
    db.save_setting('gateway_secret',seal({'token':uuid.uuid4().hex}))
    db.save_setting('library_catalog_live',[dict(id='tv',name='欧美剧',paths=['/media/jianwei/catalog/western_tv'],type='tvshows')])
    db.save_setting('library_catalog_checked',int(time.time()))
    if os.name=='nt':monkeypatch.setattr(media,'_organize_guard',lambda _:nullcontext())
    monkeypatch.setattr(media,'metadata',lambda *a,**kw:META)
    monkeypatch.setattr(workflow,'OpenList',lambda row:SimpleNamespace(stat=lambda path:{'size':100}))
    rid=resource('/drive/'+RAW,identity=PAIR,account=drive)
    item=dict(Id='42',SeriesId='12',Type='Episode',IndexNumber=1,ParentIndexNumber=1)
    class Emby:
        def changed(self,paths):
            path,=[p for p in paths if p.endswith('.strm')]
            source=dict(Id='77', Path=path, Size=100, MediaStreams=[dict(Type='Video',Index=0,Codec='hevc')])
            item.update(Path=path,MediaSources=[source])
        def find(self,identity):
            return [dict(Id='12',Type='Series',Path=str(PurePosixPath(item['Path']).parent.parent))]
        def api(self,method,path,params):
            if method=='POST':
                assert path=='/Items/42/Refresh'
                return
            assert path=='/Items'
            return SimpleNamespace(json=lambda:dict(Items=[item],TotalRecordCount=1))
    monkeypatch.setattr(workflow,'adapter',lambda row:Emby())
    jid=recognition.queue_resource(rid)['id']
    def advance():
        with db.tx() as c:c.execute('UPDATE jobs SET next_run=now(),lease_until=NULL WHERE id=%s',(jid,))
        workflow.step(workflow.claim('joined-fixture'))
    advance()
    advance()
    target,=(tmp_path/'library').rglob('*.strm')
    assert 'S01E01-E02' in target.name and str(rid) in target.read_text(encoding='utf-8')
    xml=ET.parse(target.with_suffix('.nfo')).getroot()
    assert (xml.findtext('season'),xml.findtext('episode'),xml.findtext('episodenumberend'))==('1','1','2')
    assert xml.findtext('title')=='First / Second'
    with pytest.raises(Deferred,match='合并集'):advance()
    assert not row(rid)['emby_item_id']
    item.update(IndexNumberEnd=2)
    advance()
    advance()
    advance()
    saved=row(rid)
    assert saved['emby_item_id']=='42' and saved['emby_source_id']=='77' and saved['identity']['joined_through']==2
    assert episode_lookup.contains_number(item,2)
    with db.tx() as c:
        for n in (1,2,3):
            assert [r['id'] for r in subscription_plan.mapped_versions(c,SERIES|{'episode':n})]==([rid] if n<=2 else [])
        assert not subscription_plan.mapped_versions(c,SERIES|{'episode':2,'library_id':'private'})
        follow=dict(identity=SERIES,policy={'start_episode':1})
        subscription_plan.annotate_progress(c,[follow],'1080p')
        assert follow['follow_target']=={'season':1,'episode':3}
        c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled,next_run)
                     VALUES (%s,'joined',%s,'{}',true,now())""",(uuid.uuid4(),Jsonb(SERIES)))
        assert api.overview_subscriptions(c)[0]['latest_episode']==2
        request=dict(id=uuid.uuid4(),identity=SERIES|{'episode_start':1,'episode_end':2},policy={})
        proof=request_inventory.match(c,request)
        assert proof['complete'] and proof['covered']==2 and proof['resource_ids']==[str(rid)]
        assert api.task_pipeline(c)['resources']==1
