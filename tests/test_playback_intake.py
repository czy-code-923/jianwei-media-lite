"""Paced work must leave playback, cloud and CPU admission intact."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import uuid
import pytest
from psycopg.types.json import Jsonb
from orchestrator import (adapters, automation, background_budget, db, gateway, lite_emby, media,
                          play_capacity, playback_intake, queue_capacity, queue_service, recognition,
                          resource_budget, workflow)
from test_workflow import isolated, IDENT


@pytest.fixture
def drive(monkeypatch):
    mib=1024**2
    monkeypatch.setattr(resource_budget,'snapshot',lambda **kw:
        dict(shared_ready=True,available_bytes=300*mib,shared_available_bytes=300*mib,emby_available_bytes=200*mib))
    monkeypatch.setattr(queue_capacity,'host',lambda:dict(memory_available_mib=512,memory_total_mib=2048))
    monkeypatch.setattr(queue_capacity,'worker_memory',lambda:{})
    monkeypatch.setattr(background_budget,'io_pressure',lambda:False)
    db.save_setting('system',{'paused':False})
    db.save_setting('automation',{'auto_import':True,'recognition_concurrency':4,'media_artwork':False})
    db.save_setting('stream_proxy',{'max_transfers':3})
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("""INSERT INTO connectors(id,kind,name,enabled,config) VALUES
            (%s,'openlist','cloud',true,'{"play_max_concurrent":3}'),(%s,'emby','emby',true,'{}')""",
            (cid,uuid.uuid4()))
    return cid


def decision():
    with db.tx() as c:return playback_intake.decision(c)


def start(cid,mode='direct',stable=True):
    assert gateway.reserve(cid,'1','viewer','source')
    with db.tx() as c:
        play_capacity.delivered(c,'viewer','1',cid,'source',mode)
        play_capacity.event(c,'viewer','1',position=0)
        if stable:
            c.execute("""UPDATE playback_leases SET created_at=now()-interval '2 minutes',
                last_position_at=now()-interval '1 minute',intake_hold_until=now()-interval '1 second'""")
        if mode=='proxy':
            c.execute("""INSERT INTO proxy_transfers(id,connector_id,viewer,bytes,expires_at)
                VALUES(%s,%s,'viewer',20000000,now()+interval '60 seconds')""",(uuid.uuid4(),cid))


def file(cid,number=123):
    rid=uuid.uuid4()
    with db.tx() as c:
        c.execute("""INSERT INTO resources(id,asset_key,connector_id,path,size,identity)
            VALUES(%s,'fixture',%s,%s,100,%s)""",
            (rid,cid,f'/Movie {number}.mkv',Jsonb(IDENT|{'media_id':number})))
    return rid


def job(cid,number=123,state='verifying'):
    rid=file(cid,number)
    with db.tx() as c:
        resource=c.execute("UPDATE resources SET verified_at=now() WHERE id=%s RETURNING *",(rid,)).fetchone()
        context={'automatic_origin':True,'files':[workflow.resource_entry(resource)]}
        saved=workflow.create_job('fixture',resource['identity'],{'mode':'cloud_direct','organize_cloud':False},
                                  resource_id=rid,conn=c,context=context)
        c.execute('UPDATE jobs SET state=%s,progress=80 WHERE id=%s',(state,saved['id']))
    return saved['id']


def test_renewal_and_normal_progress_dont_hide_a_seek(drive):
    assert decision()['mode']=='idle'
    start(drive,stable=False)
    assert decision()['mode']=='hold'
    with db.tx() as c:
        c.execute("""UPDATE playback_leases SET created_at=now()-interval '2 minutes',
            last_position_at=now()-interval '1 minute',intake_hold_until=now()-interval '1 second'""")
    assert gateway.reserve(drive,'1','viewer','source')
    with db.tx() as c:
        play_capacity.delivered(c,'viewer','1',drive,'source','direct')
        play_capacity.event(c,'viewer','1',position=60*10**7)
    assert decision()['mode']=='direct'
    assert lite_emby.playback_motion([('PositionTicks','500000000')],b'{"EventName":"seek"}')==(True,500000000)
    assert lite_emby.playback_motion([],b'{"PositionTicks":"-1"}')==(False,None)
    with db.tx() as c:play_capacity.event(c,'viewer','1',position=20*10**7)
    assert decision()['mode']=='hold'
    with db.tx() as c:
        c.execute("UPDATE playback_leases SET intake_hold_until=now()")
        play_capacity.event(c,'viewer','1',position=200*10**7)
    assert decision()['mode']=='hold'
    with db.tx() as c:
        c.execute("UPDATE playback_leases SET intake_hold_until=now()")
        play_capacity.event(c,'viewer','1',seeking=True)
    assert decision()['mode']=='hold'
    with db.tx() as c:play_capacity.event(c,'viewer','1',stop=True)
    assert decision()['mode']=='idle'


def test_direct_one_step_and_automatic_resume(drive,monkeypatch):
    start(drive)
    file(drive)
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'Fixture'})
    monkeypatch.setattr(workflow,'adapter',lambda _:None)
    calls=[]
    def stat(path):
        assert playback_intake.active.get()=='direct'
        calls.append(path)
        return {'size':100}
    monkeypatch.setattr(workflow,'OpenList',lambda row:SimpleNamespace(stat=stat))
    assert automation.one()
    assert queue_service.ready_lanes(False)==dict(workflow_concurrency=0,recognition_concurrency=1,transfer_concurrency=0)
    assert not recognition.one(manual_only=True)
    assert recognition.one()
    assert playback_intake.active.get()==''
    status=automation.intake_status(automation.settings(),{'stale':False})
    assert status['state']=='playback_paced'
    assert status['playback']['interval_seconds']==30 and 0<status['playback']['retry_seconds']<=30
    assert not workflow.claim('too-early')
    with db.tx() as c:
        assert c.execute('SELECT state FROM jobs').fetchone()['state']=='verifying'
        c.execute("UPDATE operation_leases SET expires_at=now() WHERE key=%s",(playback_intake.PACE_KEY,))
    assert queue_service.ready_lanes(False)['workflow_concurrency']==1
    assert workflow.work_once('verify')
    assert calls==['/Movie 123.mkv']
    assert not workflow.claim('too-early')
    with db.tx() as c:
        assert c.execute('SELECT state FROM jobs').fetchone()['state']=='importing'
        c.execute("UPDATE jobs SET next_run=now()")
        play_capacity.event(c,'viewer','1',stop=True)
    assert workflow.claim('idle')['state']=='importing'


def test_proxy_organizes_verified_single_file_then_waits_to_notify(drive,monkeypatch,tmp_path):
    from orchestrator.security import seal
    import os
    start(drive,'proxy')
    job(drive,111)
    eligible=job(drive,222,'importing')
    notices=[]
    monkeypatch.setattr(workflow,'adapter',lambda _:SimpleNamespace(changed=notices.extend))
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'Fixture'})
    # The Linux wrapper only serializes access via flock. Exercise actual
    # STRM and NFO writes on Windows too, with a disposable test key.
    db.save_setting('gateway_secret',seal({'token':uuid.uuid4().hex}))
    if os.name=='nt':monkeypatch.setattr(media,'organize',media._organize)
    monkeypatch.setattr(workflow,'OpenList',lambda _:pytest.fail('proxy must not contact cloud'))
    assert decision()['interval_seconds']==60
    assert workflow.work_once('proxy')
    with db.tx() as c:
        result=c.execute("SELECT * FROM jobs WHERE id=%s",(eligible,)).fetchone()
        assert result['progress']==90 and result['context']['notify_when_idle'] and not notices
        streams=list((tmp_path/'library').rglob('*.strm'))
        assert len(streams)==1 and streams[0].with_suffix('.nfo').is_file()
        assert result['context']['files'][0]['id'] in streams[0].read_text(encoding='utf-8')
        c.execute('UPDATE operation_leases SET expires_at=now()')
        c.execute('UPDATE jobs SET next_run=now()')
    assert not workflow.claim('no-more')
    with db.tx() as c:
        c.execute('DELETE FROM playback_leases')
        c.execute('DELETE FROM proxy_transfers')
        c.execute("UPDATE jobs SET next_run=now()+interval '10 minutes' WHERE state='verifying'")
    assert workflow.work_once('idle')
    assert workflow.emby_paths(streams)[0] in notices
    assert list((tmp_path/'library').rglob('*.strm'))==streams


def test_atomic_pacing_across_workflow_and_recognition(drive,monkeypatch):
    start(drive)
    for n in range(3):job(drive,n+1000)
    recognition.submit(recognition.AutoOrganize(ids=[file(drive)],organize=False),automatic=True)
    monkeypatch.setattr(recognition,'identify',lambda *_:dict(state='skipped'))
    with ThreadPoolExecutor(max_workers=5) as pool:
        claims=list(pool.map(lambda i:bool(workflow.claim(f'w{i}') if i%2 else recognition.one()),range(5)))
    assert sum(claims)==1
    assert decision()['retry_seconds']>0
    assert not any(queue_service.ready_lanes(False).values())


def test_no_heavy_or_manual_work_and_cancellation_still_wins(drive):
    start(drive)
    for n,state in enumerate(('importing','importing','importing','downloading','searching','uploading')):
        key=job(drive,n+400,state)
        with db.tx() as c:
            if n==0:c.execute('UPDATE jobs SET progress=96 WHERE id=%s',(key,))
            if n==1:c.execute("UPDATE jobs SET context=context||'{\"manual_run\":true}' WHERE id=%s",(key,))
            if n==2:c.execute("UPDATE jobs SET policy=policy||'{\"organize_cloud\":true}' WHERE id=%s",(key,))
    assert not any(queue_service.ready_lanes(False).values()) and not workflow.claim('none')
    with db.tx() as c:
        c.execute("UPDATE jobs SET cancel_requested=true WHERE id=%s",(key,))
        play_capacity.demand(c,drive,'next','2')
    assert decision()['mode']=='hold'
    assert workflow.claim('cancel',manual_only=True)['cancel_requested']


def test_proxy_yields_at_capacity_and_on_memory_but_local_work_is_drive_independent(drive,monkeypatch):
    start(drive,'proxy')
    assert decision()['mode']=='proxy'
    db.save_setting('stream_proxy',{'max_transfers':1})
    assert decision()['mode']=='hold'
    db.save_setting('stream_proxy',{'max_transfers':3})
    with db.tx() as c:c.execute('UPDATE proxy_transfers SET bytes=0')
    assert decision()['mode']=='hold'
    with db.tx() as c:
        c.execute('UPDATE proxy_transfers SET bytes=100')
        c.execute("UPDATE connectors SET config='{\"play_max_concurrent\":2}' WHERE kind='openlist'")
    assert decision()['mode']=='proxy'
    with db.tx() as c:
        assert str(drive) in playback_intake.unavailable(c)
        c.execute("""UPDATE connectors SET config='{"play_max_concurrent":3}',
              circuit_until=now()+interval '1 minute' WHERE kind='openlist'""")
    assert decision()['mode']=='proxy'
    with db.tx() as c:
        assert str(drive) in playback_intake.unavailable(c)
        c.execute('UPDATE connectors SET circuit_until=NULL')
    monkeypatch.setattr(queue_capacity,'worker_memory',lambda:dict(stall_avg10=3))
    assert decision()['mode']=='hold'
    monkeypatch.setattr(queue_capacity,'worker_memory',lambda:{})
    monkeypatch.setattr(resource_budget,'snapshot',lambda:dict(shared_ready=True,emby_available_bytes=1024))
    assert decision()['mode']=='hold'


def test_relay_requires_one_live_player_with_one_recent_real_transfer(drive):
    start(drive,'proxy')
    assert decision()['mode']=='proxy'
    with db.tx() as c:
        c.execute("""INSERT INTO playback_leases(viewer,item_id,connector_id,state,created_at,expires_at,delivery)
            VALUES('second','2',%s,'playing',now()-interval '2 minutes',now()+interval '60 seconds','direct')""",(drive,))
        assert playback_intake.decision(c)['mode']=='hold'
        c.execute("DELETE FROM playback_leases WHERE viewer='second'")
        c.execute("""INSERT INTO proxy_transfers(id,connector_id,viewer,bytes,expires_at)
                     VALUES(%s,%s,'viewer',30000,now()+interval '60 seconds')""",(uuid.uuid4(),drive))
        assert playback_intake.decision(c)['mode']=='hold'
        c.execute('DELETE FROM proxy_transfers WHERE bytes=30000')
        assert playback_intake.decision(c)['mode']=='proxy'
        c.execute("UPDATE proxy_transfers SET expires_at=now()+interval '30 seconds'")
        assert playback_intake.decision(c)['mode']=='hold'
        c.execute("UPDATE proxy_transfers SET system_probe=true,expires_at=now()+interval '60 seconds'")
        assert playback_intake.decision(c)['mode']=='hold'
        c.execute('DELETE FROM proxy_transfers')
        assert playback_intake.decision(c)['mode']=='hold'


def test_mid_step_demand_releases_without_consuming_api_budget(drive,monkeypatch):
    start(drive)
    recognition.submit(recognition.AutoOrganize(ids=[file(drive)]),automatic=True)
    row=db.connectors('openlist')[0]
    def interrupted(*args):
        with db.tx() as c:play_capacity.demand(c,drive,'next','2')
        with adapters.account_slot(row):pytest.fail('must yield to a new start')
    monkeypatch.setattr(recognition,'identify',interrupted)
    assert recognition.one()
    assert playback_intake.active.get()==''
    with db.tx() as c:
        batch=c.execute('SELECT * FROM resource_automation').fetchone()
        assert not batch['lease_until'] and not batch['cursor'] and not batch['attempts']
        assert c.execute('SELECT next_allowed FROM connectors WHERE id=%s',(drive,)).fetchone()['next_allowed']==row['next_allowed']
        assert not c.execute('SELECT * FROM account_leases').fetchone()


def test_proxy_never_reserves_cloud_slots_and_deferred_probes_stay_pending(drive):
    from orchestrator import probe_guard
    start(drive,'proxy')
    token=playback_intake.active.set('proxy')
    try:
        with pytest.raises(adapters.Deferred,match='网盘校验'):
            with adapters.account_slot(db.connectors('openlist')[0]):pytest.fail('unexpected cloud request')
        with pytest.raises(adapters.Deferred,match='播放优先'):
            with probe_guard.target(dict(emby_item_id='1',connector_id=drive)),probe_guard.permission('1'):
                pytest.fail('unexpected ffprobe')
        with db.tx() as c:
            assert not c.execute('SELECT 1 FROM operation_leases').fetchone()
            assert not c.execute('SELECT 1 FROM account_leases').fetchone()
    finally:playback_intake.active.reset(token)


def test_paced_rotation_allows_mapping_and_artwork_not_probes(drive):
    start(drive)
    verify=job(drive,500)
    organize=job(drive,501,'importing')
    mapped=job(drive,502,'importing')
    cover=job(drive,503,'importing')
    waiting=job(drive,504,'importing')
    with db.tx() as c:
        for key,progress in [(mapped,90),(cover,95),(waiting,96)]:
            extra={'organized':['/stream.strm'],'paths_notified':True}
            if progress>=95:extra['mapping_refreshed']=True
            c.execute('UPDATE jobs SET progress=%s,context=context||%s WHERE id=%s',(progress,Jsonb(extra),key))
        for wanted in (verify,organize,mapped,cover):
            row=playback_intake.candidate(c,'direct',[],lock=True)
            assert row['id']==wanted
            playback_intake.reserve(c,{'interval_seconds':30})
        assert playback_intake.candidate(c,'proxy',[])['id']==organize
        c.execute("UPDATE connectors SET next_allowed=now()+interval '5 minutes' WHERE id=%s",(drive,))
        assert playback_intake.candidate(c,'direct',['importing']) is None
        assert playback_intake.candidate(c,'direct',[])['id'] in (organize,mapped,cover)
        c.execute("UPDATE jobs SET progress=96 WHERE state='importing'")
        assert not playback_intake.candidate(c,'direct',[])


@pytest.mark.parametrize('valid',[True,False])
def test_paced_finish_reuses_only_proven_tracks_without_new_probe(drive,monkeypatch,valid):
    from orchestrator import artwork,replicas
    start(drive)
    job(drive,510,'importing')
    leased=workflow.claim('closing')
    rid=leased['context']['files'][0]['id']
    leased['context']['emby_id']='42'
    with db.tx() as c:
        c.execute("UPDATE resources SET emby_item_id='42',emby_source_id='77' WHERE id=%s",(rid,))
    monkeypatch.setattr(artwork,'tracking',lambda *a:None)
    monkeypatch.setattr(replicas,'plan_job',lambda *a:None)
    known={rid:{'Id':'77','Size':100 if valid else 110,
        'MediaStreams':[{'Type':'Video','Index':0,'Codec':'hevc'}]}}
    workflow.finish_import(leased,object(),{},known)
    with db.tx() as c:
        row=c.execute('SELECT state,progress FROM jobs').fetchone()
        assert (row['state'],row['progress']) == (('completed',100) if valid else ('importing',96))
        assert bool(c.execute('SELECT labels FROM resources').fetchone()['labels'].get('playback_tracks'))==valid
        status=playback_intake.status(c,queue={'stale':False},cfg={'auto_import':True},paused=False)
        assert status['steps_10m']==1 and status['last_step_at'] and status['retry_seconds']>0
        assert status['completed_10m']==int(valid) and status['mapping_checks_10m']==0
        assert not c.execute('SELECT * FROM account_leases').fetchone()
        assert playback_intake.status(c,queue={'stale':True})['mode']=='stale'


def test_progress_summary_counts_mapping_separately(drive):
    ids=[str(uuid.uuid4()) for _ in range(7)]
    with db.tx() as c:
        for entity,progress in zip(ids,[80,90,95,96,None,80,90]):
            db.audit('task' if progress else 'paced_recognition','step',entity,
                     {'paced_intake':'direct','state':'importing','progress':progress},conn=c)
        db.audit('task','normal',ids[0],{'state':'completed','progress':100},conn=c)
        status=playback_intake.status(c,queue={'stale':False},cfg={'auto_import':True},paused=False)
        assert (status['steps_10m'],status['mapping_checks_10m'],status['completed_10m'])==(7,1,0)


def test_dashboard_time_window_never_takes_second_connection(drive,monkeypatch):
    db.save_setting('system', {'timezone':'Asia/Shanghai','paused':False})
    db.save_setting('automation', {'auto_import':True,'window_enabled':True})
    db.save_setting('queue_activity', {'at':int(__import__('time').time())})
    with db.tx() as c:
        def nested():
            pytest.fail('second connection acquired during pipeline read')
        monkeypatch.setattr(db,'tx',nested)
        assert playback_intake.status(c)['mode']=='idle'


def test_location_index_keeps_same_path_on_separate_drives(drive):
    owner={'identity':IDENT}
    path='/video/同名.mkv'
    local=workflow.save_resource(owner,None,path,45)
    remote=workflow.save_resource(owner,drive,path,60)
    assert remote!=local
    assert workflow.save_resource(owner,None,path,45)==local
    assert workflow.save_resource(owner,drive,path,60)==remote
