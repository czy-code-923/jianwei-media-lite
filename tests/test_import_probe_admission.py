from orchestrator import db,workflow
from test_workflow import isolated,IDENT


def test_running_search_is_not_also_waiting_for_admission():
    from orchestrator import queue_capacity
    running,ready,verify,codec=[workflow.create_job(str(i),IDENT|{'media_id':740+i}) for i in range(4)]
    with db.tx() as c:
        c.execute("UPDATE jobs SET next_run=now()-interval '1 minute'")
        c.execute("UPDATE jobs SET lease_until=now()+interval '1 minute' WHERE id=%s",(running['id'],))
        c.execute("UPDATE jobs SET state='verifying' WHERE id=%s",(verify['id'],))
        c.execute("UPDATE jobs SET state='importing', progress=96 WHERE id=%s",(codec['id'],))
    data=queue_capacity.snapshot({})
    assert data['stages']['searching']==1 and data['waiting']['ready']==1
    assert data['waiting']['verify_ready']==1 and data['waiting']['codec_pending']==1
    with db.tx() as c:
        c.execute("UPDATE jobs SET lease_until=now()-interval '1 second' WHERE id=%s",(running['id'],))
    data=queue_capacity.snapshot({})
    assert data['stages']['searching']==0 and data['waiting']['ready']==2


def test_probe_waiters_leave_slots_for_verification_and_preserve_cancellation():
    jobs=[workflow.create_job(str(n),IDENT|{'media_id':500+n}) for n in range(4)]
    caps={'import_concurrency':3,'verify_concurrency':2}
    with db.tx() as c:
        for job in jobs[:3]:
            c.execute("""UPDATE jobs SET state='importing', progress=96,
                       context='{"automatic_origin":true}',next_run=now()-interval '1 second'
                       WHERE id=%s""",(job['id'],))
        c.execute("UPDATE jobs SET state='verifying',next_run=now()-interval '1 minute' WHERE id=%s",(jobs[3]['id'],))
    first=workflow.claim('probe-a',stage_limits=caps)
    assert first['progress']==96
    second=workflow.claim('verify-b',stage_limits=caps)
    assert second['id']==jobs[3]['id']
    assert not workflow.claim('third',stage_limits=caps)
    with db.tx() as c:
        c.execute("UPDATE jobs SET cancel_requested=true WHERE state='importing' AND id<>%s",(first['id'],))
    assert workflow.claim('cancel',stage_limits=caps)['cancel_requested']


def test_outside_probe_slot_honors_expiry():
    job=workflow.create_job('auto',IDENT)
    caps={'import_concurrency':2}
    with db.tx() as c:
        c.execute("""UPDATE jobs SET state='importing',progress=96,
                  context='{"automatic_origin":true}',next_run=now() WHERE id=%s""",(job['id'],))
        c.execute("INSERT INTO operation_leases(key,owner,expires_at) VALUES('probe:global','other',now()+interval '1 minute')")
    assert not workflow.claim('auto',stage_limits=caps)
    with db.tx() as c:c.execute("UPDATE operation_leases SET expires_at=now()-interval '1 minute' WHERE key='probe:global'")
    assert workflow.claim('free',stage_limits=caps)['id']==job['id']


def test_projection_prioritizes_open_probe_but_never_over_playback_or_manual(monkeypatch):
    from orchestrator import background_budget,queue_capacity
    early,probe,manual=[workflow.create_job(str(n),IDENT|{'media_id':701+n}) for n in range(3)]
    caps={'import_concurrency':2}
    with db.tx() as c:
        c.execute("""UPDATE jobs SET state='importing',progress=80,context='{"automatic_origin":true}',
                  next_run=now()-interval '2 hours'""")
        c.execute('UPDATE jobs SET progress=96,next_run=now() WHERE id=%s',(probe['id'],))
        c.execute("""UPDATE jobs SET context='{"manual_run":true}' WHERE id=%s""",(manual['id'],))
    monkeypatch.setattr(background_budget,'playback_active',lambda *_:True)
    assert workflow.claim('playing',stage_limits=caps) is None
    monkeypatch.setattr(background_budget,'playback_active',lambda *_:False)
    assert workflow.claim('manual',stage_limits=caps)['id']==manual['id']
    assert workflow.claim('probe',stage_limits=caps)['id']==probe['id']
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE id=%s",(manual['id'],))
        c.execute("UPDATE jobs SET archived_at=now() WHERE id=%s",(early['id'],))
    row=queue_capacity.snapshot({})['waiting']
    assert row['codec_pending']==1 and row['organize_pending']==0
    with db.tx() as c:
        c.execute("DELETE FROM jobs WHERE id=%s",(probe['id'],))
        assert c.execute("SELECT count(*) n FROM job_workset").fetchone()['n']==0
