import uuid
import time,threading
from concurrent.futures import ThreadPoolExecutor
from psycopg.types.json import Jsonb
import pytest
from orchestrator import db,indexer,scan_schedule,workflow,recognition
from orchestrator.adapters import Deferred,account_slot
from orchestrator.task_priority import operation
from test_workflow import isolated,IDENT
from test_sources_and_retention import source


def cursor(cid):
    with db.tx() as c:
        return c.execute('SELECT * FROM index_cursors WHERE connector_id=%s AND path=%s',(cid,'/drive/Show')).fetchone()


def setup(monkeypatch):
    cid=uuid.UUID(source('openlist'))
    with db.tx() as c:
        c.execute('INSERT INTO index_cursors(connector_id,path) VALUES(%s,%s)',(cid,'/drive/Show'))
        account=c.execute('SELECT * FROM connectors WHERE id=%s',(cid,)).fetchone()
    monkeypatch.setattr(scan_schedule,'claim',lambda:(account,cursor(cid)))
    return cid


def test_112_files_lexical_second_page_discovers_88_through_99(monkeypatch):
    cid=setup(monkeypatch)
    names=sorted(f'Show.S01E{i:02d}.mkv' for i in range(1,113))
    calls=[]
    class Cloud:
        def __init__(self,*a):pass
        def list(self,path,page):
            calls.append(page)
            return {'total':112,'content':[{'name':name,'size':100} for name in names[(page-1)*100:page*100]]}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one() and cursor(cid)['page']==2
    assert indexer.one() and cursor(cid)['page']==1
    with db.tx() as c:
        rows=c.execute('SELECT path,missing_since FROM resources').fetchall()
    assert calls==[1,2] and len(rows)==112 and all(not r['missing_since'] for r in rows)
    assert all(any(f'E{i:02d}.' in r['path'] for r in rows) for i in range(88,100))
    assert cursor(cid)['scan_state']=={'last_page':{'page':2,'entries':12,'media':12,'total':112,'page_size':100}}


def test_page_size_switch_waits_for_the_next_directory_pass(monkeypatch):
    cid=setup(monkeypatch)
    db.save_setting('automation',{'scan_page_size':50})
    calls=[]
    names=[f'Show.S01E{i:03d}.mkv' for i in range(1,116)]
    class Cloud:
        def __init__(self,*a):pass
        def list(self,path,page,*,per_page=100):
            calls.append((page,per_page))
            return {'total':len(names),'content':[{'name':name,'size':100} for name in names[(page-1)*per_page:page*per_page]]}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one() and cursor(cid)['page']==2
    db.save_setting('automation',{'scan_page_size':20})
    assert indexer.one() and cursor(cid)['page']==3
    assert indexer.one() and cursor(cid)['page']==1
    assert cursor(cid)['scan_state']['last_page']['page_size']==50
    assert indexer.one() and cursor(cid)['page']==2
    assert calls==[(1,50),(2,50),(3,50),(1,20)]
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM resources WHERE missing_since IS NULL').fetchone()['n']==len(names)


def test_page_size_limits_and_legacy_cursor():
    from orchestrator import automation
    default=automation.Settings()
    account={'config':{'index_limits':{'page_size':180}}}
    rule=scan_schedule.limits(account,default.model_dump())
    assert scan_schedule.page_size({'page':1},rule)==180
    assert scan_schedule.page_size({'page':2,'scan_state':{}},rule)==100
    for model,key in ((automation.Settings,'scan_page_size'),(scan_schedule.Limits,'page_size')):
        for invalid in (19,201):
            with pytest.raises(ValueError):model(**{key:invalid})


def test_capacity_defers_only_new_folders_and_reopens_them(monkeypatch):
    cid=setup(monkeypatch)
    db.save_setting('system',{'index_max_dirs':100})
    db.save_setting('scan_account_budget',{str(cid):{'turns':[int(time.time())]}})
    with db.tx() as c:
        c.execute("""INSERT INTO index_cursors(connector_id,path)
            SELECT %s,'/drive/Existing-'||n FROM generate_series(1,98) n""",(cid,))
        c.execute("INSERT INTO index_cursors(connector_id,path,provider_modified) VALUES(%s,'/drive/Show/Known',now()-interval '2 days')",(cid,))
    class Cloud:
        def __init__(self,*a):pass
        def list(self,path,page):
            return {'total':2,'content':[{'name':'Known','is_dir':True,'modified':'2025-12-12T00:00:00Z'},
                                          {'name':'New','is_dir':True}]}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one()
    first=cursor(cid)
    assert first['capacity_blocked'] and first['scan_state']['last_page']['skipped_directories']==1
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM index_cursors').fetchone()['n']==100
        scan_schedule.save_system(c,{'index_max_dirs':0})
        assert c.execute("SELECT next_run<=now() AS ready FROM index_cursors WHERE path='/drive/Show'").fetchone()['ready']
    assert db.setting('scan_account_budget')[str(cid)]['turns']
    assert indexer.one() and not cursor(cid)['capacity_blocked']
    with db.tx() as c:
        assert c.execute("SELECT 1 FROM index_cursors WHERE path='/drive/Show/New'").fetchone()
    for invalid in (-1,99,100001,True,'30000'):
        with pytest.raises(ValueError):scan_schedule.Limits(directory_limit=invalid)


def test_30000_directory_backlog_keeps_discovery_fair_and_scan_budget_intact():
    cid=source('openlist',root='/drive',index_limits={'pages_per_hour':1})
    db.save_setting('automation',{'window_enabled':False})
    with db.tx() as c:
        c.execute("""INSERT INTO index_cursors(connector_id,path,last_success,next_run)
          SELECT %s,'/drive/Old-'||n,now()-interval '2 days',now()-interval '1 day' FROM generate_series(1,30000) n""",(cid,))
        c.execute("""INSERT INTO index_cursors(connector_id,path,last_success,next_run)
          VALUES(%s,'/drive',now(),now()+interval '1 day'),(%s,'/drive/Brand-New',NULL,now())""",(cid,cid))
        c.execute("INSERT INTO playback_leases(viewer,item_id,connector_id,expires_at) VALUES('browser','test',%s,now()+interval '1 minute')",(cid,))
    assert scan_schedule.claim() is None and not db.setting('scan_account_budget')
    with db.tx() as c:c.execute('DELETE FROM playback_leases')
    assert scan_schedule.claim()[1]['path']=='/drive/Brand-New'
    assert scan_schedule.claim() is None
    db.save_setting('scan_account_budget',{cid:{'turns':[],'discovery_streak':2}})
    with db.tx() as c:c.execute("INSERT INTO index_cursors(connector_id,path) VALUES(%s,'/drive/Another-New')",(cid,))
    assert scan_schedule.claim()[1]['path'].startswith('/drive/Old-')


@pytest.mark.parametrize('mode',['repeated','changed','truncated','legacy'])
def test_incomplete_snapshot_observes_additions_but_never_marks_missing(monkeypatch,mode):
    cid=setup(monkeypatch)
    with db.tx() as c:
        c.execute("INSERT INTO resources(id,connector_id,path,size,asset_key,last_seen_at) VALUES(%s,%s,'/drive/Show/old.mkv',100,'old',now()-interval '1 day')",(uuid.uuid4(),cid))
    class Cloud:
        def __init__(self,*a):pass
        def list(self,path,page):
            names=[f'E{i:03d}.mkv' for i in range(1,101)] if page==1 or mode=='repeated' else ['new.mkv']
            return {'total':113 if page==2 and mode=='changed' else 112,'content':[{'name':n,'size':100} for n in names]}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one()
    if mode=='legacy':
        with db.tx() as c:c.execute("UPDATE index_cursors SET scan_state='{}'")
    assert indexer.one()
    assert cursor(cid)['page']==1 and cursor(cid)['last_error']
    with db.tx() as c:assert not c.execute("SELECT missing_since FROM resources WHERE asset_key='old'").fetchone()['missing_since']


def test_empty_nonzero_total_is_not_a_complete_snapshot(monkeypatch):
    cid=setup(monkeypatch)
    class Cloud:
        def __init__(self,*a):pass
        def list(self,*a):return {'total':112,'content':[]}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one()
    assert cursor(cid)['failures']==1 and cursor(cid)['last_success'] is None and cursor(cid)['page']==1


def test_continuation_pages_precede_starting_unrelated_directories():
    cid=source('openlist')
    with db.tx() as c:
        c.execute("INSERT INTO index_cursors(connector_id,path,page,next_run) VALUES(%s,'/drive/Show',2,now()-interval '1 minute')",(cid,))
        c.execute("INSERT INTO index_cursors(connector_id,path,next_run) VALUES(%s,'/drive/Old',now()-interval '2 days')",(cid,))
    assert scan_schedule.claim()[1]['path']=='/drive/Show'


def test_blocked_account_does_not_spend_hourly_scan_budget():
    cid=source('openlist')
    with db.tx() as c:c.execute("INSERT INTO account_waiters VALUES(%s,%s,now()+interval '1 minute')",(uuid.uuid4(),cid))
    assert scan_schedule.claim() is None and not db.setting('scan_account_budget')
    with db.tx() as c:c.execute('DELETE FROM account_waiters')
    assert scan_schedule.claim()


def test_due_page_can_queue_during_pacing_without_borrowing_future_budget():
    cid=source('openlist',interval_seconds=3,index_limits={'pages_per_hour':1})
    db.save_setting('automation',{'window_enabled':False})
    with db.tx() as c:
        c.execute("UPDATE connectors SET next_allowed=now()+interval '9 seconds'")
    assert scan_schedule.claim() is None and not db.setting('scan_account_budget')
    with db.tx() as c:
        c.execute("UPDATE connectors SET next_allowed=now(),circuit_until=now()+interval '3 seconds'")
    assert scan_schedule.claim() is None and not db.setting('scan_account_budget')
    with db.tx() as c:
        earliest=c.execute("""UPDATE connectors SET next_allowed=now()+interval '0.65 seconds',
            circuit_until=NULL RETURNING next_allowed""").fetchone()['next_allowed']
    account,_=scan_schedule.claim()
    gate=db.setting('scan_account_budget')[cid]
    assert len(scan_schedule.recent(gate,time.time()))==1
    assert gate['turns'][0]>=earliest.timestamp()
    assert gate['next']>=gate['turns'][0]+15
    with scan_schedule.page_turn(account),account_slot(account):
        with db.tx() as c:assert c.execute('SELECT now()>=%s AS paced',(earliest,)).fetchone()['paced']
    assert scan_schedule.claim() is None


def test_probe_waits_for_inflight_api_and_yields_to_playback():
    from orchestrator import probe_guard,play_deadline
    cid=source('openlist',interval_seconds=1,concurrency=1)
    with db.tx() as c:
        account=c.execute('SELECT * FROM connectors WHERE id=%s',(cid,)).fetchone()
        lease=uuid.uuid4()
        c.execute("INSERT INTO account_leases VALUES(%s,%s,'api',now()+interval '30 seconds')",(lease,cid))
    def probe():
        token=probe_guard.active.set(True)
        try:
            with play_deadline.budget(4),account_slot(account):
                with db.tx() as c:
                    assert c.execute("SELECT count(*) n FROM account_leases WHERE scope IN ('api','link')").fetchone()['n']==1
                    assert not c.execute('SELECT 1 FROM account_task_waiters').fetchone()
                return True
        finally:probe_guard.active.reset(token)
    def waiting(future):
        for _ in range(60):
            with db.tx() as c:
                if c.execute('SELECT 1 FROM account_task_waiters').fetchone():return
            if future.done():break
            time.sleep(.025)
        pytest.fail('probe did not queue')
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt=pool.submit(probe)
        waiting(attempt)
        with db.tx() as c:c.execute('DELETE FROM account_leases WHERE id=%s',(lease,))
        assert attempt.result(timeout=5)
        with db.tx() as c:c.execute('UPDATE connectors SET next_allowed=now()')
        with scan_schedule.page_turn(account):
            attempt=pool.submit(probe)
            waiting(attempt)
            with db.tx() as c:c.execute("INSERT INTO playback_demands VALUES(%s,%s,now()+interval '8 seconds')",(uuid.uuid4(),cid))
            with pytest.raises(Deferred,match='前台播放'):attempt.result(timeout=5)
            with account_slot(account,'link'):pass
        with db.tx() as c:
            c.execute('DELETE FROM playback_demands')
            c.execute('UPDATE connectors SET next_allowed=now()')
            c.execute("INSERT INTO playback_leases(viewer,item_id,connector_id,expires_at) VALUES('viewer','film',%s,now()+interval '1 minute')",(cid,))
        with pytest.raises(Deferred,match='前台播放'):probe()
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM account_task_waiters').fetchone()
        assert not c.execute('SELECT 1 FROM account_leases').fetchone()


def test_probe_deadline_keeps_account_cooldown_and_cleans_waiter():
    from orchestrator import probe_guard,play_deadline
    source('openlist',interval_seconds=3)
    with db.tx() as c:
        account=c.execute("UPDATE connectors SET next_allowed=now()+interval '3 seconds' RETURNING *").fetchone()
    token=probe_guard.active.set(True)
    try:
        with pytest.raises(play_deadline.SlowResolution),play_deadline.budget(.5),account_slot(account):
            pytest.fail('probe exceeded budget')
    finally:probe_guard.active.reset(token)
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM account_task_waiters').fetchone()
        assert not c.execute('SELECT 1 FROM account_leases').fetchone()
        assert c.execute('SELECT next_allowed FROM connectors').fetchone()['next_allowed']==account['next_allowed']


def test_manual_deferral_releases_waiter_and_automation_resumes():
    cid=source('openlist')
    with db.tx() as c:a=c.execute('SELECT * FROM connectors WHERE id=%s',(cid,)).fetchone()
    with operation():
        with pytest.raises(Deferred):
            with account_slot(a):
                with pytest.raises(Deferred):
                    with operation(False),account_slot(a):pass
                raise Deferred('temporary capacity wait',retry_after=10)
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM account_task_waiters').fetchone()
        assert not c.execute('SELECT 1 FROM account_leases').fetchone()
        c.execute('UPDATE connectors SET next_allowed=now()')
    with account_slot(a):pass


def test_scheduled_job_deferral_retries_without_failure_or_pause(monkeypatch):
    db.save_setting('system',{'paused':False})
    job=workflow.create_job('automatic',IDENT)
    monkeypatch.setattr(workflow,'step',lambda job:(_ for _ in ()).throw(Deferred('账号并发已满',retry_after=20)))
    assert workflow.work_once('fixture')
    with db.tx() as c:
        row=c.execute('SELECT *,next_run>now() AS retry_scheduled FROM jobs WHERE id=%s',(job['id'],)).fetchone()
        assert row['attempt']==0 and row['state']=='searching' and row['retry_scheduled'] and row['lease_owner'] is None
        assert not db.system()['paused']
        c.execute('UPDATE jobs SET next_run=now() WHERE id=%s',(job['id'],))
    monkeypatch.setattr(workflow,'step',lambda job:workflow.transition(job,'completed',100))
    assert workflow.work_once('fixture')
    with db.tx() as c:assert c.execute('SELECT state FROM jobs WHERE id=%s',(job['id'],)).fetchone()['state']=='completed'


def test_scan_fair_turn_does_not_leak_or_increase_api_concurrency():
    cid=source('openlist',interval_seconds=1)
    with db.tx() as c:a=c.execute('SELECT * FROM connectors WHERE id=%s',(cid,)).fetchone()
    def bulk():
        with operation(),account_slot(a):return True
    with ThreadPoolExecutor(max_workers=1) as pool:
        with scan_schedule.page_turn(a):
            with pytest.raises(Deferred,match='目录分页'):pool.submit(bulk).result(timeout=3)
            with account_slot(a):
                with db.tx() as c:assert c.execute("SELECT count(*) AS n FROM account_leases WHERE scope IN ('api','link')").fetchone()['n']==1
        with db.tx() as c:
            assert not c.execute("SELECT 1 FROM account_leases WHERE scope='scan-priority'").fetchone()
            assert not c.execute('SELECT 1 FROM account_task_waiters').fetchone()
            c.execute('UPDATE connectors SET next_allowed=now()')
        assert pool.submit(bulk).result(timeout=3)


def test_scan_waits_for_inflight_call_but_playback_bypasses_fair_turn():
    cid=source('openlist',interval_seconds=1);started=threading.Event()
    with db.tx() as c:a=c.execute('SELECT * FROM connectors WHERE id=%s',(cid,)).fetchone()
    def background():
        with account_slot(a):started.set();time.sleep(.2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first=pool.submit(background);assert started.wait(timeout=2)
        with scan_schedule.page_turn(a):
            with account_slot(a):
                with db.tx() as c:assert c.execute("SELECT count(*) AS n FROM account_leases WHERE scope='api'").fetchone()['n']==1
        first.result(timeout=3)
        with db.tx() as c:c.execute('UPDATE connectors SET next_allowed=now()')
        def play():
            with account_slot(a,'link'):return True
        with scan_schedule.page_turn(a):assert pool.submit(play).result(timeout=3)


def test_booting_openlist_yields_automatic_verification_without_account_penalty(monkeypatch):
    from orchestrator import cloud,adapters
    monkeypatch.setattr(cloud,'_restore_until',0)
    monkeypatch.setattr(adapters,'endpoint',lambda url,*_:url)
    monkeypatch.setattr(workflow,'adapter',lambda row:None)
    monkeypatch.setattr(adapters.OpenList,'json',lambda *a,**kw:{'code':200,'data':{'size':64}})
    source('emby')
    cid=source('openlist',managed_cloud=True,url='http://openlist:5244',root='/drive')
    job=workflow.create_job('automatic',IDENT)
    entry={'connector_id':cid,'name':'Fixture.mkv','size':64,'path':'/drive/Fixture.mkv'}
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='verifying',context=%s WHERE id=%s",
                  (Jsonb({'automatic_origin':True,'files':[entry],'expected':[]}),job['id']))
    cloud.begin_restore()
    assert workflow.work_once('boot')
    with db.tx() as c:
        row=c.execute("SELECT *,next_run>now() AS later FROM jobs WHERE id=%s",(job['id'],)).fetchone()
        assert row['state']=='verifying' and row['attempt']==0 and row['later']
        assert row['lease_owner'] is None and '恢复挂载' in row['last_error']
        assert not c.execute('SELECT 1 FROM account_leases').fetchone()
        assert not c.execute('SELECT 1 FROM connectors WHERE failures>0 OR circuit_until>now()').fetchone()
        c.execute('UPDATE jobs SET next_run=now() WHERE id=%s',(job['id'],))
    monkeypatch.setattr(cloud,'_restore_until',0)
    assert workflow.work_once('ready')
    with db.tx() as c:
        row=c.execute("SELECT state,attempt FROM jobs WHERE id=%s",(job['id'],)).fetchone()
        assert row['state']=='importing' and row['attempt']==0
