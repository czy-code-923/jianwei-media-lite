import uuid
from datetime import datetime
import httpx
import pytest
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from orchestrator import db, standalone, tracking, workflow, config
from orchestrator.security import password_hash, seal
from test_workflow import isolated


@pytest.fixture(autouse=True)
def household(isolated):
    standalone.bootstrap()
    with db.tx() as c:
        c.execute('TRUNCATE lite_sessions,lite_users CASCADE')
    db.save_setting('admin_hash', password_hash('admin-test-long-password'))
    from orchestrator.api import app
    client = TestClient(app)
    client.headers['X-JW-Intent'] = 'admin'
    assert client.post('/api/lite/login', json={'username': 'admin', 'password': 'admin-test-long-password'}).status_code == 200
    yield client


def member_client(admin, name):
    created = admin.put('/api/lite/users', json={'username': name, 'password': 'member-long-password'})
    assert created.status_code == 200
    from orchestrator.api import app
    client = TestClient(app)
    client.headers['X-JW-Intent'] = 'admin'
    assert client.post('/api/lite/login', json={'username': name, 'password': 'member-long-password'}).status_code == 200
    return client, created.json()['recovery_code']


def body(**kw):
    return {'title': '测试作品', 'media_type': 'movie', 'media_id': 123, 'idempotency_key': str(uuid.uuid4())} | kw


def test_household_discovery_review_and_private_overview(household,monkeypatch):
    from orchestrator import catalog,discovery,sources
    from test_sources_and_retention import source
    disk=source('openlist')
    db.save_setting('request_dispatch',{'mode':'auto','storage_mode':'cloud_direct','storage_accounts':[disk]})
    member,_=member_client(household,'viewer')
    monkeypatch.setattr(discovery,'native_lookup',lambda viewer:(None,None))
    monkeypatch.setattr(catalog,'canonical_search',lambda *_:{'items':[{'id':123,'title':'检索作品','source':'tmdb'}]})
    found=member.get('/api/lite/discovery?q=检索作品&kind=movie').json()
    assert found['items'][0]['available'] is None
    assert member.post('/api/lite/discovery/request',json=body(storage_mode='local')).status_code==403
    result=member.post('/api/lite/discovery/request',json=body())
    assert result.status_code==200,result.text
    assert 'storage' not in result.json()
    record=member.get('/api/lite/requests').json()['items'][0]
    assert record['awaiting_dispatch'] and 'storage_mode' not in record and 'source_selection' not in record['payload']
    home=member.get('/api/lite/household').json()
    assert set(home)=={'recent','requests','counts','library_total'} and home['library_total'] is None and len(home['requests'])==1
    assert member.post('/api/search/execute',json={'result_id':str(uuid.uuid4())}).status_code==401
    execute=household.post('/api/lite/discovery/request',json=body())
    assert execute.status_code==200,execute.text
    with db.tx() as c:
        job=c.execute('SELECT * FROM jobs WHERE id=%s',(result.json()['job_id'],)).fetchone()
    assert str(job['id'])==execute.json()['job_id'] and job['state']=='searching'
    assert job['policy']['account_ids']==[disk]
    assert sources.delivery_mode({'kind':'mteam','config':{}},{'kind':'torrent'},job['policy'])=='upload_then_delete'


def test_job_retry_override_and_member_thumbnail_authorization(household,monkeypatch):
    from orchestrator import thumbnails
    job=workflow.create_job('样本',{'source':'tmdb','media_id':771,'media_type':'movie'})
    path=f"/api/jobs/{job['id']}/retry-policy"
    assert household.put(path,json={'minutes':17}).json()['minutes']==17
    assert household.get(f"/api/jobs/{job['id']}").json()['retry_minutes']==17
    assert household.put(path,json={'minutes':0}).json()['minutes']==10
    member,_=member_client(household,'thumb-viewer')
    monkeypatch.setattr(thumbnails,'lookup',lambda *a:b'jpeg')
    result=member.get('/api/lite/thumbnail/tmdb/movie/771')
    assert result.status_code==200 and result.headers['cache-control']=='private, max-age=1800'
    assert member.put(path,json={'minutes':5}).status_code==401
    from orchestrator.api import app
    assert TestClient(app).get('/api/lite/thumbnail/tmdb/movie/771').status_code==401


def test_playback_defers_scan_and_ingest_without_consuming_queue(household):
    from orchestrator import automation,recognition,scan_schedule
    from test_sources_and_retention import source
    account=source('openlist')
    job=workflow.create_job('待入库',{'source':'tmdb','media_id':125,'media_type':'movie'})
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing' WHERE id=%s",(job['id'],))
        c.execute("INSERT INTO playback_leases(viewer,item_id,connector_id,expires_at) VALUES('viewer','item',%s,now()+interval '1 minute')",(account,))
    assert scan_schedule.claim() is None and not db.setting('scan_account_budget')
    assert not automation.one() and not recognition.one()
    assert workflow.claim('priority') is None
    with db.tx() as c:c.execute('DELETE FROM playback_leases')
    assert workflow.claim('priority')['id']==job['id']


def test_request_search_and_follow_share_one_priority_above_automatic_intake(household):
    from test_sources_and_retention import source
    account=source('openlist')
    def job(media_id,policy=None,context=None):
        return workflow.create_job(str(media_id),{'source':'tmdb','media_id':media_id,'media_type':'movie'},policy,context=context)
    automatic=job(180,context={'automatic_origin':True})
    following=job(181,{'_subscription_id':str(uuid.uuid4())})
    search=job(182,context={'search_result_id':'fixture','manual_run':True})
    request=job(183,{'_request_origin':True},context={'manual_run':True})
    expected=[following,search,request]
    with db.tx() as c:
        for delay,row in enumerate([automatic,*expected]):
            c.execute("UPDATE jobs SET next_run=now()-interval '2 minutes'+%s*interval '1 second' WHERE id=%s",(delay,row['id']))
        c.execute("INSERT INTO playback_leases(viewer,item_id,connector_id,expires_at) VALUES('viewer','item',%s,now()+interval '1 minute')",(account,))
    assert workflow.claim('priority',foreground_only=True) is None
    assert workflow.claim('automatic') is None
    with db.tx() as c:c.execute('DELETE FROM playback_leases')
    for row in expected:assert workflow.claim('priority',foreground_only=True)['id']==row['id']
    assert workflow.claim('priority',foreground_only=True) is None
    # A running follow now reserves the background lane until it yields.
    # Search and request leases alone still permit automatic work.
    assert workflow.claim('automatic') is None
    with db.tx() as c:
        c.execute("""UPDATE jobs SET lease_owner=NULL,lease_until=NULL,next_run=now()+interval '1 minute'
                     WHERE id=%s AND lease_owner='priority'""",(following['id'],))
    assert workflow.claim('automatic')['id']==automatic['id']


def test_manual_subdirectory_stays_in_scope(household,monkeypatch):
    from orchestrator import automation,indexer,scan_schedule
    from test_sources_and_retention import source
    account=source('openlist',root='/drive')
    calls=[]
    class Drive:
        def __init__(self,*args):pass
        def list(self,path,page,*,refresh=False):
            calls.append((path,refresh))
            return {'total':1,'content':[{'name':'Season 1','is_dir':True}]} if path=='/drive/Show' else {'total':0,'content':[]}
    monkeypatch.setattr(indexer,'OpenList',Drive)
    monkeypatch.setattr(automation,'in_window',lambda *args:False)
    with db.tx() as c:c.execute("INSERT INTO index_cursors(connector_id,path) VALUES(%s,'/drive/Other')",(account,))
    assert household.post('/api/resources/scan',json={'account_id':account,'path':'/drive/Show'}).status_code==200
    assert indexer.one(manual_only=True)
    with db.tx() as c:
        rows=c.execute('SELECT path,manual_until FROM index_cursors ORDER BY path').fetchall()
        assert [r['path'] for r in rows if r['manual_until']]==['/drive/Show/Season 1']
        c.execute("DELETE FROM settings WHERE key='scan_account_budget'")
    assert indexer.one(manual_only=True) and calls==[('/drive/Show',True),('/drive/Show/Season 1',False)]


def test_media_scan_revisits_bound_dirs_and_exposes_disc_image(household,monkeypatch):
    from orchestrator import automation,indexer,metadata_policy,recognition,scan_schedule
    from test_sources_and_retention import source
    cid=source('openlist',root='/drive')
    target='/drive/见微媒体库/欧美剧'
    db.save_setting('system',{'paused':False})
    db.save_setting('cloud_folders:'+cid,{'western':target})
    with db.tx() as c:
        for folder in ('/drive',target,target+'/Show',target+'/Backoff',target+'-other'):
            c.execute("""INSERT INTO index_cursors(connector_id,path,last_success,next_run,last_error)
                VALUES(%s,%s,now()-interval '80 minutes',now()+interval '3 hours',%s)""",
                (cid,folder,'等待退避' if folder.endswith('Backoff') else ''))
    view=household.get('/api/resources/scan-settings').json()['items'][0]
    assert view['media_roots']==[target] and view['due_count']==2 and view['next_path'] in (target,target+'/Show')
    assert view['effective']['media_revisit_seconds']==3600
    calls=[]
    class Cloud:
        def __init__(self,*a):pass
        def list(self,path,page):
            calls.append(path)
            return {'total':1,'content':[{'name':'Show.iso','size':50000}]} if path==target+'/Show' else {'total':0,'content':[]}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one()
    with db.tx() as c:c.execute("DELETE FROM settings WHERE key='scan_account_budget'")
    assert indexer.one() and set(calls)=={target,target+'/Show'}
    item=household.get('/api/resources?q=Show.iso').json()['items'][0]
    assert item['labels']['disc_image'] and not item['imported'] and item['identity']=={}
    assert household.post('/api/resources/'+item['id']+'/organize',json={}).status_code==409
    db.save_setting('automation',{'auto_import':True})
    assert automation.one()
    monkeypatch.setattr(metadata_policy,'match',lambda *_:(None,'测试原盘片名需确认'))
    assert recognition.one()
    result=household.get('/api/resources?q=Show.iso').json()['items'][0]
    assert not result['imported'] and result['labels']['recognition']['state']=='manual'
    with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==0


def test_stale_dian_card_never_resolves_another_record():
    from orchestrator.dian_browser import CandidateChanged,selected_card
    card={'id':'one','unlocked':True,'cost':0}
    assert selected_card([{'id':'other'},card],'one')==(1,card)
    with pytest.raises(CandidateChanged):selected_card([{'id':'other'}],'one')
    with pytest.raises(CandidateChanged):selected_card([card,card],'one')


def test_independent_automatic_quality_defaults(household):
    request='/api/tracking/dispatch';follow='/api/subscriptions/dispatch-policy'
    assert household.get(request).json()['quality']==household.get(follow).json()['quality']=='highest'
    assert household.put(request,json={'quality':'1080p'}).status_code==200
    assert household.put(follow,json={'quality':'2160p'}).status_code==200
    created=household.post('/api/lite/discovery/request',json=body())
    with db.tx() as c:
        assert c.execute('SELECT policy FROM jobs WHERE id=%s',(created.json()['job_id'],)).fetchone()['policy']['quality']=='1080p'
    assert household.get(follow).json()['quality']=='2160p'

def test_overview_counts_unique_verified_live_media_versions(household):
    from test_automation import resource
    pending=resource('/drive/pending.mkv')
    first=resource('/drive/episode.mkv',mapped=True)
    replica=resource('/drive/replica.mkv',mapped=True)
    expired=resource('/drive/expired.mkv',mapped=True)
    with db.tx() as c:
        c.execute("UPDATE resources SET emby_item_id='expired',expires_at=now()-interval '1 second' WHERE id=%s",(expired,))
    assert household.get('/api/overview').json()['resources']==1
    path='/api/overview/task-pipeline'
    assert household.get(path).json()['resources']==1
    with db.tx() as c:
        c.execute("UPDATE resources SET emby_source_id='alternate' WHERE id=%s",(replica,))
    current=household.get(path).json()
    assert current['resources']==2 and current['completed_today']==0
    with db.tx() as c:
        c.execute("UPDATE resources SET emby_source_id=(SELECT emby_source_id FROM resources WHERE id=%s) WHERE id=%s",(first,replica))
    assert household.get(path).json()['resources']==1
    listing=household.get('/api/resources?status=imported').json()
    assert {r['id'] for r in listing['items']}=={str(first),str(replica)}
    assert all(row['imported'] for row in listing['items']) and str(pending) not in {row['id'] for row in listing['items']}


def test_pipeline_includes_pending_and_today_without_counting_archived_or_duplicates(household):
    from datetime import datetime, timedelta, timezone
    counts={'blocked':False,'searching':False,'completed':False,'verifying':True}
    with db.tx() as c:
        for state,archived in counts.items():
            c.execute("INSERT INTO jobs(id,asset_key,title,identity,policy,state,updated_at,archived_at) VALUES(%s,%s,'Fixture','{}','{}',%s,%s,%s)",
                (uuid.uuid4(),state,state,datetime.now(timezone.utc),datetime.now(timezone.utc) if archived else None))
        c.execute("INSERT INTO jobs(id,asset_key,title,identity,policy,state,updated_at) VALUES(%s,'old','Fixture','{}','{}','completed',%s)", (uuid.uuid4(),datetime.now(timezone.utc)-timedelta(days=2)))
        c.execute("INSERT INTO jobs(id,asset_key,title,identity,policy,state,context) VALUES(%s,'duplicate','Fixture','{}','{}','searching','{\"duplicate_of\":\"parent\"}')",(uuid.uuid4(),))
        c.execute("INSERT INTO jobs(id,asset_key,title,identity,policy,state,context) VALUES(%s,'excluded','Fixture','{}','{}','blocked','{\"subscription_scope_excluded\":true}')",(uuid.uuid4(),))
        c.execute("UPDATE jobs SET lease_until=now()+interval '2 minutes' WHERE asset_key='searching'")
        c.execute("INSERT INTO jobs(id,asset_key,title,identity,policy,state,next_run) VALUES(%s,'retry','Fixture','{}','{}','importing',now()+interval '5 minutes')",(uuid.uuid4(),))
    result=household.get('/api/overview/task-pipeline').json()
    assert result=={'stages':{'blocked':1,'searching':1,'importing':1},'completed_today':1,'running':1,'resources':0,'awaiting_codec':0,
                    'deferred':1,'queued':0,'blocked':1,'pacing':result['pacing']}
    assert result['pacing']['steps_10m']==0
    assert household.get('/api/overview').json()['pipeline']==result
    with db.tx() as c:
        fields=c.execute("""SELECT a.attname FROM pg_index i JOIN pg_attribute a
            ON a.attrelid=i.indrelid AND a.attnum=ANY(i.indkey)
            WHERE i.indexrelid='jobs_dashboard_stages'::regclass
              AND i.indrelid='jobs'::regclass AND i.indisvalid AND i.indisready""").fetchall()
        assert {'state','updated_at','archived_at','lease_until','next_run','progress'} <= {r['attname'] for r in fields}
        c.execute("UPDATE jobs SET progress=96 WHERE asset_key='retry'")
    assert household.get('/api/overview/task-pipeline').json()==dict(result,awaiting_codec=1)


def test_request_completion_uses_event_time_and_member_library_total(household,monkeypatch):
    from orchestrator import discovery
    member,_=member_client(household,'timeline')
    created=member.post('/api/lite/requests',json=body()).json()
    with db.tx() as c:
        c.execute('UPDATE outbox SET sent_at=now()')
        job=c.execute('SELECT * FROM jobs WHERE id=%s',(created['job_id'],)).fetchone()
        workflow.emit(c,job,'completed',100,'done')
        sent=c.execute("UPDATE outbox SET created_at=now()-interval '2 hours' WHERE sent_at IS NULL RETURNING created_at").fetchone()['created_at']
    assert tracking.dispatch_one()
    record=member.get('/api/lite/requests').json()['items'][0]
    assert datetime.fromisoformat(record['completed_at'])==sent and record['progress']==100
    class Native:
        def api(self,_method,path,params):
            assert path=='/Users/timeline/Items'
            return httpx.Response(200,json={'Items':[],'TotalRecordCount':428})
    monkeypatch.setattr(discovery,'native_lookup',lambda info:(Native(),'/Users/'+info['username']+'/Items'))
    data=member.get('/api/lite/household').json()
    assert data['library_total']==428 and not data['recent'] and data['requests'][0]['completed_at']==record['completed_at']

def test_overview_follow_deduplicates_seasons_and_refreshes_only_mapped_episodes(household):
    from test_automation import resource
    a={'source':'tmdb','media_type':'tv','media_id':45}
    b=a|{'media_id':23}
    with db.tx() as c:
        for ident,title,enabled,age in [(a|{'season':1},'甲',False,3),(a|{'season':2},'甲',True,1),(b,'乙',True,2)]:
            c.execute("INSERT INTO subscriptions(id,title,identity,policy,enabled,created_at) VALUES(%s,%s,%s,'{}',%s,now()-%s*interval '1 hour')",
                      (uuid.uuid4(),title,Jsonb(ident),enabled,age))
    resource('/drive/a166.mkv',a|{'season':1,'episode':166},mapped=True)
    resource('/drive/a999.mkv',a|{'season':3,'episode':999},mapped=True)
    resource('/drive/a44.mkv',a|{'season':2,'episode':44})
    expired=resource('/drive/a57.mkv',a|{'season':2,'episode':57},mapped=True)
    with db.tx() as c:c.execute("UPDATE resources SET expires_at=now()-interval '1 hour' WHERE id=%s",(expired,))
    resource('/drive/b2.mkv',b|{'season':1,'episode':2},mapped=True)
    rows=household.get('/api/overview').json()['subscriptions']
    assert [(x['title'],x['latest_season'],x['latest_episode']) for x in rows]==[('甲',1,166),('乙',1,2)]
    assert rows[0]['enabled']
    resource('/drive/a11.mkv',a|{'season':2,'episode':11},mapped=True)
    current=household.get('/api/overview/subscriptions').json()['items']
    assert (current[0]['latest_season'],current[0]['latest_episode'])==(2,11)


def test_follow_progress_advances_on_live_mapping_and_preserves_gaps(household):
    from test_automation import resource
    ident={'source':'tmdb','media_type':'tv','media_id':236534,'season':1}
    sid,collection=uuid.uuid4(),uuid.uuid4()
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',
                  (sid,'牧神记',Jsonb(ident),Jsonb({'start_episode':114,'_follow_plan':[[1,114],[1,115],[1,116],[1,117]]})))
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',
                  (collection,'范围测试',Jsonb(ident|{'episode_start':114,'episode_end':115}),Jsonb({'subscription_mode':'collection'})))
    def read(identifier):
        return next(x for x in household.get('/api/subscriptions').json()['items'] if x['id']==str(identifier))
    assert read(sid)['follow_target']=={'season':1,'episode':114}
    resource('/drive/e116.mkv',ident|{'episode':116},mapped=True)
    resource('/drive/e115-pending.mkv',ident|{'episode':115})
    resource('/drive/e114.mkv',ident|{'episode':114},mapped=True)
    row=read(sid)
    assert row['follow_target']=={'season':1,'episode':115}
    assert row['policy']['start_episode']==114 and '_follow_plan' not in row['policy']
    assert read(collection)['follow_collection']['remaining']==1
    episode=resource('/drive/e115.mkv',ident|{'episode':115},mapped=True)
    assert read(sid)['follow_target']=={'season':1,'episode':117}
    assert read(collection)['follow_target'] is None
    with db.tx() as c:c.execute('UPDATE resources SET available=false WHERE id=%s',(episode,))
    assert read(sid)['follow_target']=={'season':1,'episode':115}


def test_follow_range_job_lists_the_actual_single_file(household):
    identity={'source':'tmdb','media_type':'tv','media_id':303287,'season':1,'episode':23}
    candidate={'kind':'cloud_share','title':'一斩苍穹 S01E01 etc 23 files','dian_scope':'第1季 · 第 1-23 集'}
    entry={'name':'一斩苍穹 S01E23 2160p.mkv','size':100}
    job=workflow.create_job('一斩苍穹',identity,context={'candidate':candidate,'files':[entry]})
    with db.tx() as c:c.execute("UPDATE jobs SET state='completed' WHERE id=%s",(job['id'],))
    listing=household.get('/api/jobs').json()['items'][0]
    assert listing['episode_file']==entry['name'] and listing['release_title']==candidate['title']
    detail=household.get('/api/jobs/'+str(job['id'])).json()
    assert detail['files']==[entry] and detail['candidate']['collection']


def test_archived_cancelled_follow_can_resume_once_with_current_rules(household):
    sid=uuid.uuid4();series={'source':'tmdb','media_type':'tv','media_id':223911,'season':1}
    old=workflow.create_job('仙逆',series|{'episode':172},{'_subscription_id':str(sid),'execution_mode':'auto'})
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',
                  (sid,'仙逆',Jsonb(series),Jsonb({'execution_mode':'manual','start_episode':172})))
        c.execute("UPDATE jobs SET state='cancelled',cancel_requested=true,archived_at=now() WHERE id=%s",(old['id'],))
    listing=household.get('/api/jobs?archived=true').json()['items'][0]
    assert listing['id']==str(old['id']) and listing['can_resume_cancelled']
    reply=household.post(f"/api/jobs/{old['id']}/resume-follow",json={})
    assert reply.status_code==200,reply.text
    new=reply.json()['id']
    assert household.post(f"/api/jobs/{old['id']}/resume-follow",json={}).json()['id']==new
    with db.tx() as c:
        previous=c.execute('SELECT * FROM jobs WHERE id=%s',(old['id'],)).fetchone()
        assert previous['state']=='cancelled' and previous['archived_at']
        job=c.execute('SELECT * FROM jobs WHERE id=%s',(new,)).fetchone()
        assert job['identity']['episode']==172 and job['generation']==2
        assert job['policy']['execution_mode']=='manual' and job['state']=='searching'
    assert household.get('/api/jobs?archived=true').json()['items'][0]['can_resume_cancelled'] is False


def test_subscription_api_saves_a_future_local_query_window(household):
    sid=str(uuid.uuid4());identity={'source':'tmdb','media_type':'tv','media_id':236534,'season':1}
    window={'start_local':'2099-12-20T11:00','check_minutes':10,'duration_hours':24,'repeat_days':7}
    body={'title':'牧神记','identity':identity,'enabled':True,'interval_seconds':21600,
          'policy':{'start_episode':114,'window':window}}
    result=household.put('/api/subscriptions/'+sid,json=body)
    assert result.status_code==200,result.text
    row=household.get('/api/subscriptions').json()['items'][0]
    assert not row['manual_requested'] and row['policy']['window']==window|{'timezone':'Asia/Shanghai','episode_count':1}
    assert row['next_run'].startswith('2099-12-20T03:00:00')
    body['policy']['window'].update(duration_hours=None,episode_count=3)
    assert household.put('/api/subscriptions/'+sid,json=body).status_code==200
    saved=household.get('/api/subscriptions').json()['items'][0]['policy']['window']
    assert saved['duration_hours'] is None and saved['episode_count']==3
    body['policy']['window']['duration_hours']=30
    body['policy']['window']['repeat_days']=1
    assert household.put('/api/subscriptions/'+sid,json=body).status_code==400

def test_subscription_and_search_execution_save_real_source_uuids(household):
    from test_sources_and_retention import source
    dian=source('dianying')
    mteam=source('mteam',search_only=True)
    sid=str(uuid.uuid4());ident={'source':'tmdb','media_type':'tv','media_id':70,'season':1}
    path='/api/subscriptions/'+sid
    policy={'source_mode':'only','site_ids':[dian,mteam]}
    data={'title':'追新来源测试','identity':ident,'policy':policy,'interval_seconds':3600}
    response=household.put(path,json=data)
    assert response.status_code==200,response.text
    assert household.put(path,json=data|{'policy':policy|{'site_ids':['on']}}).status_code==400
    found=household.get('/api/subscriptions').json()['items'][0]
    assert found['policy']['site_ids']==[dian,mteam]
    result=uuid.uuid4()
    with db.tx() as c:c.execute("INSERT INTO search_results VALUES(%s,%s,now()+interval '5 minutes')",
        (result,seal({'title':'追新来源测试','identity':ident|{'episode':1},'quality':'any','source_policy':policy,'candidate':{'title':'Test.S01E01.1080p','source':dian}})))
    reply=household.post('/api/search/execute',json={'result_id':str(result)})
    assert reply.status_code==200,reply.text
    with db.tx() as c:saved=c.execute('SELECT policy FROM jobs WHERE id=%s',(reply.json()['id'],)).fetchone()['policy']
    assert saved['site_ids']==[dian,mteam] and saved['source_mode']=='only'


def test_job_pager_and_detail_include_safe_context_without_tokens(household):
    from test_sources_and_retention import source
    site=source('mteam')
    ident={'source':'tmdb','media_type':'tv','media_id':1700,'season':1}
    for episode in range(1,32):
        job=workflow.create_job('分页样本',ident|{'episode':episode},
            context={'candidate':{'title':'Episode '+str(episode),'source':str(site),'size':100,'url_secret':'unexposed'},
              'files':[{'name':'Episode.mkv','size':100,'remote':'private'}],'emby_id':'102'})
    first=household.get('/api/jobs?q=分页样本').json()
    second=household.get('/api/jobs?page=2&q=分页样本').json()
    assert first['total']==31 and len(first['items'])==30 and len(second['items'])==1
    assert {x['id'] for x in first['items']}.isdisjoint({x['id'] for x in second['items']})
    assert first['items'][0]['source_name'] and first['items'][0]['release_title']
    db.audit('task','入库校验完成',job['id'])
    result=household.get('/api/jobs/'+str(job['id']));assert result.status_code==200,result.text
    data=result.json()
    assert data['candidate']['title']=='Episode 31' and data['emby_id']=='102'
    assert data['files']==[{'name':'Episode.mkv','size':100}] and data['history'][0]['message']=='入库校验完成'
    assert 'unexposed' not in result.text and 'private' not in result.text

def test_readd_request_while_cancellation_is_pending(household):
    db.save_setting('request_dispatch',{'mode':'auto'})
    ident={'media_type':'tv','season':1,'episode':3}
    first=household.post('/api/lite/requests',json=body(**ident)).json()
    assert household.post('/api/lite/requests/'+first['key']+'/cancel').status_code==200
    assert household.post('/api/lite/requests/'+first['key']+'/archive').status_code==200
    second=household.post('/api/lite/requests',json=body(**ident)).json()
    assert first['job_id']!=second['job_id']
    old=workflow.claim('fixture')
    assert str(old['id'])==first['job_id'] and old['cancel_requested']
    workflow.step(old)
    assert str(workflow.claim('fixture')['id'])==second['job_id']


def test_search_can_restore_archived_follow_and_recheck_completed_candidate(household):
    key=uuid.uuid4();site=uuid.uuid4()
    ident={'source':'tmdb','media_type':'tv','media_id':777,'season':1,'episode':7}
    result={'title':'测试剧集','identity':ident,'quality':'any',
            'candidate':{'title':'Show.S01E07.1080p','source':str(site),'id':'fixture'}}
    with db.tx() as c:
        c.execute("INSERT INTO search_results(id,secret,expires_at) VALUES(%s,%s,now()+interval '1 minute')",(key,seal(result)))
    payload={'result_id':str(key),'subscribe':True}
    first=household.post('/api/search/execute',json=payload);assert first.status_code==200,first.text
    old=first.json();sid=old['subscription_id']
    assert household.post('/api/subscriptions/'+sid+'/archive').status_code==200
    with db.tx() as c:
        c.execute("UPDATE jobs SET archived_at=now(),state='completed' WHERE id=%s",(old['id'],))
    second=household.post('/api/search/execute',json=payload);assert second.status_code==200,second.text
    assert second.json()['id']!=old['id'] and second.json()['subscription_id']==sid
    assert household.post('/api/search/execute',json=payload).json()['id']==second.json()['id']
    with db.tx() as c:
        sub=c.execute('SELECT * FROM subscriptions WHERE id=%s',(sid,)).fetchone()
        assert sub['archived_at'] is None and sub['enabled'] and sub['policy']['_selection_revision']==2


def test_readding_manual_subscription_reuses_exact_archived_scope(household):
    ids=[str(uuid.uuid4()) for _ in range(3)]
    ident={'source':'tmdb','media_type':'tv','media_id':778,'season':2}
    payload={'title':'测试剧集','identity':ident,'policy':{'start_episode':7},'enabled':False,'interval_seconds':21600}
    assert household.put('/api/subscriptions/'+ids[0],json=payload).json()['state']=='created'
    assert household.post('/api/subscriptions/'+ids[0]+'/archive').status_code==200
    second=household.put('/api/subscriptions/'+ids[1],json=payload)
    assert second.json()['id']==ids[0] and second.json()['state']=='restored'
    assert household.post('/api/subscriptions/'+ids[0]+'/check').status_code==200
    assert household.put('/api/subscriptions/'+ids[2],json=payload).json()['state']=='existing'


def test_dian_budget_form_updates_without_reauthorizing(household):
    cid=uuid.uuid4()
    with db.tx() as c:c.execute("INSERT INTO connectors(id,kind,name,secret,config) VALUES(%s,'dianying','测试癫影',%s,%s)",(cid,seal({'cookie':'private'}),Jsonb({'poll_seconds':1800})))
    path=f'/api/connectors/{cid}/dian-budget'
    values={'allow_unlock':True,'daily_unlocks':0,'daily_points':1000000000,'max_unlock_points':1000}
    assert household.put(path,json=values).status_code==200
    budget=household.get(path).json()
    assert {k:budget[k] for k in values}==values
    assert household.put(path,json=values|{'daily_unlocks':-1}).status_code==422
    with db.tx() as c:
        saved=c.execute('SELECT config,secret FROM connectors WHERE id=%s',(cid,)).fetchone()
        assert saved['config']['poll_seconds']==1800 and standalone.unseal(saved['secret'])['cookie']=='private'

def test_torrent_share_limit_only_updates_owned_task_when_action_is_stop(household,monkeypatch):
    from orchestrator import operations
    from test_sources_and_retention import source
    cid=source('qbittorrent')
    job=workflow.create_job('fixture',{'source':'tmdb','media_type':'movie','media_id':990})
    torrent={'hash':'a'*40,'tags':'jw-'+str(job['id']),'seeding_time_limit':60,'inactive_seeding_time_limit':-2}
    writes=[];preference={'max_ratio_act':1}
    class Downloader:
        def api(self,method,path,**kwargs):
            if path=='torrents/info':return httpx.Response(200,json=[torrent])
            if path=='app/preferences':return httpx.Response(200,json=preference)
            writes.append((path,kwargs['data']))
    monkeypatch.setattr(operations,'adapter',lambda *_:Downloader())
    path=f"/api/downloads/{cid}/{torrent['hash']}/ratio"
    assert household.post(path,json={'ratio_limit':1.25}).status_code==409 and not writes
    with db.tx() as c:c.execute("UPDATE operation_leases SET expires_at=now()-interval '1 second' WHERE key=%s",('action:download:'+path.rsplit('/',1)[0],))
    preference['max_ratio_act']=0
    assert household.post(path,json={'ratio_limit':1.25}).status_code==200
    assert writes==[('torrents/setShareLimits',{'hashes':torrent['hash'],'ratioLimit':1.25,'seedingTimeLimit':60,'inactiveSeedingTimeLimit':-2})]

def test_scan_estimate_uses_persisted_utc_backoff_and_shanghai_window(household,monkeypatch):
    from datetime import datetime,timezone
    from orchestrator import scan_schedule
    from test_sources_and_retention import source
    cid=source('openlist',root='/drive')
    now=datetime(2026,12,15,0,0,tzinfo=timezone.utc)
    monkeypatch.setattr(scan_schedule.time,'time',lambda:now.timestamp())
    db.save_setting('system',{'paused':False})
    db.save_setting('automation',{'scan_window_start':9,'scan_window_end':16,'scan_spacing_seconds':60,'scan_pages_per_hour':1})
    db.save_setting('scan_account_budget',{str(cid):{'turns':[int(now.timestamp())-5],'next':int(now.timestamp())+30}})
    with db.tx() as c:
        c.execute('UPDATE connectors SET next_allowed=%s WHERE id=%s',(now,cid))
        c.execute("INSERT INTO index_cursors(connector_id,path,next_run) VALUES(%s,'/drive',%s)",(cid,now))
    response=household.get('/api/resources/scan-settings');assert response.status_code==200,response.text
    value=response.json()
    assert value['now']==int(now.timestamp()*1000) and value['timezone']=='Asia/Shanghai'
    assert value['items'][0]['next_at']==int(now.timestamp()*1000)+3600000
    db.save_setting('system',{'paused':True})
    item=household.get('/api/resources/scan-settings').json()['items'][0]
    assert item['state']=='paused' and item['next_at'] is None


def test_no_external_control_or_message_routes(household):
    from orchestrator.api import app
    routes = [r.path for r in app.routes]
    assert not any(x in p for p in routes for x in ('/sync/', '/notifications', '/miniapp', '/bot/'))
    assert household.get('/api/lite/me').json()['role'] == 'admin'


def test_lookup_uses_configured_canonical_source_and_media_identity_survives_light_scrape(household,monkeypatch):
    from orchestrator import artwork,catalog,media
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'tvdb','TVDB',true,'{}')",(uuid.uuid4(),))
    calls=[]
    def lookup(title,kind,source):
        calls.append((title,kind,source))
        return {'source':source,'items':[{'id':123,'source':source,'name':'示例'}]}
    monkeypatch.setattr(catalog,'search',lookup)
    assert household.get('/api/lite/metadata-search?q=example&kind=tv').json()['source']=='tvdb'
    assert calls==[('example','tv','tvdb')]
    db.save_setting('automation',{'media_artwork':False,'rich_metadata':False,'people_images':False})
    identity={'source':'tvdb','media_type':'movie','media_id':123}
    details={'_title':'Example','overview':'Private test plot','credits':{'cast':[{'id':1,'name':'Example Actor'}]}}
    monkeypatch.setattr(artwork,'fetch',lambda *_:pytest.fail('artwork disabled'))
    assert not artwork.prepare(details,identity).is_dir()
    nfo=media.nfo(details,identity,rich=False,covers=False)
    assert b'<uniqueid type="tvdb" default="true">123</uniqueid>' in nfo
    assert not any(tag in nfo for tag in (b'<plot',b'<actor',b'<thumb',b'<fanart'))


def test_household_video_lookup_can_resolve_auxiliary_results(household,monkeypatch):
    from orchestrator import catalog
    client,_=member_client(household,'metadata-viewer')
    monkeypatch.setattr(catalog,'search',lambda q,kind,source:{'source':source,'items':[{'id':12,'name':'Example','canonical':False}]})
    monkeypatch.setattr(catalog,'resolve_aux',lambda source,mid,kind:{'source':'tmdb','items':[{'id':42,'metadata_links':{source:str(mid)}}]})
    configs=client.get('/api/lite/metadata-sources').json()['items']
    assert {x['id'] for x in configs}=={'tmdb','tvdb','bangumi','tvmaze'}
    assert client.get('/api/lite/metadata-search?q=Example&source=bangumi&kind=tv').json()['items'][0]['canonical'] is False
    assert client.get('/api/lite/metadata-search?q=Example&source=tvmaze&kind=movie').status_code==400
    result=client.post('/api/lite/metadata-resolve',json={'source':'bangumi','kind':'tv','media_id':12})
    assert result.json()['items']==[{'id':42,'metadata_links':{'bangumi':'12'}}]


def test_manual_local_import_preserves_policy_and_is_idempotent_while_paused(household):
    source=config.ROOT/'downloads'/'sample.mp4'
    source.write_bytes(b'fixture')
    payload={'title':'Isolated movie','identity':{'source':'tmdb','media_type':'movie','media_id':123},'path':str(source)}
    first=household.post('/api/resources/import-local',json=payload)
    assert first.status_code==200
    again=household.post('/api/resources/import-local',json=payload)
    assert again.status_code==200 and again.json()['id']==first.json()['id']
    job=workflow.claim('fixture',manual_only=True)
    assert job['context']['manual_run'] and job['policy']['mode']=='local' and not job['policy']['delete_after_upload']
    assert db.setting('policy',{}).get('mode','cloud_direct')=='cloud_direct'


def test_recognized_local_resource_enters_import_without_a_downloader(household,monkeypatch):
    from orchestrator import media,recognition
    source=config.ROOT/'downloads'/'Example.mp4'
    source.write_bytes(b'fixture')
    rid=uuid.uuid4()
    identity={'source':'tmdb','media_type':'movie','media_id':123}
    with db.tx() as c:
        c.execute('INSERT INTO resources(id,asset_key,path,size,identity) VALUES(%s,%s,%s,%s,%s)',
                  (rid,media.asset_key(identity),str(source),source.stat().st_size,Jsonb(identity)))
    monkeypatch.setattr(media,'metadata',lambda *_:{'_title':'Example'})
    result=recognition.queue_resource(rid)
    assert not result.get('skipped')
    job=workflow.claim('fixture',manual_only=True)
    assert job['policy']['mode']=='local' and job['state']=='verifying' and not job['context']['manual_attached']


def test_long_tagged_metadata_id_is_not_mistaken_for_a_capture_timestamp():
    from orchestrator.naming import parse
    parsed=parse('/downloads/Example Movie (2024) [tmdbid=2065483629].mp4')
    assert parsed.get('media_id')==2065483629 and not parsed.get('manual_reason')
    assert parse('/downloads/Example Movie 2065483629.mp4').get('manual_reason')


def test_member_cannot_read_or_mutate_admin_resources(household):
    client, _ = member_client(household, 'alice')
    for path in ('connectors', 'resources', 'settings', 'audit', 'lite/users', 'lite/storage', 'system/status'):
        assert client.get('/api/' + path).status_code == 401
    assert client.put('/api/settings', json={'system': {'paused': False}}).status_code == 401


def test_submit_is_idempotent_and_payload_bound(household):
    client, _ = member_client(household, 'alice')
    data = body()
    first = client.post('/api/lite/requests', json=data)
    second = client.post('/api/lite/requests', json=data)
    assert first.status_code == second.status_code == 200
    assert first.json()['job_id'] == second.json()['job_id']
    assert second.json()['duplicate']
    assert client.post('/api/lite/requests', json=data | {'media_id': 124}).status_code == 409


def test_request_owner_and_shared_job_cancellation(household):
    a, _ = member_client(household, 'alice')
    b, _ = member_client(household, 'bob')
    ra = a.post('/api/lite/requests', json=body()).json()
    rb = b.post('/api/lite/requests', json=body()).json()
    assert ra['job_id'] == rb['job_id']
    assert b.post('/api/lite/requests/' + ra['key'] + '/cancel').status_code == 404
    assert len(b.get('/api/lite/requests').json()['items']) == 1
    assert a.post('/api/lite/requests/' + ra['key'] + '/cancel').status_code == 200
    with db.tx() as c:
        assert not c.execute('SELECT cancel_requested FROM jobs WHERE id=%s', (ra['job_id'],)).fetchone()['cancel_requested']
    b.post('/api/lite/requests/' + rb['key'] + '/cancel')
    with db.tx() as c:
        assert c.execute('SELECT cancel_requested FROM jobs WHERE id=%s', (ra['job_id'],)).fetchone()['cancel_requested']


@pytest.mark.parametrize('changes', [{'media_type': 'tv','episode':1}, {'media_type': 'movie', 'season': 1},
    {'media_type': 'tv', 'season': '3-1'}, {'media_type': 'tv', 'season': '1-3', 'episode': 2},
    {'media_type': 'tv', 'season': 1, 'episode': 2, 'episode_start': 1, 'episode_end': 3},
    {'media_type': 'tv', 'season': 1, 'episode_start': 10, 'episode_end': 3}, {'media_id': -1}])
def test_ambiguous_or_invalid_identity_is_rejected(household, changes):
    assert household.post('/api/lite/requests', json=body(**changes)).status_code in (400, 422)

def test_household_requests_deduplicate_season_scopes_and_expand_only_missing_seasons(household,monkeypatch):
    from orchestrator import media
    db.save_setting('request_dispatch',{'mode':'manual'})
    member,_=member_client(household,'season-viewer')
    common={'media_type':'tv','title':'Season fixture'}
    everything=member.post('/api/lite/requests',json=body(**common))
    one=member.post('/api/lite/requests',json=body(**common,season='1-1'))
    same=household.post('/api/lite/requests',json=body(**common,season=1))
    specific=household.post('/api/lite/discovery/request',json=body(**common,season='2–3'))
    assert all(r.status_code==200 for r in (everything,one,same,specific))
    assert one.json()['job_id']==same.json()['job_id']
    assert len({r.json()['job_id'] for r in (everything,one,specific)})==3
    monkeypatch.setattr(workflow.db,'connectors',lambda kind:[{}] if kind=='emby' else [])
    monkeypatch.setattr(workflow,'adapter',lambda row:type('Emby',(),{'find':lambda self,identity:[]})())
    monkeypatch.setattr(media,'metadata',lambda identity,title:{'status':'Ended','_seasons':[
        {'season_number':i,'episodes':[{'episode_number':1,'air_date':'2020-01-01'}]} for i in range(1,5)]})
    job=workflow.claim('test-season')
    assert str(job['id'])==specific.json()['job_id']
    workflow.step(job)
    with db.tx() as c:
        children=c.execute("SELECT identity FROM jobs WHERE identity ? 'episode' ORDER BY identity->>'season'").fetchall()
    assert [(row['identity']['season'],row['identity']['episode']) for row in children]==[(2,1),(3,1)]
    assert not any('season_start' in row['identity'] for row in children)

def test_search_range_keeps_exact_candidate_season_in_execution_receipt(household,monkeypatch):
    from orchestrator import media,sources
    from orchestrator.security import unseal
    connector=str(uuid.uuid4())
    monkeypatch.setattr(media,'search_metadata',lambda identity,title:{'seasons':[{'season_number':i} for i in range(1,6)]})
    monkeypatch.setattr(sources,'catalog',lambda:{connector:{'id':connector,'name':'Test','kind':'mteam','config':{},'enabled':True}})
    def collect(identity,title,titles,policy,*,force_api,browse_only,season_numbers):
        assert season_numbers==[2,3,4]
        return [{'id':str(i),'source':connector,'title':f'Season Fixture S{i:02}E01','size':100,'seeders':3}
                for i in range(1,6)]
    monkeypatch.setattr(sources,'collect',collect)
    r=household.post('/api/search/resources',json={'title':'Season Fixture','identity':{
        'source':'tmdb','media_type':'tv','media_id':123,'season':'2-4'}})
    assert r.status_code==200,r.text
    assert [item['season'] for item in r.json()['items']]==[2,3,4]
    with db.tx() as c:
        data=unseal(c.execute('SELECT secret FROM search_results WHERE id=%s',(r.json()['items'][1]['id'],)).fetchone()['secret'])
    assert data['identity']=={'media_type':'tv','source':'tmdb','media_id':123,'season':3,'episode':1}


def test_quota_is_transactional_under_parallel_submit(household):
    db.save_setting('system', {'user_active_quota': 1})
    def create(n):
        try:
            standalone.create_request(standalone.Require(**body(media_id=100+n)), 'parallel')
            return True
        except Exception:
            return False
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(create, range(4))) == 1


def test_local_outbox_survives_worker_restart(household):
    r = household.post('/api/lite/requests', json=body()).json()
    with db.tx() as c:
        job = c.execute('SELECT * FROM jobs WHERE id=%s', (r['job_id'],)).fetchone()
        workflow.emit(c, job, 'downloading', 20, '下载中')
        workflow.emit(c, job, 'completed', 100, '已核验入库')
    db.close()
    while tracking.dispatch_one():
        pass
    assert household.get('/api/lite/requests').json()['items'][0]['status'] == 'completed'
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM outbox WHERE sent_at IS NULL').fetchone()['n'] == 0


def test_family_sees_share_retry(household,monkeypatch):
    from orchestrator.adapters import Deferred
    client,_=member_client(household,'alice')
    result=client.post('/api/lite/requests',json=body()).json()
    def wait_for_share(job):
        raise Deferred(workflow.WAITING_VERIFIED_SHARE,retry_after=900)
    monkeypatch.setattr(workflow,'step',wait_for_share)
    assert workflow.work_once('retry-test')
    while tracking.dispatch_one():pass
    with db.tx() as c:
        run_at=c.execute('SELECT next_run FROM jobs WHERE id=%s',(result['job_id'],)).fetchone()['next_run']
    item=client.get('/api/lite/requests').json()['items'][0]
    assert item['job_id']==result['job_id'] and item['awaiting_share'] and 'last_error' not in item
    assert datetime.fromisoformat(item['next_review_at'])==run_at and not item['review_in_progress']
    recent=client.get('/api/lite/household').json()['requests'][0]
    assert recent['awaiting_share'] and recent['status']=='accepted' and recent['next_review_at']==item['next_review_at']
    other,_=member_client(household,'other-viewer')
    assert other.get('/api/lite/requests').json()['items']==[]
    with db.tx() as c:
        c.execute("UPDATE jobs SET lease_until=now()+interval '1 minute' WHERE id=%s",(result['job_id'],))
    assert client.get('/api/lite/requests').json()['items'][0]['review_in_progress']
    with db.tx() as c:
        c.execute('UPDATE jobs SET cancel_requested=true WHERE id=%s',(result['job_id'],))
    assert client.get('/api/lite/requests').json()['items'][0]['next_review_at'] is None


def test_admin_can_recheck_failed_or_waiting_request_in_place(household):
    from test_sources_and_retention import source
    client,_=member_client(household,'retry-owner')
    created=client.post('/api/lite/requests',json=body()).json()
    jid=created['job_id']
    account=source('openlist')
    endpoint='/api/jobs/'+jid+'/retry'
    assert client.post(endpoint,json={}).status_code==401
    with db.tx() as c:
        c.execute("""UPDATE jobs SET state='failed',last_error=%s,next_run=now()+interval '1 hour',
            attempt=8,context=context||%s WHERE id=%s""",(workflow.WAITING_VERIFIED_SHARE,Jsonb({'_resume_state':'searching','dian_existing_only':True,'rejected_candidates':['fixture']}),jid))
        failed=c.execute('SELECT * FROM jobs WHERE id=%s',(jid,)).fetchone()
        workflow.emit(c,failed,'failed',0,'旧失败回执')
        c.execute("UPDATE requests SET status='failed' WHERE job_id=%s",(jid,))
        c.execute("INSERT INTO playback_leases(viewer,item_id,connector_id,expires_at) VALUES('viewer','item',%s,now()+interval '1 minute')",(account,))
    assert household.get('/api/lite/requests').json()['items'][0]['can_retry']
    assert household.post(endpoint,json={}).status_code==200
    assert '刚刚' in household.post(endpoint,json={}).json()['message']
    assert workflow.claim('during-playback') is None
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==1
        c.execute('DELETE FROM playback_leases')
    job=workflow.claim('after-playback',foreground_only=True)
    assert str(job['id'])==jid and job['attempt']==0 and job['context']['dian_existing_only']
    assert job['context']['rejected_candidates']==['fixture']
    while tracking.dispatch_one():pass
    assert client.get('/api/lite/requests').json()['items'][0]['status']=='accepted'
    assert '正在处理' in household.post(endpoint,json={}).json()['message']
    with db.tx() as c:
        c.execute("""UPDATE jobs SET lease_until=NULL,lease_owner=NULL,last_error=%s,
            context=context-'run_now_requested_at',next_run=now()+interval '1 hour' WHERE id=%s""",(workflow.WAITING_VERIFIED_SHARE,jid))
    assert household.get('/api/lite/requests').json()['items'][0]['can_retry']
    assert household.post(endpoint,json={}).status_code==200
    assert workflow.claim('recheck',foreground_only=True)['context']['dian_existing_only']


def test_only_session_endpoint_confirms_expiry(household,monkeypatch):
    from fastapi import HTTPException
    client,_=member_client(household,'alice')
    forbidden=client.get('/api/overview/subscriptions')
    assert forbidden.status_code==401 and 'X-JW-Session' not in forbidden.headers
    assert client.get('/api/lite/me').status_code==200
    def temporarily_unavailable(request):
        raise HTTPException(503,'暂时无法核实')
    with monkeypatch.context() as patch:
        patch.setattr(standalone,'member',temporarily_unavailable)
        unverified=client.get('/api/lite/me')
        assert unverified.status_code==503 and 'X-JW-Session' not in unverified.headers
    assert client.post('/api/lite/logout',json={}).status_code==200
    expired=client.get('/api/lite/me')
    assert expired.status_code==401 and expired.headers['X-JW-Session']=='expired'
    assert 'no-store' in expired.headers['Cache-Control']


def test_recovery_rotates_code_and_revokes_sessions(household):
    client, code = member_client(household, 'alice')
    data = {'username': 'alice', 'recovery_code': code, 'new_password': 'new-member-password-long'}
    assert client.post('/api/lite/recover', json=data).status_code == 200
    assert client.get('/api/lite/me').status_code == 401
    assert client.post('/api/lite/recover', json=data).status_code == 400


def test_account_recovery_is_self_only_and_password_protected(household):
    member,member_code=member_client(household,'recovery-member')
    password={'password':'admin-test-long-password'}
    assert not household.get('/api/lite/account-recovery').json()['configured']
    assert household.post('/api/lite/account-recovery/view',json=password).status_code==404
    code=household.post('/api/lite/account-recovery/rotate',json=password).json()['recovery_code']
    assert code!=member_code
    assert household.post('/api/lite/account-recovery/view',json=password).json()['recovery_code']==code
    assert member.post('/api/lite/account-recovery/view',json=password).status_code==403
    own=member.post('/api/lite/account-recovery/view',json={'password':'member-long-password'})
    assert own.json()['recovery_code']==member_code and 'no-store' in own.headers['cache-control']
    assert household.post('/api/lite/recover',json={'username':'admin','recovery_code':member_code,'new_password':'another-admin-password'}).status_code==400
    answer=household.post('/api/lite/recover',json={'username':'admin','recovery_code':code,'new_password':'another-admin-password'})
    assert answer.status_code==200 and answer.json()['recovery_code']!=code
    assert household.get('/api/lite/me').status_code==401
    assert member.get('/api/lite/me').status_code==200


def test_member_password_controls_and_custom_recovery(household):
    member,previous=member_client(household,'self-service')
    password={'password':'member-long-password'}
    code='Local-Fixture-2026_AA'
    assert not member.get('/api/lite/member-password').json()['saved']
    assert member.post('/api/lite/member-password/view',json=password).status_code==404
    assert member.post('/api/lite/member-password/storage',json=password).status_code==200
    assert member.post('/api/lite/member-password/view',json=password).json()['family_password']==password['password']
    assert member.post('/api/lite/account-recovery/rotate',json=password|{'custom_code':'short'}).status_code==400
    response=member.post('/api/lite/account-recovery/rotate',json=password|{'custom_code':'PrivateTooLong1'*10})
    assert response.status_code==422 and 'PrivateTooLong' not in response.text
    assert member.post('/api/lite/account-recovery/rotate',json=password|{'custom_code':code}).json()['recovery_code']==code
    assert member.post('/api/lite/account-recovery/view',json=password).json()['recovery_code']==code
    assert member.put('/api/lite/member-password',json=password|{'new_password':code}).status_code==400
    new_password='replacement-local-password'
    update=member.put('/api/lite/member-password',json=password|{'new_password':new_password,'save_password':False})
    assert update.status_code==200 and update.json()['sign_in_again']
    assert member.get('/api/lite/me').status_code==401
    assert member.post('/api/lite/login',json={'username':'self-service','password':new_password}).status_code==200
    assert not member.get('/api/lite/member-password').json()['saved']
    assert member.post('/api/lite/recover',json={'username':'self-service','recovery_code':previous,'new_password':'not-used-password'}).status_code==400
    assert member.post('/api/lite/recover',json={'username':'self-service','recovery_code':code,'new_password':'recovered-password'}).json()['recovery_code']!=code


def test_administrator_can_set_custom_recovery_code(household):
    code='Admin-Fixture-2026_BB'
    body={'password':'admin-test-long-password','custom_code':code}
    assert household.post('/api/lite/account-recovery/rotate',json=body).json()['recovery_code']==code
    result=household.post('/api/lite/recover',json={'username':'admin','recovery_code':code,'new_password':'new-admin-fixture-password'})
    assert result.status_code==200 and result.json()['recovery_code']!=code


def test_shared_emby_recovery_resets_native_password_and_rotates_key(household,monkeypatch):
    from orchestrator import household_access,lite_emby
    from test_sources_and_retention import source
    from orchestrator.api import app
    from fastapi import HTTPException
    cid=source('emby',url='http://emby:8096')
    connector=db.connectors('emby')[0]
    user={'Id':'shared-user','Name':'shared','Policy':{'IsAdministrator':False,'IsDisabled':False,'SimultaneousStreamLimit':2},'HasPassword':True}
    credentials={'password':'old-emby-password'}
    def authenticate(name,password):
        if name!=user['Name'] or password!=credentials['password']:raise HTTPException(401,'invalid')
        return connector,user
    class Native:
        def __init__(self,*a):pass
        def api(self,method,path,**kwargs):
            if method=='GET':return httpx.Response(200,json=user)
            if path.endswith('/Policy'):user['Policy']=kwargs['json']
            elif path.endswith('/Password'):
                assert user['Policy']['IsDisabled']
                credentials['password']='' if kwargs['json'].get('ResetPassword') else kwargs['json']['NewPw']
            else:raise AssertionError(path)
            return httpx.Response(204)
    monkeypatch.setattr(household_access,'authenticate',authenticate)
    monkeypatch.setattr(lite_emby,'HouseholdEmby',Native)
    client=TestClient(app);client.headers['X-JW-Intent']='admin'
    assert client.post('/api/lite/login',json={'username':'shared','password':credentials['password']}).status_code==200
    code='Shared-Fixture-2026_CC'
    assert client.post('/api/lite/account-recovery/rotate',json=credentials|{'custom_code':code}).json()['recovery_code']==code
    assert client.post('/api/lite/account-recovery/view',json=credentials).json()['recovery_code']==code
    result=client.post('/api/lite/recover',json={'username':'shared','recovery_code':code,'new_password':'new-emby-password'})
    assert result.status_code==200 and result.json()['recovery_code']!=code
    assert credentials['password']=='new-emby-password' and not user['Policy']['IsDisabled'] and user['Policy']['SimultaneousStreamLimit']==2
    assert client.get('/api/lite/me').status_code==401
    assert client.post('/api/lite/login',json={'username':'shared','password':'new-emby-password'}).status_code==200
    assert client.post('/api/lite/recover',json={'username':'shared','recovery_code':code,'new_password':'unused-password'}).status_code==400


def test_subtitle_only_native_tracks_restore_verified_video_and_sidecar():
    from orchestrator import emby_streams
    native=[{'Type':'Subtitle','Codec':'ass','Index':0,'IsExternal':True}]
    verified=[{'Type':'Video','Codec':'h264','Index':0},{'Type':'Audio','Codec':'dts','Index':1}]
    tracks,aliases=emby_streams.complete_tracks(native,verified)
    assert [track['Type'] for track in tracks]==['Video','Audio','Subtitle']
    assert tracks[-1]['Index']==2 and aliases=={2:0} and native[0]['Index']==0
    value={'Chapters':[{'Name':'one'}],'MediaSources':[{'Chapters':[{}],'MediaStreams':tracks}],'Items':[{'Chapters':[]}]}
    emby_streams.hide_chapters(value)
    assert 'Chapters' not in value and 'Chapters' not in value['MediaSources'][0] and 'Chapters' not in value['Items'][0]
    assert value['MediaSources'][0]['MediaStreams']==tracks


def test_csrf_and_untrusted_origin_are_rejected(household):
    household.headers.pop('X-JW-Intent')
    assert household.post('/api/lite/requests', json=body()).status_code == 403
    household.headers['X-JW-Intent'] = 'admin'
    assert household.post('/api/lite/requests', json=body(), headers={'Origin': 'https://attacker.invalid'}).status_code == 403


def test_member_login_rate_limit(household):
    client, _ = member_client(household, 'alice')
    for _ in range(10):
        client.post('/api/lite/login', json={'username': 'alice', 'password': 'wrong'})
    assert client.post('/api/lite/login', json={'username': 'alice', 'password': 'wrong'}).status_code == 429


def test_standalone_playback_auth_and_version_membership(household, monkeypatch):
    from orchestrator import lite_emby
    row = {'id': uuid.uuid4(), 'kind': 'emby', 'config': {'url': 'http://emby:8096'}}
    db.save_setting('gateway_secret',seal({'token':'test-artwork-key'*3}))
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'emby','native',true,'{}')", (row['id'],))
    monkeypatch.setattr(lite_emby, 'connection', lambda: row)
    real_client = httpx.AsyncClient
    revoked = False
    similar_paths=[f'/{kind}/subject/Similar' for kind in ('Items','Shows','Movies','Trailers')]
    def upstream(req):
        nonlocal revoked
        if req.url.path == '/System/Info/Public':
            return httpx.Response(200, json={'ServerName': 'Fixture Emby'})
        if req.url.path == '/System/Ping':
            return httpx.Response(200, text='Emby Server')
        if req.url.path == '/Users/AuthenticateByName':
            return httpx.Response(200, json={'AccessToken': 'good', 'User': {'Id': 'u1'}})
        if req.url.path in ('/Items/item/Images/Primary','/Items/item/Images/Primary/0') and req.url.params.get('tag')=='native-tag':
            return httpx.Response(200,headers={'Content-Type':'image/jpeg'},content=b'image-fixture')
        if req.url.path=='/Items/item/Images/Thumb' and req.url.params.get('tag')=='native-horizontal':
            return httpx.Response(200,headers={'Content-Type':'image/jpeg'},content=b'landscape-fixture')
        if revoked or req.headers.get('x-emby-token') != 'good':
            return httpx.Response(401)
        if req.url.path == '/Users/u1':
            return httpx.Response(200, json={'Id': 'u1', 'Policy': {}})
        if req.url.path=='/Users/u1/Items':
            return httpx.Response(200,json={'Items':[{'Id':'item','Type':'Movie','ImageTags':{'Primary':'native-tag','Thumb':'native-horizontal'}}]})
        if req.url.path in [*similar_paths,'/Movies/Recommendations']:
            assert req.url.params.get_list('UserId')==['u1']
            items={'Items':[{'Id':'item','Type':'Movie','ImageTags':{'Primary':'native-tag'}}]}
            return httpx.Response(200,json=[items] if req.url.path=='/Movies/Recommendations' else items)
        if req.url.path == '/Sessions/Logout':
            revoked = True
            return httpx.Response(204)
        assert req.url.path == '/Users/u1/Items/item'
        return httpx.Response(200, json={'Id': 'item', 'MediaSources': [{'Id': 'version1'}]})
    monkeypatch.setattr(lite_emby.httpx, 'AsyncClient', lambda **kw: real_client(transport=httpx.MockTransport(upstream)))
    db.save_setting('playback_lines', [{'key': 'sichuan', 'enabled': True, 'mode': 'auto'}])
    app_path = '/emby/line/sichuan/emby'
    from orchestrator import library_art
    db.save_setting('library_catalog_live',[{'id':'public-cover','paths':['/media/jianwei/catalog/japanese_animation']}])
    cover=library_art.cover('japanese_animation',portrait=True)
    assert household.get(app_path+'/Items/public-cover/Images/Primary').content==cover.read_bytes()
    assert household.get(app_path+'/Items/public-cover/Images').status_code==401
    assert household.get(app_path+'/System/Info/Public').json()['ServerName'] == 'Fixture Emby'
    assert household.get(app_path+'/Users/Public').json() == []
    assert household.get(app_path+'/System/Ping').text == 'Emby Server'
    assert household.post(app_path+'/System/Ping').status_code == 200
    assert household.get(app_path+'/System/Info').status_code == 401
    assert household.get(app_path+'/Users/Me').status_code == 401
    assert household.get('/emby/line/unknown/emby/System/Ping').status_code == 404
    assert household.get('/emby/Videos/item/stream').status_code == 401
    assert household.get('/emby/Videos/item/stream?api_key=bad').status_code == 401
    assert household.get('/emby/Users/Me', headers={'X-Emby-Token': 'good'}).status_code == 401
    login = household.post(app_path+'/Users/AuthenticateByName', json={'Username': 'user', 'Pw': 'fixture'})
    assert login.status_code == 200 and login.headers['Cache-Control'] == 'private, no-store'
    assert household.get(app_path+'/Users/Me', headers={'X-Emby-Token': 'good'}).json()['Id'] == 'u1'
    assert household.get('/emby/Users/Me', headers={'X-Emby-Token': 'good'}).json()['Id'] == 'u1'
    assert household.get('/emby/Users/Me?api_key=bad', headers={'X-Emby-Token': 'good'}).status_code == 401
    movie=household.get(app_path+'/Users/u1/Items',headers={'X-Emby-Token':'good'}).json()['Items'][0]
    tags=movie['ImageTags']
    grant={'tag':tags['Primary']}
    landscape={'tag':movie['BackdropImageTags'][0]}
    assert household.get(app_path+'/Items/item/Images/Backdrop/0',params=landscape).content==b'landscape-fixture'
    assert household.get(app_path+'/Items/other/Images/Backdrop/0',params=landscape).status_code==401
    assert household.get(app_path+'/Items/item/Images/Primary',params=grant).content==b'image-fixture'
    assert household.get(app_path+'/Items/other/Images/Primary',params=grant).status_code==401
    assert household.get(app_path+'/Items/item/Images/Backdrop',params=grant).status_code==401
    assert household.get(app_path+'/Items/item/Images/Primary').status_code==401
    similar=[]
    for path in similar_paths:
        assert household.get(app_path+path).status_code==401
        assert household.get(app_path+path+'?userId=other',headers={'X-Emby-Token':'good'}).status_code==403
        similar.extend(household.get(app_path+path,headers={'X-Emby-Token':'good'}).json()['Items'])
    recommended=household.get(app_path+'/Movies/Recommendations',headers={'X-Emby-Token':'good'}).json()[0]['Items']
    for item in [*similar,*recommended]:
        poster={'tag':item['ImageTags']['Primary']}
        assert household.get(app_path+'/Items/item/Images/Primary',params=poster).content==b'image-fixture'
        assert household.get(app_path+'/Items/item/Images/Primary/0',params=poster).content==b'image-fixture'
        assert household.get(app_path+'/Items/subject/Images/Primary',params=poster).status_code==401
    assert household.get('/api/playback/startup').json()['similar_items_enabled'] is True
    assert household.put('/api/playback/similar-items',json={'enabled':False}).status_code==200
    assert household.get('/api/playback/startup').json()['similar_items_enabled'] is False
    for path in [*similar_paths,'/Users/u1/Items/subject/Similar/']:
        assert household.get(app_path+path).status_code==401
        empty=household.get(app_path+path,headers={'X-Emby-Token':'good'})
        assert empty.status_code==200 and empty.json()=={'Items':[],'TotalRecordCount':0,'StartIndex':0}
        assert empty.headers['cache-control']=='private, no-store'
    assert household.get(app_path+'/Users/other/Items/subject/Similar',headers={'X-Emby-Token':'good'}).status_code==403
    assert household.get(app_path+'/Movies/Recommendations',headers={'X-Emby-Token':'good'}).json()[0]['Items']==recommended
    assert household.get(app_path+'/Items/item/Images/Primary',params=grant).content==b'image-fixture'
    assert household.put('/api/playback/similar-items',json={'enabled':True}).status_code==200
    assert household.get(app_path+'/Users/u1/Items/subject/Similar',headers={'X-Emby-Token':'good'}).json()['Items']==similar[:1]
    assert household.get('/emby/Videos/item/stream?api_key=good&MediaSourceId=other').status_code == 403
    assert household.get('/emby/Videos/item/stream?api_key=good&MediaSourceId=version1').status_code == 409
    assert household.post('/emby/Sessions/Logout', headers={'X-Emby-Token': 'good'}).status_code == 204
    assert household.get('/emby/Users/Me', headers={'X-Emby-Token': 'good'}).status_code == 401
    assert household.get(app_path+'/Items/item/Images/Primary',params=grant).status_code==401
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM emby_playback_sessions WHERE connector_id=%s', (row['id'],)).fetchone()


def test_released_source_preserves_unavailable_authorization_error():
    from orchestrator.adapters import CloudAuthorizationExpired
    assert '授权' in CloudAuthorizationExpired().safe_message or '登录' in CloudAuthorizationExpired().safe_message

def test_named_playback_advertises_authorized_original_and_never_the_private_strm(household,monkeypatch):
    import asyncio,threading
    from urllib.parse import urlsplit
    from orchestrator import lite_emby, gateway
    monkeypatch.setattr(lite_emby,'_last_detail_warm',-100.)
    from test_sources_and_retention import source
    emby_id=source('emby',url='http://emby:8096')
    cloud_id=source('openlist',root='/drive')
    db.save_setting('playback_lines',[{'key':'phone','enabled':True,'mode':'auto'}])
    original={'Id':'media1','Path':'http://lite:8080/media/internal/source/secret.mkv?sig=private-secret','Container':'mkv','TranscodingUrl':'/hls','ProbePath':'internal'}
    rid=uuid.uuid4()
    from orchestrator import emby_streams
    track={'Type':'Video','Codec':'hevc','Index':0,'Width':3840,'Path':'/private/name.mkv'}
    recorded=emby_streams.verified_probe(original|{'Size':128,'MediaStreams':[track]}, {'size':128,'provider_hash':'hash'})
    with db.tx() as c:
        c.execute("INSERT INTO resources(id,path,connector_id,size,asset_key,emby_item_id,emby_source_id,verified_at,provider_hash,labels) VALUES(%s,'/drive/play.mkv',%s,128,'episode','77','media1',now(),'hash',%s)",
                  (rid,cloud_id,Jsonb({'playback_tracks':recorded})))
    real_client=httpx.AsyncClient
    warm_started=threading.Event();wait_for_warm=False
    concurrent_item=threading.Event();require_parallel=False
    async def native(req):
        path=req.url.path
        if path=='/Users/AuthenticateByName':return httpx.Response(200,json={'AccessToken':'fake-emby-token','User':{'Id':'tester'}})
        assert req.headers['X-Emby-Token']=='fake-emby-token'
        if path=='/Users/tester':
            if require_parallel:assert await asyncio.to_thread(concurrent_item.wait,2)
            return httpx.Response(200,json={'Id':'tester','Policy':{}})
        if path=='/Items/77/PlaybackInfo':
            if wait_for_warm:assert await asyncio.to_thread(warm_started.wait,2)
            return httpx.Response(200,json={'MediaSources':[original]})
        if path=='/Users/tester/Items/77':
            if require_parallel:concurrent_item.set()
            return httpx.Response(200,json={'Id':'77','Type':'Episode','Path':original['Path'],'MediaSources':[original],
                                            'UserData':{'PlaybackPositionTicks':2400000000}})
        if path=='/Users/tester/Items/Resume':
            assert req.url.params.get('Recursive')=='true' and req.url.params.get('EnableUserData') in ('false','true')
            assert req.url.params.get('MediaTypes') in ('Video,Audio','Audio')
            rows=[{'Id':'77','UserData':{'PlaybackPositionTicks':2400000000}}] if req.url.params['EnableUserData']=='true' else [{'Id':'77'}]
            return httpx.Response(200,json={'Items':rows})
        raise AssertionError(path)
    monkeypatch.setattr(lite_emby.httpx,'AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(native)))
    calls=[]
    def choose(*args,**kw):
        calls.append(kw|{'ua':args[1],'viewer':args[3] if len(args)>3 else kw['viewer']})
        if kw.get('warming'):warm_started.set()
        if kw.get('method','GET')=='GET' and kw['enforce']:
            return {'mode':'redirect','url':'https://media.example/original.mkv'}
        return {'mode':'metadata','size':128,'content_type':'video/x-matroska'}
    monkeypatch.setattr(gateway,'choose',choose)
    prefix='/emby/line/phone/emby'
    login=household.post(prefix+'/Users/AuthenticateByName',json={'Username':'sample','Pw':'sample'})
    assert login.status_code==200
    headers={'X-Emby-Token':login.json()['AccessToken'],'User-Agent':'Fixture-Metadata/1'}
    result=household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=headers)
    assert result.status_code==200 and 'fake-emby-token' not in result.text and 'private-secret' not in result.text
    media=result.json()['MediaSources'][0]
    assert media['SupportsDirectPlay'] and not media['SupportsTranscoding']
    assert media['MediaStreams']==[{'Type':'Video','Codec':'hevc','Index':0,'Width':3840}]
    assert not calls
    url=urlsplit(media['Path'])
    assert url.path=='/emby/line/phone/Videos/77/stream'
    direct_url=urlsplit(media['DirectStreamUrl'])
    assert direct_url.path=='/Videos/77/stream' and direct_url.query!=url.query
    assert household.head(prefix+media['DirectStreamUrl']).headers['content-length']=='128'
    assert household.head('/emby'+media['DirectStreamUrl']).headers['content-length']=='128'
    assert household.head('/emby'+media['DirectStreamUrl'].replace('/77/','/78/')).status_code==403
    assert household.head('/emby'+media['DirectStreamUrl'],headers={'X-Emby-Token':'other'}).status_code==403
    assert household.head('/emby'+media['DirectStreamUrl'].replace('media1','other')).status_code==403
    assert household.head(prefix+media['Path']).headers['content-length']=='128'
    assert household.head(prefix+media['Path'].replace('testserver','invalid.example')).status_code==403
    assert household.head(prefix+media['Path'].replace('/line/phone/','/line/other/')).status_code==403
    count=len(calls)
    assert household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=headers).status_code==200
    assert len(calls)==count
    require_parallel=True
    playback=household.get(media['Path'],headers={'User-Agent':'Fixture-Video/2'},follow_redirects=False)
    require_parallel=False
    assert playback.status_code==302 and calls[-1]['ua']=='Fixture-Video/2' and calls[-1]['enforce']
    count=len(calls)
    assert household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':False},headers=headers).status_code==200
    assert household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True,'MediaSourceId':'wrong-version'},headers=headers).status_code==200
    assert len(calls)==count
    wait_for_warm=True
    assert household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=headers).status_code==200
    wait_for_warm=False
    assert len(calls)==count+1
    assert calls[-1]['ua']=='Fixture-Video/2' and not calls[-1]['enforce'] and calls[-1]['media_source_id']=='media1'
    count=len(calls)
    assert household.post('/emby/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=headers).status_code==200
    assert len(calls)==count+1 and calls[-1]['ua']=='Fixture-Video/2' and not calls[-1]['enforce']
    count=len(calls)
    secondary_headers=headers|{'Host':'another-playback-entry.example'}
    secondary=household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=secondary_headers)
    assert secondary.status_code==200 and len(calls)==count
    alias_path=secondary.json()['MediaSources'][0]['Path']
    assert household.get(alias_path,headers={'User-Agent':'Fixture-Proxy-Video/3'},follow_redirects=False).status_code==302
    assert household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=secondary_headers).status_code==200
    assert calls[-1]['ua']=='Fixture-Proxy-Video/3' and not calls[-1]['enforce']
    assert household.post(prefix+'/Items/77/PlaybackInfo',json={'IsPlayback':True},headers=headers).status_code==200
    assert calls[-1]['ua']=='Fixture-Video/2' and not calls[-1]['enforce']
    with db.tx() as c:
        c.execute("""INSERT INTO playback_leases(viewer,item_id,connector_id,expires_at)
                     VALUES(%s,'76',%s,now()+interval '2 minutes')""",(calls[-1]['viewer'],cloud_id))
    count=len(calls)
    assert household.get(prefix+'/Users/tester/Items/77',headers=headers).status_code==200
    assert len(calls)==count
    with db.tx() as c:c.execute("DELETE FROM playback_leases WHERE item_id='76'")
    count=len(calls)
    item=household.get(prefix+'/Users/tester/Items/77',headers=headers).json()
    assert len(calls)==count+1 and calls[-1]['route_mode']=='direct' and not calls[-1]['enforce']
    household.get(prefix+'/Users/tester/Items/77',headers=headers)
    assert len(calls)==count+1
    alias=household.get('/emby/Items/77',headers=headers)
    assert len(calls)==count+1
    assert alias.json()['UserData']==item['UserData'] and 'no-store' in alias.headers['Cache-Control']
    assert household.get('/emby/Items/77?UserId=someone-else',headers=headers).status_code==403
    for read in ('/Items/Resume','/Users/tester/Items/Resume'):
        resume=household.get(prefix+read,headers=headers)
        assert resume.json()['Items'][0]['UserData']==item['UserData']
        assert 'UserData' not in household.get(prefix+read+'?EnableUserData=false&MediaTypes=Audio',headers=headers).json()['Items'][0]
    assert not item['Path'] and item['MediaSources'][0]['Path'].startswith('http://testserver/emby/line/phone/')
    assert item['MediaSources'][0]['MediaStreams']==media['MediaStreams']
    assert household.head(media['Path']).headers['content-length']=='128'
    assert not calls[-1]['enforce'] and calls[-1]['media_source_id']=='media1'
    assert household.head(media['Path'].replace('media1','other')).status_code==403
    assert household.head(media['Path'].replace('/line/phone','')).status_code==403
    db.save_setting('playback_lines',[{'key':'phone','enabled':True,'mode':'direct'},{'key':'other','enabled':True,'mode':'proxy'}])
    assert household.get('/emby'+media['DirectStreamUrl'],follow_redirects=False).status_code==302
    assert calls[-1]['route_mode']=='direct'
    assert household.head('/emby/line/other'+media['DirectStreamUrl']).status_code==403
    assert household.head(prefix+'/Videos/77/original.mkv?mediaSourceId=media1',headers=headers).status_code==200
    with db.tx() as c:c.execute("UPDATE resources SET provider_hash='changed' WHERE id=%s",(rid,))
    assert not household.get(prefix+'/Users/tester/Items/77',headers=headers).json()['MediaSources'][0].get('MediaStreams')
    with db.tx() as c:c.execute('DELETE FROM emby_playback_sessions WHERE connector_id=%s',(emby_id,))
    assert household.head(media['Path']).status_code==401


def test_new_unprobed_cloud_video_plays_without_an_older_item(household,monkeypatch):
    from orchestrator import lite_emby,gateway
    from test_sources_and_retention import source

    source('emby',url='http://emby:8096')
    cloud=source('openlist',root='/drive')
    db.save_setting('playback_lines',[{'key':'first','enabled':True,'mode':'direct'}])
    db.save_setting('playback_startup',{'warm_links':True})
    with db.tx() as c:
        c.execute("""INSERT INTO resources(id,path,connector_id,size,asset_key,emby_item_id,emby_source_id,verified_at)
            VALUES(%s,'/drive/new.mp4',%s,2048,'new','81','new-source',now())""",(uuid.uuid4(),cloud))
    original={'Id':'new-source','Path':'http://lite:8080/media/internal/source/new?sig=private',
              'Container':'strm','Size':28,'MediaStreams':[]}
    real_client=httpx.AsyncClient
    upstream_gone=False
    def native(req):
        path=req.url.path
        if path=='/Users/AuthenticateByName':return httpx.Response(200,json={'AccessToken':'cold-token','User':{'Id':'cold-user'}})
        if path=='/Users/cold-user':return httpx.Response(200,json={'Id':'cold-user','Policy':{}})
        if path=='/Items/81/PlaybackInfo':
            if upstream_gone:return httpx.Response(500,text='Native item was removed')
            return httpx.Response(200,json={'MediaSources':[original],'PlaySessionId':'play-first'})
        if path=='/Users/cold-user/Items/81':return httpx.Response(200,json={'Id':'81','Type':'Movie','MediaSources':[original]})
        raise AssertionError(path)
    monkeypatch.setattr(lite_emby.httpx,'AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(native)))
    calls=[]
    def choose(item,ua,ip,*args,**kwargs):
        calls.append((item,ua,kwargs))
        return {'mode':'redirect','url':'https://media.example/new.mp4'}
    monkeypatch.setattr(gateway,'choose',choose)

    prefix='/emby/line/first'
    response=household.post(prefix+'/Users/AuthenticateByName',json={'Username':'cold','Pw':'cold'})
    assert response.status_code==200
    agent='Yamby/2.1.0.11 ExoPlayer/2.19.1'
    headers={'X-Emby-Token':response.json()['AccessToken'],'User-Agent':agent}
    result=household.post(prefix+'/Items/81/PlaybackInfo',json={'IsPlayback':True,'MediaSourceId':'new-source'},headers=headers)
    assert result.status_code==200 and result.json()['PlaySessionId']=='play-first'
    assert 'sig=private' not in result.text
    advertised=result.json()['MediaSources'][0]
    assert advertised['Container']=='mp4' and advertised['Size']==2048 and advertised['MediaStreams']==[]
    assert advertised['SupportsDirectPlay'] and not advertised['SupportsTranscoding']
    assert calls[0][0:2]==('81',agent) and calls[0][2]['warming'] and not calls[0][2]['enforce']
    assert all(call[0]=='81' for call in calls)
    assert household.get(advertised['Path'],headers={'User-Agent':agent},follow_redirects=False).status_code==302
    assert calls[-1][2]['enforce'] and calls[-1][2]['route_mode']=='direct'
    with db.tx() as c:
        c.execute("UPDATE resources SET labels='{\"content_changed\":true}' WHERE emby_item_id='81'")
    changed=household.post(prefix+'/Items/81/PlaybackInfo',json={'IsPlayback':False},headers=headers)
    assert changed.status_code==410
    upstream_gone=True
    stale=household.post(prefix+'/Items/81/PlaybackInfo',json={'IsPlayback':True},headers=headers)
    assert stale.status_code==410 and '媒体库撤下' in stale.json()['detail']


def test_external_subtitle_delivery_keeps_exact_item_version_and_viewer(household,monkeypatch):
    from orchestrator import lite_emby
    from test_sources_and_retention import source
    source('emby')
    db.save_setting('playback_lines',[{'key':'phone','enabled':True,'mode':'direct'},{'key':'other','enabled':True,'mode':'proxy'}])
    real_client=httpx.AsyncClient
    track={'Index':4,'Type':'Subtitle','Codec':'subrip','IsExternal':True,'IsTextSubtitleStream':True,'Path':'/media/jianwei/hidden.srt'}
    media_source={'Id':'version','Path':'http://lite:8080/media/internal/source/private','MediaStreams':[track]}
    native_path='/Videos/77/version/Subtitles/4/Stream.srt'
    sample=b'1\n00:00:00,000 --> 00:00:01,000\nFixture\n'
    def native(request):
        if request.url.path=='/Users/AuthenticateByName':return httpx.Response(200,json={'AccessToken':'test-sub-token','User':{'Id':'u'}})
        assert request.headers['X-Emby-Token']=='test-sub-token'
        if request.url.path=='/Users/u':return httpx.Response(200,json={'Id':'u','Policy':{}})
        if request.url.path in ('/Items/77/PlaybackInfo','/Users/u/Items/77'):return httpx.Response(200,json={'MediaSources':[media_source]})
        if request.url.path==native_path:return httpx.Response(200,content=sample)
        raise AssertionError(request.url.path)
    monkeypatch.setattr(lite_emby.httpx,'AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(native)))
    prefix='/emby/line/phone'
    assert household.post(prefix+'/Users/AuthenticateByName',json={'Username':'test','Pw':'fixture'}).status_code==200
    info=household.post(prefix+'/Items/77/PlaybackInfo',json={},headers={'X-Emby-Token':'test-sub-token'})
    assert info.status_code==200 and '/media/jianwei/hidden.srt' not in info.text
    projected=info.json()['MediaSources'][0]['MediaStreams'][0]
    assert projected['IsExternalUrl'] and projected['DeliveryMethod']=='External'
    assert household.get(projected['Path']).content==sample
    assert household.get('/emby'+projected['DeliveryUrl']).content==sample
    assert household.get('/emby/line/other'+projected['DeliveryUrl']).status_code==403
    assert household.get(projected['Path'].replace('/version/','/different/')).status_code==403
    assert household.get(projected['Path'].replace('/4/','/5/')).status_code==403
    assert household.get(prefix+native_path).status_code==401


def test_dianying_preserves_separate_share_password():
    from orchestrator.dian_codec import share_url
    assert share_url('提取码： A123',['https://115cdn.com/s/abcde'])=='https://115cdn.com/s/abcde?password=A123'
    assert share_url('https://115.com/s/example?receive_code=X123\n提取码：B222')=='https://115.com/s/example?receive_code=X123'
    with pytest.raises(ValueError,match='多个提取码'):
        share_url('https://115.com/s/example 提取码：A123 提取码：B222')


def test_confirmed_dead_share_ends_scan_without_transfers(household,monkeypatch):
    from orchestrator import feeds
    fid,jid=uuid.uuid4(),uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO feeds(id,name,kind,provider,secret,config,enabled,manual_requested) VALUES(%s,'dead-share','share','115','',%s,false,true)",(fid,Jsonb({'intake_job_id':str(jid)})))
    def rejected(feed):raise feeds.ShareUnavailable()
    monkeypatch.setattr(feeds,'scan',rejected)
    assert feeds.one(manual_only=True)
    with db.tx() as c:
        row=c.execute('SELECT config,manual_requested,lease_until FROM feeds WHERE id=%s',(fid,)).fetchone()
        assert row['config']['intake_scan_failure']=='unavailable'
        assert row['config']['intake_scan_complete'] and not row['manual_requested'] and row['lease_until'] is None
        assert not c.execute('SELECT 1 FROM feed_entries WHERE feed_id=%s',(fid,)).fetchone()


def test_device_budget_counts_distinct_devices_and_releases_on_stop(household):
    from fastapi import HTTPException
    from orchestrator.lite_emby import active_device
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'emby','native',true,'{}')",(cid,))
    user={'Id':'viewer','Policy':{'SimultaneousStreamLimit':1}}
    first={'device_key':'tv','device_name':'电视'}
    second={'device_key':'phone','device_name':'手机'}
    active_device(cid,user,first,'item',check=True)
    active_device(cid,user,second,'item',refresh=True)
    active_device(cid,user,first,'item')
    active_device(cid,user,first,'item')
    with pytest.raises(HTTPException) as blocked:
        active_device(cid,user,second,'item')
    assert blocked.value.status_code==429
    active_device(cid,user,first,'another-item',stop=True)
    with pytest.raises(HTTPException):
        active_device(cid,user,second,'item')
    active_device(cid,user,first,'item',stop=True)
    active_device(cid,user,second,'item')


def test_named_playback_lines_and_mteam_search_only(household):
    from fastapi import HTTPException
    from orchestrator.adapters import MTeam,UpstreamError
    from orchestrator.playback_lines import match
    path='/api/playback/lines/home-direct'
    assert household.put(path,json={'key':'home-direct','name':'直连','mode':'direct'}).status_code==200
    row,tail,prefix=match('line/home-direct/Videos/item/stream')
    assert (row['mode'],tail,prefix)==('direct','Videos/item/stream','/emby/line/home-direct/')
    assert household.delete(path).status_code==200
    with pytest.raises(HTTPException) as missing:
        match('line/home-direct/Videos/item/stream')
    assert missing.value.status_code==404
    connector={'id':uuid.uuid4(),'kind':'mteam','config':{'url':'https://api.m-team.cc','search_only':True},'secret':''}
    with pytest.raises(UpstreamError,match='仅用于检索'):
        MTeam(connector).torrent({'id':'never-requested'})


def test_playback_regions_routes_unknown_and_unselected_ip_through_relay(household,monkeypatch):
    import ipaddress
    from orchestrator import playback_regions as regions
    folder=config.ROOT/'geo'
    folder.mkdir()
    def record(address,province):
        packed=ipaddress.ip_address(address).packed
        return packed+packed+bytes((regions.PROVINCES.index(province),))
    v4,v6=regions.paths()
    v4.write_bytes(regions.MAGIC+record('1.0.8.0','广东')+record('14.196.0.0','四川'))
    v6.write_bytes(regions.MAGIC+record('2001:250:2000::','四川'))
    path='/api/playback/regions'
    assert household.put(path,json={'enabled':True,'provinces':['on']}).status_code==400
    assert household.put(path,json={'enabled':True,'provinces':['四川'],'apply_to_default':False}).status_code==200
    assert regions.mode_for('auto',{'regional':True},'14.196.0.0')=='auto'
    assert regions.mode_for('auto',{'regional':True},'::ffff:14.196.0.0')=='auto'
    assert regions.mode_for('auto',{'regional':True},'2001:250:2000::')=='auto'
    for other in ('1.0.8.0','8.8.8.8','2606:4700::1111','127.0.0.1','bad'):
        assert regions.mode_for('auto',{'regional':True},other)=='proxy'
    assert regions.mode_for('auto',None,'8.8.8.8')=='auto'
    assert regions.mode_for('direct',{'regional':False},'8.8.8.8')=='direct'
    assert household.put(path,json={'enabled':True,'provinces':['四川'],'apply_to_default':True}).status_code==200
    assert regions.mode_for('auto',None,'8.8.8.8')=='proxy'
    assert household.put(path,json={'enabled':False}).status_code==200
    assert regions.mode_for('auto',{'regional':True},'14.196.0.0')=='proxy'
    strict={'regional':True,'regional_direct_only':True,'provinces':['四川']}
    assert regions.mode_for('auto',strict,'14.196.0.0')=='direct'
    assert regions.mode_for('auto',strict,'2001:250:2000::')=='direct'
    assert household.put(path,json={'enabled':True,'provinces':['四川','广东']}).status_code==200
    assert regions.mode_for('auto',{'regional':True},'1.0.8.0')=='auto'
    assert regions.mode_for('auto',strict,'1.0.8.0')=='proxy'
    assert household.put('/api/playback/lines/empty',json={'key':'empty','name':'全部代理','mode':'auto',
        'regional':True,'provinces':[]}).status_code==200
    assert regions.mode_for('auto',strict|{'provinces':[]},'14.196.0.0')=='proxy'
    assert household.put(path,json={'enabled':True,'provinces':[]}).status_code==200
    assert regions.mode_for('auto',{'regional':True},'14.196.0.0')=='proxy'


def test_named_host_pins_policy_and_allows_10_gigabit_cap(household):
    from fastapi import HTTPException
    from orchestrator.playback_lines import match
    db.save_setting('domain',{'enabled':True,'playback_aliases':[{'host':'home.example.net','line':'house'}]})
    response=household.put('/api/playback/lines/house',json={'key':'house','name':'家庭','mode':'auto','regional':True,'provinces':['四川']})
    assert response.status_code==200
    selected,path,prefix=match('System/Info/Public','home.example.net')
    assert selected['provinces']==['四川'] and path=='System/Info/Public' and prefix=='/emby/'
    with pytest.raises(HTTPException):match('line/relay/Videos/item/stream','home.example.net')
    assert household.delete('/api/playback/lines/house').status_code==409
    assert household.put('/api/playback/relay',json={'limit_kib':1220704}).status_code==200
    assert household.get('/api/playback/relay').json()['limit_kib']==1220704
    assert household.put('/api/playback/relay',json={'max_transfers':24,'seek_wait_seconds':8}).status_code==200
    assert household.get('/api/playback/relay').json()['max_transfers']==24
    assert household.put('/api/playback/relay',json={'max_transfers':65}).status_code==422


def test_default_host_and_explicit_playback_lines_use_independent_policies(household,monkeypatch):
    from orchestrator import playback_regions
    db.save_setting('domain',{'enabled':True,'playback':'testserver','playback_aliases':[]})
    db.save_setting('playback_lines',[
        {'key':'sichuan','enabled':True,'mode':'auto','regional':True,'regional_direct_only':True,'provinces':['四川']},
        {'key':'relay','enabled':True,'mode':'proxy'},
    ])
    monkeypatch.setattr(playback_regions,'identify',lambda ip:'四川')
    assert household.get('/emby/route-status').json()['regional_mode']=='auto'
    assert household.put('/api/playback/startup',json={'default_line':'sichuan'}).status_code==200
    payload=household.get('/emby/route-status')
    assert payload.json()['regional_mode']=='direct'
    assert payload.headers['cloudflare-cdn-cache-control']=='no-store'
    assert payload.headers['cache-control']=='private, no-store'
    assert household.get('/emby/route-status?line=relay').json()['regional_mode']=='proxy'
    assert household.get('/emby/line/relay/route-status').json()['regional_mode']=='proxy'
    assert household.delete('/api/playback/lines/sichuan').status_code==409
    monkeypatch.setattr(playback_regions,'identify',lambda ip:'')
    assert household.get('/emby/route-status').json()['regional_mode']=='proxy'
    assert household.get('/api/playback/lines').json()['primary'] is None
    assert household.put('/api/playback/default-line',json={'key':'primary-domain','name':'主播放域名','mode':'direct'}).status_code==200
    assert household.get('/api/playback/lines').json()['primary']['mode']=='direct'
    assert household.get('/emby/route-status').json()['regional_mode']=='direct'
    assert household.get('/emby/route-status?line=sichuan').json()['regional_mode']=='proxy'
    assert household.get('/emby/route-status?line=relay').json()['regional_mode']=='proxy'
    assert household.put('/api/playback/default-line',json=None).status_code==200
    assert household.get('/emby/route-status').json()['regional_mode']=='proxy'


def test_unpinned_alias_has_its_own_bare_rule_and_keeps_explicit_routes(household,monkeypatch):
    from orchestrator import playback_regions
    alias='origin.example.net'
    headers={'Host':alias}
    db.save_setting('domain',{'enabled':True,'playback':'testserver','playback_aliases':[{'host':alias,'line':''}]})
    db.save_setting('playback_lines',[
        {'key':'direct','enabled':True,'mode':'direct'},
        {'key':'relay','enabled':True,'mode':'proxy'},
        {'key':'sichuan','enabled':True,'mode':'auto','regional':True,'regional_direct_only':True,'provinces':['四川']},
    ])
    rule={'key':'domain-default','name':alias,'mode':'auto','regional':True,
          'regional_direct_only':True,'provinces':['广东','江苏']}
    path='/api/playback/default-line/'+alias
    assert household.put('/api/playback/default-line/bad.example.org',json=rule).status_code==404
    assert household.put(path,json=rule).status_code==200
    assert household.get('/api/playback/lines').json()['domain_defaults'][alias]['provinces']==['江苏','广东']
    monkeypatch.setattr(playback_regions,'identify',lambda ip:'广东')
    assert household.get('/emby/route-status',headers=headers).json()['regional_mode']=='direct'
    assert household.get('/emby/route-status').json()['regional_mode']=='auto'
    for key,expected in [('direct','direct'),('relay','proxy'),('sichuan','proxy')]:
        assert household.get('/emby/line/'+key+'/route-status',headers=headers).json()['regional_mode']==expected
    monkeypatch.setattr(playback_regions,'identify',lambda ip:'四川')
    assert household.get('/emby/route-status',headers=headers).json()['regional_mode']=='proxy'
    assert household.get('/emby/line/sichuan/route-status',headers=headers).json()['regional_mode']=='direct'
    assert household.put(path,json=None).status_code==200
    assert household.get('/emby/route-status',headers=headers).json()['regional_mode']=='auto'


def test_emby_member_login_and_request_ownership_follow_user_id(household,monkeypatch):
    from orchestrator import household_access
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'emby','native',true,%s)",
            (cid,Jsonb({'url':'http://emby:8096','allow_private':True})))
    monkeypatch.setattr(household_access,'endpoint',lambda *a:None)
    real=httpx.Client
    def upstream(req):
        if req.url.path=='/Sessions/Logout':return httpx.Response(204)
        if b'fixture-shared-password' not in req.content:return httpx.Response(401)
        return httpx.Response(200,json={'AccessToken':'fixture','User':{'Id':'fixture-id','Name':'家庭用户','Policy':{},'HasPassword':True}})
    monkeypatch.setattr(household_access.httpx,'Client',lambda **kwargs:real(transport=httpx.MockTransport(upstream)))
    from orchestrator.api import app
    client=TestClient(app);client.headers['X-JW-Intent']='admin'
    assert client.post('/api/lite/login',json={'username':'家庭用户','password':'invalid'}).status_code==401
    assert client.post('/api/lite/login',json={'username':'家庭用户','password':'fixture-shared-password'}).json()['role']=='member'
    assert client.get('/api/lite/me').json()['username']=='家庭用户'
    assert client.get('/api/lite/emby/users').status_code==401
    assert client.post('/api/lite/requests',json=body()).status_code==200
    with db.tx() as c:
        entry=c.execute('SELECT requester FROM requests').fetchone()
        assert entry['requester']==household_access.owner(cid,'fixture-id')
        household_access.revoke(c,cid,'fixture-id','改名后')
    assert client.get('/api/lite/me').status_code==401
    assert household.get('/api/lite/requests').json()['items'][0]['requester']=='改名后'


def test_local_media_requires_explicit_opt_in_and_shares_bounded_relay(household, monkeypatch):
    from orchestrator import lite_emby
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'emby','native',true,'{}')",(cid,))
        c.execute("INSERT INTO resources(id,asset_key,path,size,emby_item_id,emby_source_id) VALUES(%s,'local','local.mkv',4,'item','version1')",(uuid.uuid4(),))
    monkeypatch.setattr(lite_emby,'connection',lambda:{'id':cid,'config':{'url':'http://emby:8096'}})
    real=httpx.AsyncClient
    def native(req):
        if req.url.path=='/Users/AuthenticateByName':return httpx.Response(200,json={'AccessToken':'valid','User':{'Id':'viewer'}})
        if req.url.path=='/Users/viewer':return httpx.Response(200,json={'Id':'viewer'})
        if req.url.path.endswith('/Items/item'):return httpx.Response(200,json={'MediaSources':[{'Id':'version1'}]})
        return httpx.Response(200,content=b'test',headers={'Content-Type':'video/mp4','Content-Length':'4'})
    monkeypatch.setattr(lite_emby.httpx,'AsyncClient',lambda **kw:real(transport=httpx.MockTransport(native)))
    assert household.post('/emby/Users/AuthenticateByName',json={'Username':'viewer','Pw':'fixture'}).status_code==200
    path='/emby/Videos/item/stream?api_key=valid&MediaSourceId=version1'
    assert household.get(path).status_code==409
    db.save_setting('stream_proxy',{'local_enabled':True,'max_transfers':1,'limit_kib':1024})
    response = household.get(path)
    assert response.content==b'test' and response.headers['Cache-Control']=='private, no-store'
    with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM proxy_transfers').fetchone()['n']==0


def test_copy_and_torrent_share_real_disk_admission(household,monkeypatch):
    from types import SimpleNamespace
    from orchestrator import capacity,lite_storage
    from orchestrator.adapters import Deferred
    monkeypatch.setattr(capacity,'status',lambda:{'usable':20*1024**3})
    lite_storage.reserve_transfer('copy-one',4*1024**3)
    # Idempotent continuation does not reserve twice.
    lite_storage.reserve_transfer('copy-one',4*1024**3)
    with pytest.raises(Deferred):lite_storage.reserve_transfer('copy-two',4*1024**3)
    job=workflow.create_job('torrent',{'source':'tmdb','media_id':321,'media_type':'movie'}, {'mode':'upload_then_delete'})
    with pytest.raises(Deferred):capacity.admit(job,4*1024**3)


def test_metadata_budget_pauses_growth_without_deleting_existing_files(household,tmp_path):
    from orchestrator import media,lite_storage
    db.save_setting('lite_storage',{'metadata_budget_mib':64})
    folder=config.ROOT/'metadata';folder.mkdir(exist_ok=True)
    existing=folder/'existing.dat'
    with existing.open('wb') as f:f.truncate(65*1024**2)
    lite_storage._usage['at']=0
    from orchestrator.adapters import Deferred
    with pytest.raises(Deferred):media.atomic_write(folder/'new.json',b'{}')
    assert existing.exists() and not (folder/'new.json').exists()


def test_native_existing_item_with_unknown_mapping_does_not_redownload(household,monkeypatch):
    from orchestrator.adapters import Deferred
    with db.tx() as c:c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'emby','native',true,'{}')",(uuid.uuid4(),))
    class Native:
        def find(self,identity):return [{'Id':'already-there','Path':'/unmanaged/existing/Movie.mkv'}]
    monkeypatch.setattr(workflow,'adapter',lambda row:Native())
    monkeypatch.setattr(workflow.media,'metadata',lambda *a,**kw:pytest.fail('must not search/acquire before existing item is reconciled'))
    job=workflow.create_job('existing',{'source':'tmdb','media_id':777,'media_type':'movie'})
    claim=workflow.claim('fixture')
    with pytest.raises(Deferred,match='未重复下载'):workflow.step(claim)
