"""No paid calls, network, PT activity or user files in these scenarios."""
import uuid
import pytest
from psycopg.types.json import Jsonb
from orchestrator import (background_budget, db, dianying, feeds, playback_intake,
                          queue_capacity, queue_service, resource_budget, task_priority, workflow)
from orchestrator.security import seal
from orchestrator.adapters import UpstreamError
from test_playback_intake import drive, start, job
from test_workflow import isolated


SERIES=dict(source='tmdb',media_type='tv',media_id=333,season=1)


def enqueue(drive):
    fid=uuid.uuid4()
    owner=workflow.create_job('Fixture',SERIES | {'episode':6},dict(mode='cloud_direct',_request_origin=True),
                              context=dict(dian_feed_id=str(fid),expected=[6]))
    cfg=dict(automatic_intake=True,share_intake=True,intake_job_id=str(owner['id']),auto_transfer=True,
             target_account=str(drive),identity=SERIES | dict(episode_start=6,episode_end=6),collection_only=True)
    with db.tx() as c:
        c.execute("""INSERT INTO feeds(id,name,kind,provider,secret,config)
            VALUES (%s,'Fixture','share','115',%s,%s)""",(fid,seal({'url':'fixture'}),Jsonb(cfg)))
    return fid


def test_one_paced_native_page_then_exact_entry_only(drive,monkeypatch):
    fid=enqueue(drive)
    job(drive,999)
    start(drive)
    visits=[]
    def page(self,url,cid,offset):
        visits.append(('page',playback_intake.active.get(),task_priority.manual.get()))
        return {'list':[dict(n=f'Fixture.S01E0{i}.mkv',fid=str(i),s=123) for i in (5,6,7)]},dict(share_code='x',receive_code='y')
    def receive(self,link,fid,cid,before_send):
        before_send()
        visits.append((fid,playback_intake.active.get(),task_priority.manual.get()))
    def stat(self,path):
        assert path=='/cloud/Fixture.S01E06.mkv'
        if len(visits)<2:raise UpstreamError('missing',status=404)
        return dict(size=123,id='received')
    monkeypatch.setattr(feeds.Share115,'__init__',lambda self,row:None)
    monkeypatch.setattr(feeds.Share115,'scan',page)
    monkeypatch.setattr(feeds.Share115,'destination',lambda *a:('0','/cloud'))
    monkeypatch.setattr(feeds.Share115,'receive',receive)
    monkeypatch.setattr(feeds.OpenList,'__init__',lambda self,row:None)
    monkeypatch.setattr(feeds.OpenList,'stat',stat)
    assert not any(queue_service.ready_lanes(False).values())
    assert not feeds.one(manual_only=True)
    assert feeds.one(foreground_only=True)
    assert visits==[('page','direct',False)]
    assert not feeds.transfer_one()
    assert not playback_intake.active.get()
    with db.tx() as c:
        assert c.execute('SELECT count(*) n FROM feed_entries WHERE feed_id=%s',(fid,)).fetchone()['n']==1
        c.execute("UPDATE operation_leases SET expires_at=now() WHERE key=%s",(playback_intake.PACE_KEY,))
    assert queue_service.ready_lanes(False)==dict(transfer_concurrency=1,workflow_concurrency=0,recognition_concurrency=0)
    assert not feeds.one()
    assert feeds.transfer_one(foreground_only=True)
    assert visits[-1]==('6','direct',False)
    assert not playback_intake.active.get()
    assert not feeds.transfer_one()
    with db.tx() as c:
        c.execute("UPDATE operation_leases SET expires_at=now() WHERE key=%s",(playback_intake.PACE_KEY,))
        c.execute("UPDATE feed_entries SET next_run=now()")
    assert feeds.transfer_one()
    assert len(visits)==2
    with db.tx() as c:
        assert c.execute("SELECT state FROM feed_entries WHERE feed_id=%s",(fid,)).fetchone()['state']=='transferred'
        c.execute("UPDATE operation_leases SET expires_at=now() WHERE key=%s",(playback_intake.PACE_KEY,))
    monkeypatch.setattr(workflow,'adapter',lambda row:object())
    assert workflow.work_once('resume-share')
    with db.tx() as c:
        record=c.execute("SELECT * FROM jobs WHERE context->>'dian_feed_id'=%s",(str(fid),)).fetchone()
        assert record['state']=='verifying' and record['policy']['organize_cloud']
        c.execute("UPDATE jobs SET next_run=now() WHERE id=%s",(record['id'],))
        c.execute("UPDATE operation_leases SET expires_at=now() WHERE key=%s",(playback_intake.PACE_KEY,))
        assert playback_intake.episode(c,'direct',[])['id']==record['id']


@pytest.mark.parametrize('guard',['proxy','seeking','account','paused','range','owner','copy'])
def test_share_must_match_owner_and_drive_capacity(drive,guard):
    fid=enqueue(drive)
    start(drive,mode='proxy' if guard=='proxy' else 'direct',stable=guard!='seeking')
    with db.tx() as c:
        if guard=='owner':c.execute('UPDATE jobs SET cancel_requested=true')
        if guard=='range':c.execute("UPDATE feeds SET config=jsonb_set(config,'{identity,episode_end}','7')")
        if guard=='copy':c.execute("UPDATE feeds SET config=config||%s",(Jsonb({'source_path':'/other'}),))
        if guard=='account':c.execute("UPDATE connectors SET next_allowed=now()+interval '5 minutes' WHERE id=%s",(drive,))
        assert not playback_intake.share_step(c,playback_intake.decision(c),guard=='paused')
    assert not feeds.one(manual_only=guard=='paused')
    assert not feeds.transfer_one(manual_only=guard=='paused')


def test_subscription_timer_gets_slot_before_background(drive):
    job(drive,999)
    start(drive)
    with db.tx() as c:
        c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled)
            VALUES (%s,'Fixture',%s,'{}',true)""",(uuid.uuid4(),Jsonb(SERIES)))
    assert not any(queue_service.ready_lanes(False).values())
    with db.tx() as c:c.execute("UPDATE subscriptions SET next_run=now()+interval '1 hour'")
    assert queue_service.ready_lanes(False)['workflow_concurrency']==1


def test_collector_during_playback_requires_extra_headroom(monkeypatch):
    monkeypatch.delenv('JW_TEST_MODE',raising=False)
    monkeypatch.setenv('JW_RESOURCE_SHARED','1')
    monkeypatch.setattr(background_budget,'playback_active',lambda:True)
    monkeypatch.setattr(playback_intake,'checkpoint',lambda:None)
    budget={'shared_ready':True,'shared_available_bytes':544*1024**2}
    host={'memory_available_mib':672}
    monkeypatch.setattr(resource_budget,'snapshot',lambda *a,**kw:budget)
    monkeypatch.setattr(queue_capacity,'host',lambda:host)
    with pytest.raises(dianying.BrowserWaiting):dianying.prepare_browser()
    token=playback_intake.active.set('direct')
    try:
        dianying.prepare_browser()
        host['memory_available_mib']=671
        with pytest.raises(dianying.BrowserWaiting):dianying.prepare_browser()
        host['memory_available_mib']=672
        budget['shared_available_bytes']-=1
        with pytest.raises(dianying.BrowserWaiting):dianying.prepare_browser()
        budget['shared_available_bytes']+=1
        def seek():raise dianying.Deferred('seek',retry_after=45)
        monkeypatch.setattr(playback_intake,'checkpoint',seek)
        with pytest.raises(dianying.BrowserWaiting,match='seek'):dianying.prepare_browser()
    finally:playback_intake.active.reset(token)
