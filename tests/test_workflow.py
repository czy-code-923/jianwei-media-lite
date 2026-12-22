import os,time,uuid
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from orchestrator import db,config,workflow,media,tracking
from orchestrator.security import seal,unseal,local_path,GuardError,password_hash

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    if not os.environ.get('JW_DATABASE_URL') or os.environ.get('JW_TEST_MODE')!='disposable':
        pytest.skip('requires a disposable PostgreSQL and JW_TEST_MODE=disposable')
    monkeypatch.setattr(config,'ROOT',tmp_path)
    import orchestrator.security as sec
    monkeypatch.setattr(sec,'ROOT',tmp_path)
    db.migrate()
    with db.tx() as c:
        c.execute('TRUNCATE lite_disk_reservations,mirror_heat,download_deletions,playback_demands,operation_leases,administrators,account_recovery_keys,lite_member_saved_passwords,resource_automation,audit,cleanup_receipts,outbox,requests,resources,jobs,subscriptions,index_cursors,account_leases,link_cache,connectors,settings,sessions,rate_limits,feeds,media_operations,search_results,resource_deletions,resource_suppressions,source_search_cache,library_root_refresh RESTART IDENTITY CASCADE')
    (tmp_path/'staging').mkdir();(tmp_path/'downloads').mkdir()

IDENT={'source':'tmdb','media_id':123,'media_type':'movie'}

def test_secrets_and_path_boundaries(tmp_path):
    cipher=seal({'token':'private-test'})
    assert 'private-test' not in cipher
    assert unseal(cipher)['token']=='private-test'
    source=tmp_path/'downloads'/'x.mp4';source.write_bytes(b'123')
    assert local_path(source,[tmp_path/'downloads'])==source
    outside=tmp_path/'outside';outside.write_bytes(b'x')
    link=tmp_path/'downloads'/'link';link.symlink_to(outside)
    with pytest.raises(GuardError):local_path(link,[tmp_path/'downloads'])
    with pytest.raises(GuardError):local_path(outside,[tmp_path/'downloads'])

def test_job_dedup_and_reclaim():
    a=workflow.create_job('fixture',IDENT)
    b=workflow.create_job('fixture again',IDENT)
    assert a['id']==b['id']
    claim=workflow.claim('one');assert claim['id']==a['id']
    assert workflow.claim('two') is None
    with db.tx() as c:c.execute("UPDATE jobs SET lease_until=now()-interval '1 second'")
    recovered=workflow.claim('two');assert recovered['id']==a['id']
    with pytest.raises(Exception):workflow.transition(claim,'downloading',10)


def test_automatic_range_reuses_held_follow_slot_and_preserves_other_holds():
    series={'source':'tmdb','media_id':223911,'media_type':'tv','season':1}
    follow={'_subscription_id':str(uuid.uuid4()),'execution_mode':'manual'}
    waiting={'candidate_confirmation':True,'subscription_scope_excluded':True,'candidate':{'title':'stale'}}
    children={number:workflow.create_job('仙逆',series|{'episode':number},follow,
                hold_for_dispatch=True,context=waiting) for number in (161,162,163,170)}
    site=str(uuid.uuid4())
    root=workflow.create_job('仙逆',series|{'episode_start':161,'episode_end':164},
        {'_request_origin':True,'execution_mode':'auto','source_mode':'only','site_ids':[site]},
        context={'expected':[161,162,163,164],'manual_run':True})
    with db.tx() as c:
        c.execute("INSERT INTO requests(require_key,job_id,requester,status,payload) VALUES('held',%s,'other','accepted','{}')",
                  (children[162]['id'],))
    claimed=workflow.claim('range')
    assert claimed['id']==root['id']
    files=[{'name':'仙逆 - S01E163.mkv'}]
    workflow.advance_episode_range(claimed,files)
    workflow.advance_episode_range(claimed,files)
    with db.tx() as c:
        updated=c.execute('SELECT * FROM jobs WHERE id=%s',(children[161]['id'],)).fetchone()
        assert updated['state']=='searching' and not updated['context'].get('candidate')
        assert updated['context']['manual_run']
        assert updated['policy']['site_ids']==[site] and '_subscription_id' not in updated['policy']
        blocked=c.execute("SELECT id FROM jobs WHERE state='blocked'").fetchall()
        assert {x['id'] for x in blocked}=={children[n]['id'] for n in (162,163,170)}
        added=c.execute("SELECT * FROM jobs WHERE identity->>'episode'='164'").fetchall()
        assert len(added)==1 and added[0]['policy']['site_ids']==[site]
        parent=c.execute('SELECT context FROM jobs WHERE id=%s',(root['id'],)).fetchone()
        assert parent['context']['range_status']=={'total':4,'verified':1,'attention':1,'waiting_source':0}
        assert c.execute("SELECT count(*) AS n FROM audit WHERE entity=%s AND category='task'",(str(root['id']),)).fetchone()['n']==1


def test_range_verification_keeps_episode_of_an_opaque_storage_filename(tmp_path,monkeypatch):
    scope={'source':'tmdb','media_id':223911,'media_type':'tv','season':1,'episode_start':161,'episode_end':162}
    job=workflow.create_job('仙逆',scope)
    files=[]
    for number in (161,162):
        path=tmp_path/'downloads'/f'{number} 4K.mkv'
        path.write_bytes(b'episode fixture')
        old=time.time()-60
        os.utime(path,(old,old))
        files.append({'path':str(path),'size':path.stat().st_size,'name':f'仙逆 - S01E{number}.mkv'})
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'emby','fixture',true,'{}')",(uuid.uuid4(),))
        c.execute("UPDATE jobs SET state='verifying',context=%s WHERE id=%s",(Jsonb({'files':files,'expected':[161,162]}),job['id']))
    monkeypatch.setattr(workflow,'adapter',lambda row:None)
    workflow.step(workflow.claim('range-verify'))
    with db.tx() as c:
        rows=c.execute('SELECT id,identity FROM resources ORDER BY path').fetchall()
        assert [x['identity'].get('episode') for x in rows]==[161,162]
        assert all('episode_start' not in x['identity'] for x in rows)
        for resource in rows:
            c.execute("UPDATE resources SET emby_item_id=%s WHERE id=%s",(str(resource['identity']['episode']),resource['id']))
            child=workflow.create_job('仙逆',resource['identity'],conn=c)
            c.execute("UPDATE jobs SET state='completed',context=%s WHERE id=%s",
                (Jsonb({'emby_id':'series','files':[{'id':str(resource['id'])}]}),child['id']))
        c.execute("""UPDATE jobs SET state='searching',context='{"range_status":{"total":2,"verified":1}}',
            lease_owner=NULL,lease_until=NULL,next_run=now() WHERE id=%s""",(job['id'],))
    monkeypatch.setattr(workflow,'adapter',lambda row:type('Emby',(),{'find':lambda self,identity:[]})())
    monkeypatch.setattr(media,'metadata',lambda *args:{'_title':'仙逆'})
    workflow.step(workflow.claim('range-finish'))
    with db.tx() as c:
        finished=c.execute('SELECT state,context FROM jobs WHERE id=%s',(job['id'],)).fetchone()
        assert finished['state']=='completed' and finished['context']['completed_by']=='local_inventory'





def test_cleanup_requires_all_proofs(tmp_path):
    job=workflow.create_job('fixture',IDENT,{'retain_seeding':True})
    src=tmp_path/'staging'/'fixture.mp4';src.write_bytes(b'valid video bytes')
    old=time.time()-120;os.utime(src,(old,old))
    class Cloud:
        def stat(self,path):return {'size':1}
    with pytest.raises(Exception):media.cleanup(job,str(src),'/fixture.mp4',uuid.uuid4(),Cloud())
    assert src.exists()
    rid=workflow.save_resource(job,None,str(src),src.stat().st_size)
    class CloudOK:
        def stat(self,path):return {'size':src.stat().st_size}
    with pytest.raises(Exception):media.cleanup(job,str(src),'/fixture.mp4',rid,CloudOK())
    assert src.exists()
    from orchestrator.security import digest
    meta=tmp_path/'metadata'/digest(media.asset_key(IDENT))/'metadata.json';meta.parent.mkdir(parents=True);meta.write_text('{}')
    hard=tmp_path/'staging'/'hard';os.link(src,hard)
    assert media.cleanup(job,str(src),'/fixture.mp4',rid,CloudOK())=='retained_hardlink'
    hard.unlink()
    assert media.cleanup(job,str(src),'/fixture.mp4',rid,CloudOK())=='deleted'
    assert not src.exists()
    with db.tx() as c:assert c.execute('SELECT state FROM cleanup_receipts').fetchone()['state']=='deleted'

def test_account_429_circuit(monkeypatch):
    from orchestrator.adapters import account_slot,UpstreamError,Deferred
    cid=uuid.uuid4()
    with db.tx() as c:row=c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'openlist','fixture',true,'{}') RETURNING *",(cid,)).fetchone()
    with pytest.raises(UpstreamError):
        with account_slot(row):raise UpstreamError('limited',429,120)
    with pytest.raises(Deferred):
        with account_slot(row):pass
    with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM account_leases').fetchone()['n']==0

def test_http_auth_csrf_and_masking():
    from orchestrator.api import app
    with TestClient(app) as client:
        assert client.get('/health').status_code==200
        assert client.get('/api/overview').status_code==401
        password=(config.ROOT/'initial-admin.txt').read_text().strip()
        assert client.post('/api/login',json={'username':'admin','password':password}).status_code==403
        headers={'X-JW-Intent':'admin'}
        assert client.post('/api/login',json={'username':'admin','password':password},headers=headers).status_code==200
        assert client.get('/api/overview').status_code==200
        assert client.get('/').status_code==200
        assert client.put('/api/settings',headers=headers|{'Origin':'https://evil.invalid'},json={'system':{'paused':False}}).status_code==403
        assert client.get('/api/connectors').status_code==200
        assert client.get('/api/jobs').status_code==200
        assert client.get('/api/resources').status_code==200

def test_episode_coverage_and_title_matching():
    ident={'source':'tmdb','media_id':123,'media_type':'tv','season':2}
    assert not workflow.coverage([{'name':'Show.S02E01.mkv'}],ident,[1,2])
    assert workflow.coverage([{'name':'Show.S02E01.mkv'},{'name':'Show.S02E02.mkv'}],ident,[1,2])
    assert not media.matches({'title':'Other.Show.S02E01'},ident,['Requested Show'])

def test_gateway_needs_internal_key():
    from orchestrator.gateway import app
    with TestClient(app) as client:
        assert client.post('/internal/resolve',json={'emby_item_id':'123'}).status_code==403
        assert client.get('/internal/source/'+str(uuid.uuid4())+'?sig=forged').status_code==403
        assert client.get('/internal/source/'+str(uuid.uuid4())+'/movie.mp4?sig=forged').status_code==403

def test_cloud_strm_preserves_media_suffix(tmp_path):
    job=workflow.create_job('fixture',IDENT)
    db.save_setting('gateway_secret',seal({'token':'fixture-secret-with-at-least-32-characters'}))
    entry={'id':str(uuid.uuid4()),'connector_id':str(uuid.uuid4()),'name':'Movie.2008.mp4','path':'/cloud/Movie.2008.mp4','size':20}
    paths=media.organize(job,[entry],{'_title':'Fixture','overview':''})
    target=Path(paths[0]);assert target.suffix=='.strm'
    assert '/'+entry['name']+'?sig=' in target.read_text()


def test_subscription_manual_and_daily_dedup(monkeypatch):
    from orchestrator import indexer
    sid=uuid.uuid4();identity={'source':'tmdb','media_id':55,'media_type':'tv','season':1}
    with db.tx() as c:c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled,manual_requested) VALUES(%s,%s,%s,%s,false,true)',(sid,'fixture',Jsonb(identity),Jsonb({'start_episode':2})))
    monkeypatch.setattr(media,'metadata',lambda *a,**k:{'_season':{'episodes':[{'episode_number':1,'air_date':'2020-01-01'},{'episode_number':2,'air_date':'2020-01-02'},{'episode_number':3,'air_date':'2099-01-01'}]}})
    assert indexer.subscriptions(manual_only=True)
    with db.tx() as c:
        job=c.execute('SELECT identity,policy,context FROM jobs').fetchone()
        assert job['identity']['episode']==2
        assert job['policy']['execution_mode']=='auto' and job['context']['manual_run'] and job['context']['subscription_check_only']
        c.execute('UPDATE subscriptions SET manual_requested=true,next_run=now()')
    assert indexer.subscriptions(manual_only=True)
    with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==1


def test_subscription_dispatch_switch_applies_only_unstarted_current_scope():
    from orchestrator import subscription_dispatch as dispatch
    sid=uuid.uuid4();override=uuid.uuid4();identity={'source':'tmdb','media_id':55,'media_type':'tv','season':1}
    db.save_setting('subscription_dispatch',{'mode':'auto'})
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',(sid,'fixture',Jsonb(identity),Jsonb({'start_episode':114})))
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',(override,'explicit',Jsonb(identity|{'media_id':56}),Jsonb({'execution_mode':'manual'})))
    hold={'dispatch_hold':True,'candidate_confirmation':True,'manual_run':True,'selected_candidate':{'id':'old'},'rejected_candidates':['pack']}
    def create(n, *, parent=sid, media_id=55, context=hold, blocked=True):
        return workflow.create_job('fixture',identity|{'media_id':media_id,'episode':n},{'_subscription_id':str(parent),'execution_mode':'manual'},hold_for_dispatch=blocked,context=context)
    old=create(113);target=create(114);explicit=create(115,parent=override,media_id=56)
    started=create(116,context=hold|{'dian_feed_id':str(uuid.uuid4())})
    approved=create(117,context={'execution_confirmed':True},blocked=False)
    with db.tx() as c:
        assert dispatch.reconcile(c)=={'updated':1,'released':1,'excluded':1}
        rows={r['id']:r for r in c.execute('SELECT * FROM jobs').fetchall()}
        assert rows[old['id']]['context']['subscription_scope_excluded'] and rows[old['id']]['state']=='blocked'
        replaced=rows[target['id']]
        assert replaced['state']=='searching' and replaced['policy']['execution_mode']=='auto'
        assert 'selected_candidate' not in replaced['context'] and 'manual_run' not in replaced['context']
        assert replaced['context']['rejected_candidates']==['pack']
        assert all(rows[x['id']]['policy']['execution_mode']=='manual' for x in (explicit,started,approved))
        assert dispatch.reconcile(c)=={'updated':0,'released':0,'excluded':0}
    db.save_setting('subscription_dispatch',{'mode':'manual'})
    with db.tx() as c:
        assert dispatch.reconcile(c)['updated']==1
        assert c.execute('SELECT policy FROM jobs WHERE id=%s',(target['id'],)).fetchone()['policy']['execution_mode']=='manual'
        c.execute('UPDATE subscriptions SET policy=policy||%s WHERE id=%s',(Jsonb({'execution_mode':'auto','start_episode':113}),sid))
        assert dispatch.reconcile(c,sid)['released']==1
        assert c.execute('SELECT state FROM jobs WHERE id=%s',(old['id'],)).fetchone()['state']=='searching'

def test_empty_openlist_directory_advances_cursor(monkeypatch):
    from orchestrator import indexer
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'openlist','fixture',true,%s)",(cid,Jsonb({'root':'/fixture'})))
    class Cloud:
        def __init__(self,row):pass
        def list(self,*args):return {'content':None,'total':0}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one()
    with db.tx() as c:
        row=c.execute('SELECT *,next_run>now() AS delayed FROM index_cursors').fetchone()
        assert row['last_success'] and row['delayed'] and row['failures']==0
    assert not indexer.one()

def test_missing_directory_snapshot_backs_off_and_preserves_index(monkeypatch):
    from orchestrator import indexer
    cid=uuid.uuid4();calls=[]
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'openlist','fixture',true,%s)",(cid,Jsonb({'root':'/fixture'})))
        c.execute("INSERT INTO resources(id,asset_key,connector_id,path,size) VALUES(%s,'existing',%s,'/fixture/movie.mp4',123)",(uuid.uuid4(),cid))
    class Cloud:
        def __init__(self,row):pass
        def list(self,*args):
            calls.append(1)
            return {'content':None,'total':1}
    monkeypatch.setattr(indexer,'OpenList',Cloud)
    assert indexer.one()
    assert not indexer.one() and len(calls)==1
    with db.tx() as c:
        row=c.execute('SELECT *,extract(epoch FROM next_run-now()) AS delay FROM index_cursors').fetchone()
        assert row['failures']==1 and row['last_error'] and row['delay']>=60
        assert row['last_success'] is None
        assert c.execute('SELECT available FROM resources').fetchone()['available']
        c.execute("UPDATE index_cursors SET next_run=now()-interval '1 second'")
    db.save_setting('scan_account_budget',{})  # Simulate elapsed account spacing.
    assert indexer.one()
    with db.tx() as c:assert c.execute('SELECT failures FROM index_cursors').fetchone()['failures']==2

def test_subscription_failure_does_not_lose_manual_request(monkeypatch):
    from orchestrator import indexer
    sid=uuid.uuid4()
    with db.tx() as c:c.execute('INSERT INTO subscriptions(id,title,identity,policy,manual_requested) VALUES(%s,%s,%s,%s,true)',(sid,'fixture',Jsonb({'source':'tmdb','media_id':55,'media_type':'tv','season':1}),Jsonb({})))
    def broken(*a,**k):raise RuntimeError('offline')
    monkeypatch.setattr(media,'metadata',broken)
    assert indexer.subscriptions(manual_only=True)
    with db.tx() as c:
        row=c.execute('SELECT * FROM subscriptions').fetchone()
        assert row['last_error'] and row['lease_until'] is None and row['manual_requested']

def test_seeding_switch_only_stops_owned_completed_torrents(monkeypatch):
    db.save_setting('policy',{'seed_enabled':False})
    stopped=[]
    class Fake:
        def api(self,*args,**kwargs):
            class R:
                def json(self):return [{'hash':'ours','tags':'jw-123','state':'uploading'},{'hash':'other','tags':'foreign','state':'uploading'},{'hash':'already','tags':'jw-456','state':'stoppedUP'}]
            return R()
        def stop(self,h):stopped.append(h)
    monkeypatch.setattr(db,'connectors',lambda kind: [{'id':uuid.uuid4()}])
    monkeypatch.setattr(workflow,'adapter',lambda row:Fake())
    workflow.stop_seeding_if_disabled()
    assert stopped==['ours']
    db.save_setting('policy',{'seed_enabled':True})
    workflow.stop_seeding_if_disabled()
    assert stopped==['ours']

def test_torznab_accepts_copied_full_api_path(monkeypatch):
    from orchestrator.adapters import Torznab
    item=object.__new__(Torznab);item.base='https://index.example/1/api'
    assert item.api_url()=='https://index.example/1/api'
    item.base='https://index.example/api/v2.0/indexers/abc/results/torznab'
    assert item.api_url().endswith('/torznab/api')

def test_torrent_cdn_redirect_is_bounded_and_does_not_forward_credentials(monkeypatch):
    import httpx,socket
    from contextlib import nullcontext
    from orchestrator import adapters
    base=httpx.Client;seen=[]
    def respond(request):
        seen.append(request)
        if request.url.host=='index.example':return httpx.Response(302,headers={'Location':'https://cdn.example/file'})
        return httpx.Response(200,content=b'd4:infodee')
    monkeypatch.setattr(adapters.httpx,'Client',lambda **kw:base(transport=httpx.MockTransport(respond),**kw))
    monkeypatch.setattr(adapters,'account_slot',lambda *a,**k:nullcontext())
    monkeypatch.setattr(socket,'getaddrinfo',lambda host,*a:[(socket.AF_INET,socket.SOCK_STREAM,6,'',(host if host=='127.0.0.1' else '8.8.8.8',443))])
    item=object.__new__(adapters.Adapter);item.host='index.example';item.cfg={};item.row={}
    assert item.download_torrent('https://index.example/file')==b'd4:infodee'
    assert len(seen)==2 and all('Authorization' not in r.headers and 'x-api-key' not in r.headers for r in seen)
    with pytest.raises(ValueError):item.download_torrent('http://127.0.0.1/private')

def test_overview_and_seeding_policy_http():
    from orchestrator.api import app
    with TestClient(app) as client:
        headers={'X-JW-Intent':'admin'}
        password=(config.ROOT/'initial-admin.txt').read_text().strip()
        assert client.post('/api/login',json={'username':'admin','password':password},headers=headers).status_code==200
        r=client.put('/api/settings',headers=headers,json={'policy':{'seed_enabled':False}})
        assert r.status_code==200
        assert client.get('/api/settings').json()['policy']['seed_enabled'] is False
        r=client.get('/api/overview');assert r.status_code==200
        assert all(k in r.json() for k in ['recent_jobs','subscriptions','account_load','total_gb'])
