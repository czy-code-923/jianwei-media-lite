import uuid
from concurrent.futures import ThreadPoolExecutor
import pytest
from pydantic import ValidationError
from psycopg.types.json import Jsonb
from orchestrator import automation,db,probe_guard,queue_capacity as capacity,queue_service,workflow
from orchestrator.adapters import Deferred
from test_sources_and_retention import source
from test_workflow import IDENT,isolated


CFG=dict(background_concurrency=5,workflow_concurrency=5,import_concurrency=4,codec_concurrency=2)
AMPLE=dict(shared_ready=True,emby_available_bytes=380*capacity.MIB,
           shared_available_bytes=500*capacity.MIB,emby_pid_room=48)


def test_codec_setting_and_pressure_fallback():
    assert automation.Settings().codec_concurrency==1
    for value in [0,4,True,2.5]:
        with pytest.raises(ValidationError):automation.Settings(codec_concurrency=value)
    drive={'kind':'openlist','config':{'background_limit':2,'probe_limit':2,'play_max_concurrent':3}}
    server={'kind':'emby','config':{'concurrency':3}}
    def limit(shared=AMPLE,accounts=(drive,drive,server),host=900,worker=200,imports=5):
        return capacity.codec_limit(CFG|{'codec_concurrency':3},imports,shared,host,worker,accounts)[0]
    assert limit()==3 and limit(accounts=(drive,server))==2
    assert limit(accounts=({'kind':'openlist','config':dict(drive['config'],play_reserved_slots=1)},server))==1
    assert limit(accounts=(drive,{'kind':'emby','config':{}}))==1
    assert limit(accounts=({'kind':'openlist','config':{'probe_limit':0}},server))==0
    assert limit({})==limit(AMPLE|{'emby_pid_room':21})==limit(imports=1)==1
    assert limit(AMPLE|{'emby_available_bytes':180*capacity.MIB})==1
    assert limit(AMPLE|{'shared_available_bytes':270*capacity.MIB})==limit(host=540)==2
    assert limit(worker=74)==1


def prepare(monkeypatch):
    db.save_setting('automation',CFG)
    monkeypatch.setattr(capacity,'host',lambda:{'memory_available_mib':850})
    monkeypatch.setattr(capacity,'worker_memory',lambda:{})
    monkeypatch.setattr(capacity.resource_budget,'snapshot',lambda **kw:AMPLE)
    source('emby',concurrency=2)
    return source('openlist',probe_limit=2,background_limit=2,play_max_concurrent=3,concurrency=1,interval_seconds=3)


def test_two_probes_reserve_before_strm_and_hot_reload_without_leaks(monkeypatch):
    cid=prepare(monkeypatch)
    def item(i):return dict(connector_id=cid,emby_item_id=str(i))
    with probe_guard.target(item(1)),probe_guard.permission('1'):
        probe_guard.require_permission(item(1))
        with pytest.raises(Deferred),probe_guard.permission('1'):pytest.fail('same item')
        with probe_guard.target(item(2)),probe_guard.permission('2'):
            assert queue_service.stage_activity()['probes']==2
            with db.tx() as c:
                assert c.execute("SELECT count(*) n FROM account_leases WHERE scope LIKE 'probe:%%'").fetchone()['n']==2
                assert not c.execute("SELECT 1 FROM account_leases WHERE scope IN ('api','link')").fetchone()
            with pytest.raises(Deferred),probe_guard.permission('3'):pytest.fail('third probe')
            db.save_setting('automation',CFG|{'codec_concurrency':1})
        with pytest.raises(Deferred),probe_guard.permission('4'):pytest.fail('reduced limit')
    assert queue_service.stage_activity()['probes']==0
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM account_leases').fetchone()
        c.execute("INSERT INTO playback_demands VALUES(%s,%s,now()+interval '1 minute')",(uuid.uuid4(),cid))
    with pytest.raises(Deferred,match='播放'),probe_guard.target(item(3)),probe_guard.permission('3'):
        pytest.fail('playback takes precedence')
    assert queue_service.stage_activity()['probes']==0


def test_multiple_workers_do_not_double_count_work_and_native_leases(monkeypatch):
    prepare(monkeypatch)
    ids=[workflow.create_job('fixture',IDENT|{'media_id':800+i})['id'] for i in range(4)]
    with db.tx() as c:
        for n,j in enumerate(ids):
            c.execute("""UPDATE jobs SET state='importing',progress=96,context=%s,
                 next_run=now()-interval '2 minutes'+%s*interval '1 second' WHERE id=%s""",
                      (Jsonb({'emby_id':str(n//2)}),n,j))
    stages=capacity.decision(CFG,drive_limits=True)['stage_limits']
    assert queue_service.ready_lanes(False,stages)['workflow_concurrency']==2
    first=workflow.claim('worker1',stage_limits=stages)
    token=probe_guard.job_id.set(first['id'])
    try:
        with probe_guard.permission(first['context']['emby_id']):
            assert queue_service.stage_activity()['codec_occupied']==1
            assert queue_service.ready_lanes(False,stages)['workflow_concurrency']==1
            with ThreadPoolExecutor(max_workers=3) as pool:
                rows=list(pool.map(lambda i:workflow.claim('worker'+str(i),stage_limits=stages),[2,3,4]))
            second,=[x for x in rows if x]
            assert second['context']['emby_id']!=first['context']['emby_id']
            assert queue_service.stage_activity()['codec_occupied']==2
            assert queue_service.ready_lanes(False,stages)['workflow_concurrency']==0
    finally:probe_guard.job_id.reset(token)


def test_zero_quota_preserves_cancellation():
    job=workflow.create_job('fixture',IDENT)
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing',progress=96,next_run=now() WHERE id=%s",(job['id'],))
    caps={'codec_concurrency':0}
    assert not workflow.claim('held',stage_limits=caps)
    with db.tx() as c:c.execute('UPDATE jobs SET cancel_requested=true WHERE id=%s',(job['id'],))
    assert workflow.claim('cancel',stage_limits=caps)['cancel_requested']


def test_disabled_probe_does_not_starve_follow_or_unrelated_intake():
    from orchestrator.task_priority import follow_active
    cid=source('openlist',probe_limit=0)
    job=workflow.create_job('fixture',IDENT,{'_subscription_id':str(uuid.uuid4())})
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing',progress=96,next_run=now() WHERE id=%s",(job['id'],))
        assert not follow_active(c)
        c.execute("UPDATE connectors SET config=config||%s WHERE id=%s",(Jsonb({'probe_limit':1}),cid))
        assert follow_active(c)


def test_zero_header_needs_two_consistent_samples_and_preserves_cloud_file(monkeypatch):
    from orchestrator import media_file_check as check
    from orchestrator.adapters import UpstreamError
    from test_dec07_features import account,mapped
    rid=mapped(account())
    with db.tx() as c:
        row=c.execute("UPDATE resources SET size=90000 WHERE id=%s RETURNING *",(rid,)).fetchone()
    chunks=[None,bytes(4096),b'x'*4096,b'x'*4096]
    monkeypatch.setattr(check.OpenList,'__init__',lambda *a:None)
    monkeypatch.setattr(check.OpenList,'stat',lambda *a:{'size':90000,'sha1':row['provider_hash']})
    monkeypatch.setattr(check.OpenList,'proxy_link',lambda *a:{})
    monkeypatch.setattr(check,'range_bytes',lambda client,ref,start,size:chunks.pop(0) if start else bytes(4096))
    check.check_after_no_tracks(row)
    for _ in range(2):
        with pytest.raises(Deferred):check.check_after_no_tracks(row)
    with pytest.raises(UpstreamError,match='中段有数据') as exc:check.check_after_no_tracks(row)
    assert exc.value.permanent
    with db.tx() as c:
        assert c.execute("SELECT 1 FROM resources WHERE id=%s AND available AND labels?'invalid_media'",(rid,)).fetchone()
