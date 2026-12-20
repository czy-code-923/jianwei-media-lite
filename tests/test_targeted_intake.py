import uuid
from types import SimpleNamespace
import time
import pytest

from psycopg.types.json import Jsonb

from orchestrator import config, db, feeds, sources, workflow
from orchestrator.security import seal
from test_sources_and_retention import source
from test_workflow import IDENT, isolated


@pytest.mark.parametrize('origin', ['subscription','request','search'])
def test_empty_selected_pack_falls_back_to_exact_episode(monkeypatch,origin):
    from orchestrator import media,share_intake
    site=source('dianying')
    drive=source('openlist',root='/drive',driver='115 Cloud')
    source('emby')
    ident=IDENT|{'media_type':'tv','season':1,'episode':114}
    pack={'source':site,'id':'pack','title':'牧神记 第1季 2160p','dian_scope':'第1季',
          'size':90000,'seeders':1,'kind':'cloud_share','dian_unlocked':True}
    single=pack|{'id':'single','title':'牧神记 S01E114 2160p','dian_scope':'第1季 · 第114集','size':100}
    policy={'mode':'cloud_direct','account_ids':[drive],'source_mode':'only','site_ids':[site],
            'execution_mode':'manual' if origin=='subscription' else 'auto'}
    marker={'subscription':{'_subscription_id':'fixture'},'request':{'_request_origin':True},'search':{}}[origin]
    ctx={'selected_candidate':pack,'candidate':pack,'execution_confirmed':True,'expected':[114]}
    if origin=='search':ctx['search_result_id']='fixture'
    job=workflow.create_job('牧神记',ident,policy|marker,context=ctx)
    body=share_intake.Intake(url='https://115cdn.com/s/fixture?password=abcd',account_id=uuid.UUID(drive),identity=ident)
    fid=share_intake.submit(body)['id']
    with db.tx() as c:
        c.execute("UPDATE feeds SET config=config||%s,manual_requested=false WHERE id=%s",
                  (Jsonb({'intake_job_id':str(job['id']),'intake_scan_complete':True}),fid))
        c.execute('UPDATE jobs SET context=context||%s WHERE id=%s',(Jsonb({'dian_feed_id':fid}),job['id']))
        if origin=='search':
            c.execute("INSERT INTO feed_entries(id,feed_id,fingerprint,title,state) VALUES(%s,%s,'filtered','Wrong episode','filtered')",(uuid.uuid4(),fid))
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'牧神记'})
    acquired=[]
    def acquire(candidate,identity):
        acquired.append(candidate['id'])
        return 'https://115cdn.com/s/single?password=abcd'
    monkeypatch.setattr(workflow,'adapter',lambda row:SimpleNamespace(find=lambda *a:[],acquire=acquire))
    monkeypatch.setattr(sources,'query',lambda *a,**kw:[pack,single])
    assert workflow.work_once('worker')
    with db.tx() as c:
        row=c.execute('SELECT * FROM jobs WHERE id=%s',(job['id'],)).fetchone()
        assert row['state']=='searching' and 'selected_candidate' not in row['context']
        assert row['context']['rejected_candidates']==[sources.fingerprint(pack)]
        assert c.execute('SELECT config FROM feeds WHERE id=%s',(fid,)).fetchone()['config']['intake_superseded']
        c.execute('UPDATE jobs SET next_run=now() WHERE id=%s',(job['id'],))
    assert sources.known_empty_candidates(ident)==[sources.fingerprint(pack)]
    assert not sources.known_empty_candidates(ident|{'episode':113})
    assert sources.acquired_collections(ident|{'episode':113})[0]['id']=='pack'
    assert workflow.work_once('worker')
    with db.tx() as c:
        row=c.execute('SELECT * FROM jobs WHERE id=%s',(job['id'],)).fetchone()
        assert row['context']['candidate']['id']=='single'
        assert row['identity']==job['identity']
        assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==1
    if origin=='subscription':
        assert row['state']=='blocked' and row['context']['dispatch_hold'] and not acquired
    else:
        assert row['state']=='searching' and acquired==['single']


def test_empty_share_can_be_read_again_after_cooldown_without_duplicate_transfer():
    from orchestrator import share_intake
    drive=source('openlist',root='/drive',driver='115 Cloud')
    body=share_intake.Intake(url='https://115cdn.com/s/fixture?password=abcd',account_id=uuid.UUID(drive),
        identity=IDENT|{'media_type':'tv','season':1,'episode':114})
    fid=share_intake.submit(body)['id']
    with db.tx() as c:
        c.execute("UPDATE feeds SET manual_requested=false,config=config||%s WHERE id=%s",
                  (Jsonb({'intake_scan_complete':True,'intake_superseded':True,'intake_superseded_at':int(time.time())}),fid))
    assert share_intake.submit(body,retry_empty=True)['skipped']
    with db.tx() as c:
        c.execute("UPDATE feeds SET config=config||%s WHERE id=%s",
                  (Jsonb({'intake_superseded_at':int(time.time())-workflow.SHARE_RETRY_SECONDS-1}),fid))
    assert share_intake.submit(body,retry_empty=True)['id']==fid
    with db.tx() as c:
        row=c.execute('SELECT config,manual_requested FROM feeds WHERE id=%s',(fid,)).fetchone()
        assert row['manual_requested'] and 'intake_scan_complete' not in row['config']
        assert c.execute('SELECT count(*) AS n FROM feed_entries').fetchone()['n']==0


def test_immediate_subscription_check_respects_current_mode_and_global_pause(monkeypatch):
    from orchestrator import media,subscription_dispatch
    site=source('dianying');drive=source('openlist',root='/drive',driver='115 Cloud');source('emby')
    sid=uuid.uuid4();ident=IDENT|{'media_type':'tv','season':1,'episode':114}
    parent={k:v for k,v in ident.items() if k!='episode'}
    db.save_setting('subscription_dispatch',{'mode':'auto'})
    db.save_setting('system',{'paused':True})
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',(sid,'牧神记',Jsonb(parent),Jsonb({'start_episode':114})))
    candidate={'source':site,'id':'single','title':'牧神记 S01E114 2160p','dian_scope':'第1季 · 第114集','size':100,'seeders':1,'kind':'cloud_share','dian_unlocked':True}
    job=workflow.create_job('牧神记',ident,{'mode':'cloud_direct','account_ids':[drive],'source_mode':'only','site_ids':[site],
                                          '_subscription_id':str(sid),'execution_mode':'manual'},
                            context={'manual_run':True,'subscription_check_only':True})
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'牧神记'})
    called=[]
    def acquire(candidate,identity):
        called.append(candidate['id']);return 'https://115cdn.com/s/single?password=abcd'
    monkeypatch.setattr(workflow,'adapter',lambda row:SimpleNamespace(find=lambda *a:[],acquire=acquire))
    monkeypatch.setattr(sources,'query',lambda *a,**kw:[candidate])
    assert workflow.work_once('worker',manual_only=True)
    with db.tx() as c:
        row=c.execute('SELECT * FROM jobs WHERE id=%s',(job['id'],)).fetchone()
        assert row['state']=='searching' and row['policy']['execution_mode']=='auto' and not called
        assert not row['context'].get('manual_run') and not row['context'].get('dispatch_hold')
        c.execute('UPDATE jobs SET next_run=now() WHERE id=%s',(job['id'],))
    assert not workflow.work_once('worker',manual_only=True)
    db.save_setting('system',{'paused':False})
    db.save_setting('subscription_dispatch',{'mode':'manual'})
    assert workflow.work_once('worker')
    with db.tx() as c:
        row=c.execute('SELECT * FROM jobs WHERE id=%s',(job['id'],)).fetchone()
        assert row['state']=='blocked' and row['context']['candidate_confirmation'] and not called
    db.save_setting('subscription_dispatch',{'mode':'auto'})
    with db.tx() as c:assert subscription_dispatch.reconcile(c)['released']==1
    assert workflow.work_once('worker') and called==['single']


def test_legacy_empty_share_block_is_rescheduled_without_unblocking_manual_jobs():
    ident=IDENT|{'media_type':'tv','season':1,'episode':114}
    fid=uuid.uuid4()
    stalled=workflow.create_job('牧神记',ident,context={'dian_feed_id':str(fid),'dispatch_hold':False})
    waiting=workflow.create_job('牧神记',ident|{'episode':115},hold_for_dispatch=True)
    with db.tx() as c:
        c.execute("INSERT INTO feeds(id,name,kind,secret,config) VALUES(%s,'fixture','share','',%s)",
                  (fid,Jsonb({'intake_scan_complete':True})))
        c.execute("UPDATE jobs SET state='blocked',last_error='确认所选合集中没有目标集数，请重新选择来源' WHERE id=%s",(stalled['id'],))
        c.execute("DELETE FROM settings WHERE key='database_schema_hash'")
    db.migrate()
    with db.tx() as c:
        assert c.execute('SELECT state FROM jobs WHERE id=%s',(stalled['id'],)).fetchone()['state']=='searching'
        assert c.execute('SELECT state FROM jobs WHERE id=%s',(waiting['id'],)).fetchone()['state']=='blocked'


def test_partial_pack_preserves_receipt_and_creates_only_missing_episode(monkeypatch):
    from orchestrator import media
    drive=source('openlist',root='/drive',driver='115 Cloud')
    site=source('dianying');source('emby');fid=uuid.uuid4()
    parent_ident=IDENT|{'media_type':'tv','season':1,'episode_start':1,'episode_end':2}
    pack={'source':site,'id':'pack','kind':'cloud_share','title':'Test 第1季 2160p'}
    parent=workflow.create_job('Test',parent_ident,{'collection_only':True},context={
        'dian_feed_id':str(fid),'expected':[1,2],'candidate':pack,'selected_candidate':pack})
    rid=workflow.save_resource({'identity':IDENT|{'media_type':'tv','season':1,'episode':1}},
                               uuid.UUID(drive),'/drive/1 4K.mkv',100)
    with db.tx() as c:
        c.execute("INSERT INTO feeds(id,name,kind,secret,config) VALUES(%s,'fixture','share','',%s)",
                  (fid,Jsonb({'intake_scan_complete':True,'intake_job_id':str(parent['id'])})))
    monkeypatch.setattr(workflow,'transferred_share_files',lambda job:[{'name':'Test.S01E01.mkv','size':100}])
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'Test'})
    monkeypatch.setattr(workflow,'adapter',lambda row:SimpleNamespace(find=lambda *a:[]))
    monkeypatch.setattr(workflow,'OpenList',lambda row:SimpleNamespace(stat=lambda path:{'size':100}))
    assert workflow.work_once('worker')
    with db.tx() as c:
        c.execute('UPDATE jobs SET next_run=now() WHERE id=%s',(parent['id'],))
        assert c.execute('SELECT config FROM feeds WHERE id=%s',(fid,)).fetchone()['config']['intake_superseded']
    assert workflow.work_once('worker')
    with db.tx() as c:
        children=c.execute('SELECT * FROM jobs WHERE id<>%s',(parent['id'],)).fetchall()
        assert len(children)==1 and children[0]['identity']['episode']==2
        assert children[0]['context']['prefer_single_episode']
        assert c.execute('SELECT available FROM resources WHERE id=%s',(rid,)).fetchone()['available']


def test_verified_share_returns_to_existing_search_job(monkeypatch):
    drive=uuid.UUID(source('openlist',root='/drive'))
    feed=uuid.uuid4()
    entry_id=uuid.uuid4()
    job=workflow.create_job('影片',IDENT,context={'dian_feed_id':str(feed),'expected':[],'manual_run':True})
    settings={'intake_job_id':str(job['id']),'target_account':str(drive),'auto_import':True,'share_intake':True,
              'intake_scan_complete':True,'destination_path':'/drive/inbox'}
    secret=seal({'source_path':'/drive/test.mkv','source_hash':'a'*40})
    with db.tx() as c:
        c.execute("INSERT INTO feeds(id,name,kind,secret,config) VALUES(%s,'Test','share','',%s)",(feed,Jsonb(settings)))
        c.execute("INSERT INTO feed_entries(id,feed_id,fingerprint,title,size,state,identity,secret) VALUES(%s,%s,'seen','test.mkv',100,'transferring',%s,%s)",(entry_id,feed,Jsonb(IDENT),secret))
        entry=c.execute('SELECT * FROM feed_entries WHERE id=%s',(entry_id,)).fetchone()
    monkeypatch.setattr(feeds,'OpenList',lambda row:SimpleNamespace(stat=lambda path:{'size':100,'hashinfo':{'sha1':'a'*40}}))
    assert feeds.transfer_entry(entry|{'config':settings,'kind':'share','feed_name':'Test'})
    files=workflow.transferred_share_files(job)
    with db.tx() as c:
        linked=c.execute('SELECT state,job_id FROM feed_entries WHERE id=%s',(entry_id,)).fetchone()
        assert linked=={'state':'transferred','job_id':job['id']}
        assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==1
    assert len(files)==1 and files[0]['path']=='/drive/inbox/test.mkv'


def test_notify_new_import_excludes_existing_collection_root():
    changes=[]
    library={'paths':['/media/jianwei/catalog/movies']}
    folder=config.ROOT/'library/catalog/movies'
    workflow.notify_new_files(SimpleNamespace(changed=changes.extend),library,[folder/'Example/movie.strm'],[folder])
    assert changes==['/media/jianwei/catalog/movies/Example/movie.strm','/media/jianwei/catalog/movies/Example']


def test_mteam_search_only_and_fallback_honor_explicit_storage():
    row={'kind':'mteam','enabled':True,'config':{'search_only':True,'torrent_storage_fallback':'upload_then_delete'}}
    assert sources.reason(row)
    row['config']['search_only']=False
    assert not sources.reason(row)
    assert sources.delivery_mode(row,{}, {'mode':'cloud_direct','_storage_inherited':True})=='upload_then_delete'
    assert sources.delivery_mode(row,{}, {'mode':'cloud_direct','_storage_inherited':False}) is None
    assert sources.delivery_mode(row,{}, {'mode':'local','_storage_inherited':False})=='local'
