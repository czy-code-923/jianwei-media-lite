from orchestrator import db,workflow
from test_workflow import isolated,IDENT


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
