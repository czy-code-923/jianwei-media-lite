"""Foreground follow work yields only while it is actually runnable."""
import uuid
from psycopg.types.json import Jsonb
from orchestrator import db, workflow, task_priority, queue_service, background_budget
from test_workflow import isolated


def test_auto_yields_then_resumes_and_manual_work_is_preserved():
    series={'source':'tmdb','media_type':'tv','media_id':223911,'season':1}
    auto=workflow.create_job('background',series|{'episode':171},context={'automatic_origin':True})
    follow=workflow.create_job('follow',series|{'episode':173},{'_subscription_id':str(uuid.uuid4())})
    with db.tx() as c:
        c.execute("INSERT INTO resource_automation(id,fingerprint,ids,options) VALUES(%s,'auto','[]',%s)",
                  (uuid.uuid4(),Jsonb({'automatic':True})))
        assert task_priority.follow_active(c)
    assert queue_service.ready_lanes(False)==dict(workflow_concurrency=1,recognition_concurrency=0,transfer_concurrency=0)
    job=workflow.claim('follow')
    assert job['id']==follow['id']
    assert workflow.claim('background') is None
    request=workflow.create_job('request',series|{'episode':172},{'_request_origin':True})
    assert workflow.claim('request')['id']==request['id']
    workflow.transition(job,'searching',0,job['context'],300)
    with db.tx() as c: # work_once releases this lease in its finally block
        c.execute("UPDATE jobs SET lease_owner=NULL,lease_until=NULL WHERE id=%s",(job['id'],))
    assert queue_service.ready_lanes(False)['recognition_concurrency']==1
    assert workflow.claim('background')['id']==auto['id']


def test_closed_follow_or_manual_hold_does_not_block_background_but_due_share_can_run():
    tv={'source':'tmdb','media_type':'tv','media_id':223911,'season':1,'episode':173}
    sub=str(uuid.uuid4())
    job=workflow.create_job('follow',tv,{'_subscription_id':sub,'_follow_window_until':1})
    fid=uuid.uuid4()
    with db.tx() as c:
        assert not task_priority.follow_active(c)
        c.execute("INSERT INTO feeds(id,name,kind,secret,config) VALUES(%s,'test','share','',%s)",
                  (fid,Jsonb({'intake_job_id':str(job['id']),'automatic_intake':True,'auto_transfer':True})))
        c.execute("UPDATE jobs SET next_run=now()+interval '1 hour',context=context||%s WHERE id=%s",
                  (Jsonb({'dian_feed_id':str(fid)}),job['id']))
        assert task_priority.follow_active(c)
        c.execute("UPDATE feeds SET config=config||%s WHERE id=%s",(Jsonb({'intake_scan_complete':True}),fid))
        assert not task_priority.follow_active(c)
        c.execute("INSERT INTO feed_entries(id,feed_id,fingerprint,title) VALUES(%s,%s,'fixture','episode')",(uuid.uuid4(),fid))
        assert task_priority.follow_active(c)
        c.execute("UPDATE jobs SET state='blocked' WHERE id=%s",(job['id'],))
        assert not task_priority.follow_active(c)
    assert not background_budget.playback_active()


def test_expired_lease_and_distant_next_check_do_not_reserve_workers():
    series={'source':'tmdb','media_type':'tv','media_id':223911,'season':1}
    sub=uuid.uuid4()
    with db.tx() as c:
        c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled,lease_until)
                   VALUES(%s,'follow',%s,'{}',true,now()+interval '30 seconds')""",(sub,Jsonb(series)))
        assert task_priority.follow_active(c)
        c.execute("UPDATE subscriptions SET lease_until=now()-interval '1 minute' WHERE id=%s",(sub,))
        assert not task_priority.follow_active(c)


def test_browser_lease_rechecks_budget_age(tmp_path,monkeypatch):
    import pytest
    pytest.importorskip('fcntl')
    from orchestrator import resource_budget as rb
    monkeypatch.delenv('JW_TEST_MODE')
    monkeypatch.setenv('JW_RESOURCE_SHARED','1')
    monkeypatch.setattr(rb,'LANE',tmp_path/'lane')
    states=iter([{'shared_ready':ok,'available_bytes':1024**3} for ok in (True,False)])
    monkeypatch.setattr(rb,'snapshot',lambda *args,**kwargs:next(states))
    with pytest.raises(rb.ResourceBusy,match='监测'):
        with rb.heavy_lane(416,browser=True):
            pytest.fail('stale samples cannot admit the collector')


def test_due_follow_keeps_place_until_global_probe_frees():
    from orchestrator import probe_guard
    tv={'source':'tmdb','media_type':'tv','media_id':223911,'season':1}
    auto=workflow.create_job('background',tv|{'episode':171},context={'automatic_origin':True})
    follow=workflow.create_job('follow',tv|{'episode':173},{'_subscription_id':str(uuid.uuid4())})
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing',progress=96,next_run=now()-interval '4 minutes'")
        c.execute("UPDATE jobs SET next_run=now()+interval '1 second' WHERE id=%s",(follow['id'],))
        assert task_priority.follow_active(c)
        c.execute("UPDATE jobs SET next_run=now() WHERE id=%s",(follow['id'],))
    with probe_guard.permission('already-running'):
        for caps in (None,{'import_concurrency':3}):
            assert workflow.claim('slot-taken',stage_limits=caps) is None
        with db.tx() as c:
            assert c.execute("SELECT next_run<=now() AND lease_until IS NULL AND attempt=0 AS ready FROM jobs WHERE id=%s",
                             (follow['id'],)).fetchone()['ready']
    assert workflow.claim('next')['id']==follow['id']
    assert workflow.claim('still-running') is None
    with db.tx() as c:c.execute("UPDATE jobs SET state='completed',lease_until=NULL WHERE id=%s",(follow['id'],))
    assert workflow.claim('resume')['id']==auto['id']


def test_real_backoff_is_not_a_probe_reservation():
    tv={'source':'tmdb','media_type':'tv','media_id':223911,'season':1}
    auto=workflow.create_job('auto',tv|{'episode':170},context={'automatic_origin':True})
    follow=workflow.create_job('follow',tv|{'episode':173},{'_subscription_id':str(uuid.uuid4())})
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing',progress=96,next_run=now()+interval '1 minute' WHERE id=%s",
                  (follow['id'],))
        assert not task_priority.follow_active(c)
        c.execute("UPDATE jobs SET last_error='waiting',next_run=now()+interval '1 second' WHERE id=%s",
                  (follow['id'],))
        assert not task_priority.follow_active(c)
    assert workflow.claim('resume')['id']==auto['id']
