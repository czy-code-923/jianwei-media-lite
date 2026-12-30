"""Existing-file foreground intake with PostgreSQL leases and fixture providers.

Set JW_PACED_EPISODE_REALTIME=1 and run pytest -s -k single_episode_timing
to preserve actual wait times. Measurement starts at indexed-file lookup
or verification, with an already-stable viewer. External provider search,
download, transfer, network latency and the player's first frame are excluded.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import PurePosixPath
import json
import os
import time
import uuid

import httpx
import pytest
from psycopg.types.json import Jsonb

from orchestrator import (adapters, api, db, indexer, media, play_capacity,
                          playback_intake, queue_service, subscription_windows,
                          workflow)
from orchestrator.security import seal
from test_automation import resource
from test_playback_intake import decision, drive, job, start
from test_workflow import isolated


SERIES = dict(source='tmdb', media_id=12345, media_type='tv', season=1, category='chinese_tv')
EPISODE = SERIES | {'episode':6}
FILE = '/drive/Fixture.S01E06.mkv'
ROOT = '/media/jianwei/catalog/chinese_tv'


def queue_episode(cid, origin, *, verified=False):
    rid=resource(FILE,identity=EPISODE,account=cid)
    policy={'mode':'cloud_direct','organize_cloud':False}
    with db.tx() as c:
        if verified:c.execute('UPDATE resources SET verified_at=now() WHERE id=%s',(rid,))
        row=c.execute('SELECT * FROM resources WHERE id=%s',(rid,)).fetchone()
        ctx={'files':[workflow.resource_entry(row)],'expected':[6]}
        if origin=='follow':
            sid=uuid.uuid4()
            c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled,next_run)
                VALUES(%s,'Fixture',%s,%s,true,now()+interval '1 hour')""",
                      (sid,Jsonb(SERIES),Jsonb(policy)))
            policy['_subscription_id']=str(sid)
        elif origin=='search':
            ctx['search_result_id']=str(uuid.uuid4())
        elif origin=='request':
            policy['_request_origin']=True
        jid=workflow.create_job('Fixture',EPISODE,policy,context=ctx,conn=c)['id']
        if origin in ('request','linked'):
            c.execute("""INSERT INTO requests(require_key,job_id,status,payload)
                         VALUES ('episode',%s,'accepted','{}')""",(jid,))
        state,progress=('importing',80) if verified else ('verifying',70)
        c.execute('UPDATE jobs SET state=%s,progress=%s WHERE id=%s',(state,progress,jid))
    return jid,rid


@pytest.fixture
def server(drive,monkeypatch):
    """Use the real adapter account slots, Emby path lookup and STRM writer."""
    db.save_setting('gateway_secret',seal({'token':uuid.uuid4().hex}))
    db.save_setting('library_catalog_live',[dict(id='tv',name='国产剧',paths=[ROOT],type='tvshows')])
    db.save_setting('library_catalog_checked',int(time.time()))
    with db.tx() as c:
        for kind,port in [('emby',8096),('openlist',5244)]:
            cfg=dict(url=f'http://127.0.0.1:{port}',allow_private=True,interval_seconds=3,concurrency=1)
            c.execute("UPDATE connectors SET config=config||%s,secret=%s WHERE kind=%s",
                      (Jsonb(cfg),seal({'token':'fixture'}),kind))
    if os.name=='nt':
        monkeypatch.setattr(media,'_organize_guard',lambda _:nullcontext())
    meta={'id':12345,'_title':'Fixture','_season':{'season_number':1,
          'episodes':[{'episode_number':6,'name':'Episode 6'}]}}
    monkeypatch.setattr(media,'metadata',lambda *a,**kw:meta)
    state={'changes':[],'reads':0,'tracks':True}
    def respond(req):
        key=(req.method,req.url.path)
        if key==('POST','/api/fs/get'):
            assert req.url.port==5244 and json.loads(req.content)['path']==FILE
            with db.tx() as c:
                assert c.execute("SELECT 1 FROM account_leases WHERE connector_id=%s AND scope='api'",(drive,)).fetchone()
            state['reads']+=1
            return httpx.Response(200,json={'code':200,'data':{'size':100,'is_dir':False}})
        assert req.url.port==8096
        if key==('GET','/Library/VirtualFolders'):
            return httpx.Response(200,json=[dict(ItemId='tv',Name='国产剧',Locations=[ROOT],CollectionType='tvshows')])
        if key==('POST','/Library/Media/Updated'):
            paths=[x['Path'] for x in json.loads(req.content)['Updates']]
            assert all(path.startswith(ROOT+'/') for path in paths)
            state['changes'].extend(paths)
            return httpx.Response(204)
        if key==('POST','/Items/42/Refresh'):
            assert req.url.params['Recursive']=='false'
            return httpx.Response(204)
        assert key==('GET','/Items'),key
        if not state['changes']:
            assert req.url.params['AnyProviderIdEquals']=='tmdb.12345'
            return httpx.Response(200,json={'Items':[],'TotalRecordCount':0})
        path,=[p for p in state['changes'] if p.endswith('.strm')]
        if req.url.params.get('IncludeItemTypes')=='Series':
            item={'Id':'12','Type':'Series','ProviderIds':{'Tmdb':'12345'},
                  'Path':str(PurePosixPath(path).parent.parent)}
        else:
            assert req.url.params.get('Path')==path or req.url.params.get('Ids')=='42'
            tracks=[{'Type':'Video','Index':0,'Codec':'hevc'}] if state['tracks'] else []
            source={'Id':'77','Path':path,'Size':100,'MediaStreams':tracks}
            item={'Id':'42','Type':'Episode','SeriesId':'12','Path':path,
                  'ParentIndexNumber':1,'IndexNumber':6,'MediaSources':[source]}
        return httpx.Response(200,json={'Items':[item],'TotalRecordCount':1})
    client=httpx.Client
    monkeypatch.setattr(adapters.httpx,'Client',lambda **kw:client(transport=httpx.MockTransport(respond),**kw))
    return state


def advance(jid,real=False):
    with db.tx() as c:
        if not real:
            c.execute("UPDATE jobs SET next_run=now() WHERE id=%s",(jid,))
            c.execute("UPDATE operation_leases SET expires_at=now() WHERE key=%s",(playback_intake.PACE_KEY,))
            c.execute("UPDATE connectors SET next_allowed=now()")
            return
        mode=playback_intake.decision(c)['mode']
        seconds=c.execute("""SELECT extract(epoch FROM (greatest(next_run,
            (SELECT expires_at FROM operation_leases WHERE key=%s AND %s))-now())) AS wait
            FROM jobs WHERE id=%s""",(playback_intake.PACE_KEY,mode!='idle',
                                    jid)).fetchone()['wait']
    assert seconds<(65 if mode=='proxy' else 35)
    time.sleep(max(0,float(seconds))+.05)
    if mode=='proxy':
        # Simulate ongoing playback heartbeats between real paced steps.
        with db.tx() as c:
            c.execute("UPDATE proxy_transfers SET bytes=bytes+20000000,expires_at=now()+interval '60 seconds'")
            c.execute("UPDATE playback_leases SET expires_at=now()+interval '180 seconds'")


@pytest.mark.parametrize('mode,origin,tracks',[
    ('idle','request',True),('idle','follow',True),
    ('direct','request',False),('direct','follow',True),
    ('direct','search',True),('direct','linked',True),
    ('proxy','request',False),('proxy','follow',True),('proxy','linked',True),
])
def test_single_episode_timing(drive,server,tmp_path,mode,origin,tracks):
    real=os.environ.get('JW_PACED_EPISODE_REALTIME')=='1'
    server['tracks']=tracks
    backlog=job(drive,999)
    jid,rid=queue_episode(drive,origin)
    lookup=mode!='idle' and origin in ('request','follow')
    if lookup:
        with db.tx() as c:
            c.execute("UPDATE jobs SET state='searching',progress=0,context='{}' WHERE id=%s",(jid,))
    if mode!='idle':start(drive,mode)
    started=time.monotonic()
    events={}
    expected=[80,90,95,100 if tracks and mode!='idle' else 96]
    if lookup:expected.insert(0,70)
    if mode=='idle':expected.append(100)
    for index,progress in enumerate(expected):
        if index:advance(jid,real)
        assert decision()['mode']==mode
        assert queue_service.ready_lanes(False)['workflow_concurrency']
        assert workflow.work_once('foreground')
        events[progress]=round(time.monotonic()-started,3)
        with db.tx() as c:
            current=c.execute('SELECT state,progress,last_error FROM jobs WHERE id=%s',(jid,)).fetchone()
            assert current['progress']==progress,current
            assert c.execute('SELECT state FROM jobs WHERE id=%s',(backlog,)).fetchone()['state']=='verifying'
            mapped=c.execute('SELECT mapped FROM resource_search_names WHERE id=%s',(rid,)).fetchone()['mapped']
            assert mapped==(progress>=95)
            if progress==95:
                stream,=(tmp_path/'library').rglob('*.strm')
                assert str(rid) in stream.read_text(encoding='utf-8') and stream.with_suffix('.nfo').exists()
                assert workflow.emby_paths([stream])[0] in server['changes']
                pipeline=api.task_pipeline(c)
                assert (pipeline['resources'],pipeline['awaiting_codec'],pipeline['completed_today'])==(1,0,0)
        if mode!='idle':
            pace=60 if mode=='proxy' else 30
            assert pace-10<decision()['retry_seconds']<=pace
            assert not workflow.claim('second-worker')
    assert server['reads']==1+int(lookup and mode=='direct')
    with db.tx() as c:
        pipeline=api.task_pipeline(c)
        assert pipeline['resources']==1 and pipeline['completed_today']==int(tracks)
        assert pipeline['awaiting_codec']==int(not tracks)
        if origin in ('request','linked'):
            events_out=c.execute("SELECT payload FROM outbox WHERE job_id=%s ORDER BY sequence",(jid,)).fetchall()
            assert [r['payload']['progress'] for r in events_out]==expected
    if not tracks:
        # During playback no ffprobe. A native track becomes available later.
        assert current['state']=='importing'
        with db.tx() as c:
            play_capacity.event(c,'viewer','1',stop=True)
            c.execute('DELETE FROM proxy_transfers')
        server['tracks']=True
        advance(jid,real)
        assert workflow.work_once('resumed')
        with db.tx() as c:
            assert c.execute('SELECT state FROM jobs WHERE id=%s',(jid,)).fetchone()['state']=='completed'
            pipeline=api.task_pipeline(c)
            assert (pipeline['resources'],pipeline['awaiting_codec'],pipeline['completed_today'])==(1,0,1)
        events['after_stop_completed']=round(time.monotonic()-started,3)
    if real:
        print('existing episode',origin,mode,'stage seconds',events,flush=True)


def test_proxy_maps_before_idle_artwork_without_rewriting_files(drive,server,tmp_path,monkeypatch):
    from orchestrator import artwork
    db.save_setting('automation',{'auto_import':True,'media_artwork':True})
    jid,_=queue_episode(drive,'request',verified=True)
    start(drive,'proxy')
    calls=[]
    monkeypatch.setattr(media,'finish_proxy_artwork',lambda *a:calls.append('local'))
    monkeypatch.setattr(media,'sync_season_covers',lambda *a:calls.append('season'))
    monkeypatch.setattr(artwork,'tracking',lambda *a:calls.append('artwork'))
    assert workflow.work_once('notify')
    stream,=(tmp_path/'library').rglob('*.strm')
    assert workflow.emby_paths([stream])[0] in server['changes']
    advance(jid)
    assert workflow.work_once('map')
    with db.tx() as c:
        current=c.execute('SELECT * FROM jobs WHERE id=%s',(jid,)).fetchone()
        assert current['progress']==95 and current['context']['artwork_when_idle']
        assert current['context']['mapping_refreshed'] and not current['context'].get('artwork_synced')
    assert not calls and not server['reads']
    advance(jid)
    assert not workflow.claim('still-playing')
    next_episode=EPISODE|{'episode':7}
    next_id=resource('/drive/Fixture.S01E07.mkv',identity=next_episode,account=drive)
    with db.tx() as c:
        next_job=workflow.create_job('Fixture',next_episode,
            {'mode':'cloud_direct','organize_cloud':False,'_request_origin':True},conn=c)
        assert playback_intake.episode(c,'direct',[])['id']==next_job['id']
    leased=workflow.claim('next-episode')
    assert leased['id']==next_job['id'] and leased['indexed_id']==next_id
    assert not workflow.claim('same-second')
    with db.tx() as c:
        play_capacity.event(c,'viewer','1',stop=True)
        c.execute('DELETE FROM proxy_transfers')
    monkeypatch.setattr(media,'organize',lambda *a:pytest.fail('repeated STRM'))
    assert workflow.work_once('idle')
    assert calls==['local','season','artwork']
    with db.tx() as c:
        assert not c.execute('SELECT context FROM jobs WHERE id=%s',(jid,)).fetchone()['context'].get('artwork_when_idle')


def test_proxy_exact_path_miss_cannot_enumerate_or_assume_missing():
    from orchestrator import episode_lookup
    from test_episode_lookup import Native,episode
    emby=Native()
    token=playback_intake.proxy_episode.set(str(uuid.uuid4()))
    try:
        with pytest.raises(adapters.Deferred,match='未读全'):
            episode_lookup.lookup(emby,'show',1,native_paths={episode(1117)['Path']})
        assert len(emby.requests)==2 and emby.requests[-1][1]['StartIndex']==0
    finally:
        playback_intake.proxy_episode.reset(token)


@pytest.mark.parametrize('mode',['proxy','direct'])
@pytest.mark.parametrize('guard',['starting','seeking','backoff','reserve','api','starts'])
def test_no_foreground_stat_under_pressure(drive,server,guard,mode):
    queue_episode(drive,'follow')
    start(drive,mode,stable=guard!='starting')
    with db.tx() as c:
        if guard=='seeking':play_capacity.event(c,'viewer','1',seeking=True)
        if guard=='backoff':c.execute("UPDATE connectors SET circuit_until=now()+interval '5 minutes' WHERE id=%s",(drive,))
        if guard=='reserve':c.execute("""UPDATE connectors SET config=config||'{"play_max_concurrent":2}' WHERE id=%s""",(drive,))
        if guard=='api':c.execute("UPDATE connectors SET next_allowed=now()+interval '2 minutes' WHERE id=%s",(drive,))
        if guard=='starts':c.execute("""UPDATE connectors SET config=config||'{"play_max_starts":1}' WHERE id=%s""",(drive,))
    assert not queue_service.ready_lanes(False)['workflow_concurrency']
    assert not workflow.work_once('limited')
    assert not server['changes'] and not server['reads']


def test_proxy_only_uses_spare_capacity_on_the_episode_drive(drive,server):
    viewer=uuid.uuid4()
    with db.tx() as c:
        c.execute("""INSERT INTO connectors(id,kind,name,enabled,config) VALUES
            (%s,'openlist','watch',true,'{"play_max_concurrent":2,"relay_max_transfers":1}')""",(viewer,))
    start(viewer,'proxy')
    jid,_=queue_episode(drive,'follow')
    with db.tx() as c:
        assert str(viewer) in playback_intake.unavailable(c)
        assert playback_intake.episode(c,'proxy',[])['id']==jid
    assert workflow.work_once('other-drive')
    assert server['reads']==1
    with db.tx() as c:
        c.execute("UPDATE connectors SET config=config||'{\"play_max_concurrent\":2}' WHERE id=%s",(drive,))
        c.execute("UPDATE playback_leases SET connector_id=%s",(drive,))
        c.execute("UPDATE proxy_transfers SET connector_id=%s",(drive,))
    advance(jid)
    assert not workflow.work_once('same-drive')
    assert not server['changes']


def test_proxy_rechecks_slot_at_stat_and_drops_permission_after_deferral(drive,server,monkeypatch):
    queue_episode(drive,'follow')
    start(drive,'proxy')
    row=db.connectors('openlist')[0]
    original=workflow.OpenList.stat
    def interrupted(cloud,path):
        assert playback_intake.proxy_stat.get() and playback_intake.proxy_episode.get()==str(drive)
        with db.tx() as c:play_capacity.demand(c,drive,'next','2')
        return original(cloud,path)
    monkeypatch.setattr(workflow.OpenList,'stat',interrupted)
    assert workflow.work_once('yield')
    assert not playback_intake.proxy_episode.get() and not playback_intake.proxy_stat.get()
    assert not server['reads'] and not server['changes']
    with db.tx() as c:
        current=c.execute('SELECT state,attempt,lease_until FROM jobs').fetchone()
        assert current==dict(state='verifying',attempt=0,lease_until=None)
        assert c.execute('SELECT next_allowed FROM connectors WHERE id=%s',(drive,)).fetchone()['next_allowed']==row['next_allowed']
        assert not c.execute('SELECT 1 FROM account_leases').fetchone()


def test_proxy_never_searches_unlocks_or_admits_heavy_jobs(drive,server,monkeypatch):
    from orchestrator import sources
    monkeypatch.setattr(sources,'collect',lambda *a,**k:pytest.fail('external search'))
    jid,rid=queue_episode(drive,'request')
    start(drive,'proxy')
    with db.tx() as c:
        for patch in ({'organize_cloud':True},{'mode':'upload_then_delete'}):
            c.execute('UPDATE jobs SET policy=policy||%s WHERE id=%s',(Jsonb(patch),jid))
            assert not playback_intake.episode(c,'proxy',[])
            c.execute("""UPDATE jobs SET policy=policy||'{"organize_cloud":false,"mode":"cloud_direct"}'""")
        for stage in ('downloading','uploading'):
            c.execute('UPDATE jobs SET state=%s WHERE id=%s',(stage,jid))
            assert not playback_intake.episode(c,'proxy',[])
        c.execute("UPDATE jobs SET state='searching',progress=0,context='{}' WHERE id=%s",(jid,))
        assert playback_intake.episode(c,'proxy',[])['indexed_id']==rid
        for extra in ({'candidate':{'kind':'cloud_share'}},{'selected_candidate':{}},{'dian_feed_id':str(uuid.uuid4())}):
            c.execute('UPDATE jobs SET context=%s WHERE id=%s',(Jsonb(extra),jid))
            assert not playback_intake.episode(c,'proxy',[])
        c.execute("UPDATE jobs SET context='{}' WHERE id=%s",(jid,))
        for invalid in ({'episode':7},{'season':2},{'library_id':'private'},{'joined_through':7}):
            c.execute('UPDATE resources SET identity=%s WHERE id=%s',(Jsonb(EPISODE|invalid),rid))
            assert not playback_intake.episode(c,'proxy',[])
        c.execute('DELETE FROM resources WHERE id=%s',(rid,))
    assert not workflow.work_once('no-index')
    assert not server['reads'] and not server['changes']


def test_priority_requires_exact_single_episode(drive):
    jid,rid=queue_episode(drive,'follow')
    start(drive)
    assert not queue_service.ready_lanes(True)['workflow_concurrency']
    with db.tx() as c:
        assert playback_intake.episode(c,'direct',[])['id']==jid
        assert not playback_intake.episode(c,'direct',['verifying'])
        c.execute("UPDATE resources SET identity=identity||%s WHERE id=%s",(Jsonb({'episode':7}),rid))
        assert not playback_intake.episode(c,'direct',[])
        c.execute("UPDATE resources SET identity=%s WHERE id=%s",(Jsonb(EPISODE),rid))
        c.execute("UPDATE jobs SET policy=policy||%s WHERE id=%s",(Jsonb({'mode':'upload_then_delete'}),jid))
        assert not playback_intake.episode(c,'direct',[])
        c.execute("UPDATE jobs SET policy=policy||%s,identity=identity||%s WHERE id=%s",
                  (Jsonb({'mode':'cloud_direct'}),Jsonb({'episode_start':6,'episode_end':7}),jid))
        assert not playback_intake.episode(c,'direct',[])
        c.execute("UPDATE jobs SET identity=%s,context=jsonb_set(context,'{files,0,id}',%s) WHERE id=%s",
                  (Jsonb(EPISODE),Jsonb('invalid'),jid))
        assert not playback_intake.episode(c,'direct',[])


def test_due_episode_window_survives_playback(drive):
    start(drive)
    window=subscription_windows.normalize(dict(start_local=datetime.now(timezone.utc).replace(
        tzinfo=None).isoformat(timespec='minutes'),check_minutes=10,duration_hours=24,repeat_days=7),'UTC')
    sid=uuid.uuid4()
    with db.tx() as c:
        playback_intake.reserve(c,playback_intake.decision(c))
        c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled)
                     VALUES (%s,'Fixture',%s,%s,true)""",
                  (sid,Jsonb(SERIES),Jsonb({'start_episode':6,'window':window,'execution_mode':'auto'})))
    assert indexer.subscriptions()
    assert not indexer.subscriptions()
    assert not workflow.claim('cooling-down')
    with db.tx() as c:
        row,=c.execute('SELECT * FROM jobs').fetchall()
        assert row['identity']['episode']==6 and row['policy']['_subscription_id']==str(sid)
        assert row['state']=='searching'
        assert not c.execute('SELECT * FROM account_leases').fetchall()
