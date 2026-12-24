import time,uuid
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from orchestrator import db,api,workflow,media,naming,automation,sources,recognition
from orchestrator.security import password_hash
from test_workflow import isolated,IDENT

def test_batch_purge_requires_confirmation_and_preserves_resources():
    api.app.dependency_overrides[api.admin]=lambda:None
    try:
        job=workflow.create_job('fixture',IDENT);rid=uuid.uuid4()
        with db.tx() as c:
            c.execute("UPDATE jobs SET state='cancelled',archived_at=now() WHERE id=%s",(job['id'],))
            c.execute("INSERT INTO resources(id,asset_key,path,size) VALUES(%s,'asset','/cloud/file',1)",(rid,))
        with TestClient(api.app) as client:
            body={'ids':[str(job['id'])],'action':'purge'};headers={'X-JW-Intent':'admin'}
            assert client.post('/api/batch/jobs',json=body,headers=headers).status_code==400
            result=client.post('/api/batch/jobs',json=body|{'confirm':'清理记录'},headers=headers)
            assert result.status_code==200 and result.json()['submitted']==1
        with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM resources').fetchone()['n']==1
    finally:api.app.dependency_overrides.clear()

@pytest.mark.parametrize('path,season,episode',[
 ('/cloud/日番/作品/第2期/作品 第十二話.mkv',2,12),
 ('/cloud/韩剧/작품/시즌 2/작품 제12화.mkv',2,12),
 ('/cloud/TV/Series/Season 02/Series.S02E12.mkv',2,12),
 ('/cloud/国漫/作品/第一季/作品 第一百六十九集.mkv',1,169),
 ('/cloud/TV/作品/Season ０２/作品.S０２E１２.mkv',2,12)])
def test_multilingual_path_recognition(path,season,episode):
    result=naming.parse(path)
    assert result['season']==season and result['episode']==episode,result
    assert naming.standard_name({'_title':'作品'},IDENT|{'media_type':'tv','season':season,'episode':episode},path).startswith('作品 - S%02dE%02d'%(season,episode))


def test_only_technical_filename_requires_independent_matching_folder_year():
    filename='2025.2160p.HDR.60FPS.WEB-DL.H265.10BIT.DDP.mp4'
    path=f'/115-nz/国产电影/黑楼惊魂 (2025) 悬疑惊悚/{filename}'
    parsed=naming.parse(path)
    assert (parsed['title'],parsed['file_title'],parsed['year'])==('黑楼惊魂','',2025)
    assert naming.file_evidence(path) is None
    assert naming.parse(path.replace('(2025)','(2024)'))['manual_reason']
    assert naming.file_evidence('/115-nz/Movies/1984.1984.1080p.mkv')['file_title']=='1984'

def test_automatic_batch_does_not_loop_on_ambiguous_filename():
    db.save_setting('system',{'paused':False});db.save_setting('automation',{'auto_import':True})
    rid=uuid.uuid4();cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'openlist','fixture',true)",(cid,))
        c.execute("INSERT INTO resources(id,connector_id,path,size,asset_key) VALUES(%s,%s,'/cloud/1234567890123456.mp4',10,'unknown')",(rid,cid))
    assert automation.one() and recognition.one()
    db.save_setting('automation_last_submit',0)
    assert not automation.one()
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==0
        assert c.execute("SELECT count(*) AS n FROM audit WHERE category='recognition_manual'").fetchone()['n']==1

def test_resume_requests_fresh_automatic_intake_without_replaying_reviewed_items():
    db.save_setting('system',{'paused':True,'timezone':'UTC'})
    db.save_setting('automation',{'auto_import':True})
    db.save_setting('automation_last_submit',int(time.time()))
    reviewed,new=uuid.uuid4(),uuid.uuid4()
    connector=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'openlist','fixture',true)",(connector,))
        c.execute("INSERT INTO resources(id,connector_id,path,size,asset_key) VALUES(%s,%s,'/cloud/review.mkv',10,'review'),(%s,%s,'/cloud/new.mkv',11,'new')",
                  (reviewed,connector,new,connector))
        c.execute("""UPDATE resources SET labels=jsonb_build_object('recognition',jsonb_build_object('state','manual'),
          'automation_snapshot',jsonb_build_array(path,size,provider_hash,identity,%s::int)) WHERE id=%s""",
                  (recognition.RECOGNITION_VERSION,reviewed))
    automation.intake_wake.clear()
    api.app.dependency_overrides[api.admin]=lambda:None
    try:
        with TestClient(api.app) as client:
            result=client.put('/api/settings',json={'system':{'paused':False}},headers={'X-JW-Intent':'admin'})
            assert result.status_code==200
            assert automation.intake_wake.is_set()
            assert db.system()['timezone']=='UTC'
            before=client.get('/api/automation/activity').json()['intake']
            assert before['eligible']==1 and before['review']==1
        assert automation.one(expedite=automation.intake_wake.is_set())
        with db.tx() as c:
            assert c.execute('SELECT ids FROM resource_automation').fetchone()['ids']==[str(new)]
    finally:
        automation.intake_wake.clear()
        api.app.dependency_overrides.clear()


def test_missing_movie_metadata_id_moves_to_review_instead_of_periodic_retry(monkeypatch):
    from orchestrator.adapters import MetadataIdentityMissing
    db.save_setting('system',{'paused':False});db.save_setting('automation',{'auto_import':True})
    rid,cid=uuid.uuid4(),uuid.uuid4()
    identity={'source':'tmdb','media_type':'movie','media_id':887766}
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'openlist','fixture',true)",(cid,))
        c.execute("INSERT INTO resources(id,connector_id,path,size,asset_key,identity) VALUES(%s,%s,'/cloud/feature.mkv',10,'old',%s)",
                  (rid,cid,Jsonb(identity)))
    def missing(*a,**kwargs):raise MetadataIdentityMissing('tmdb',identity['media_id'])
    monkeypatch.setattr(recognition,'queue_resource',missing)
    assert automation.one() and recognition.one()
    with db.tx() as c:
        row=c.execute('SELECT labels,identity FROM resources WHERE id=%s',(rid,)).fetchone()
        assert row['labels']['recognition']['state']=='manual'
        assert row['identity']==identity and '887766' in row['labels']['recognition']['reason']
        assert row['labels']['automation_snapshot'][-1]==recognition.RECOGNITION_VERSION
    assert not automation.one(expedite=True)


def test_rss_and_api_source_clocks_are_independent(monkeypatch):
    calls=[]
    class Adapter:
        def __init__(self,row):self.row=row
        def search(self,*args):calls.append(self.row['kind']);return [{'id':'cached'}]
    monkeypatch.setattr(sources,'adapter',Adapter)
    rss={'id':uuid.uuid4(),'kind':'rss'};token={'id':uuid.uuid4(),'kind':'mteam'}
    for row in (rss,token):
        assert sources.query(row,IDENT,'fixture',{'rss_interval_seconds':600,'api_interval_seconds':21600})
        assert sources.query(row,IDENT,'fixture',{'rss_interval_seconds':600,'api_interval_seconds':21600})
    assert calls==['rss','mteam']
    with db.tx() as c:
        c.execute("UPDATE source_search_cache SET expires_at=now()-interval '1 second' WHERE key=%s",(sources.digest('source-poll:'+str(rss['id'])+':rss'),))
    sources.query(rss,IDENT,'other fixture',{});sources.query(token,IDENT,'fixture',{})
    assert calls==['rss','mteam','rss']

def test_independent_backup_admin_password_change_and_revocation():
    db.save_setting('admin_username','owner');original=password_hash('OwnerFixturePassword!');db.save_setting('admin_hash',original)
    with db.tx() as c:c.execute('INSERT INTO administrators(username,password_hash) VALUES(%s,%s)',('backup',password_hash('BackupFixturePassword!')))
    with TestClient(api.app) as client:
        h={'X-JW-Intent':'admin'}
        assert client.post('/api/login',json={'username':'backup','password':'BackupFixturePassword!'},headers=h).status_code==200
        assert client.get('/api/security').json()['username']=='backup'
        assert client.put('/api/security/account',json={'username':'backup','password':'OwnerFixturePassword!','new_password':'ChangedFixturePassword!'},headers=h).status_code==403
        assert client.put('/api/security/account',json={'username':'backup','password':'BackupFixturePassword!','new_password':'ChangedFixturePassword!'},headers=h).status_code==200
        assert db.setting('admin_hash')==original
        assert client.post('/api/login',json={'username':'backup','password':'ChangedFixturePassword!'},headers=h).status_code==200
        with db.tx() as c:c.execute("UPDATE administrators SET enabled=false WHERE username='backup'")
        assert client.get('/api/security').status_code==401

def test_waiting_download_resumes_after_runtime_budget_increase(monkeypatch):
    from test_sources_and_retention import source,candidate
    sid=source();source('qbittorrent');source('emby')
    called=[]
    class Qb:
        def find(self,*a):return []
        def api(self,*a,**kw):return type('Response',(),{'json':lambda s:[{'state':'downloading'},{'state':'stoppedDL'},{'state':'queuedDL'}]})()
        def add(self,*a):called.append(a)
    class Site:
        def torrent(self,*a):return b'd4:infod6:lengthi100e4:name1:xee'
    monkeypatch.setattr(workflow,'adapter',lambda row:Qb() if row['kind']=='qbittorrent' else Site())
    job=workflow.create_job('fixture',IDENT,{'mode':'local','min_free_gb':5})
    with db.tx() as c:c.execute("UPDATE jobs SET state='downloading',context=%s WHERE id=%s",(Jsonb({'candidate':candidate(sid)}),job['id']))
    db.save_setting('automation',{'max_downloads':1})
    assert workflow.work_once('budget-test') and not called
    with db.tx() as c:waiting=c.execute('SELECT * FROM jobs WHERE id=%s',(job['id'],)).fetchone()
    assert waiting['state']=='downloading' and waiting['attempt']==0 and '空闲槽位' in waiting['last_error']
    api.app.dependency_overrides[api.admin]=lambda:None
    try:
        with TestClient(api.app) as client:
            response=client.put('/api/automation',json={'max_downloads':2},headers={'X-JW-Intent':'admin'})
            assert response.status_code==200
    finally:api.app.dependency_overrides.clear()
    assert workflow.work_once('budget-test') and len(called)==1

def test_disposable_download_cleanup_retains_seeding_and_requires_all_proofs(tmp_path,monkeypatch):
    import os
    from orchestrator import download_cleanup
    job=workflow.create_job('fixture',IDENT,{'retain_seeding':False});folder=tmp_path/'downloads'/str(job['id']);folder.mkdir();path=folder/'file.mp4';path.write_bytes(b'valid');old=time.time()-120;os.utime(path,(old,old))
    rid=uuid.uuid4();cid=uuid.uuid4();library=tmp_path/'file.strm';library.write_text('fixture');metadata=tmp_path/'meta';metadata.mkdir()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'openlist','fixture',true)",(cid,))
        c.execute("INSERT INTO resources(id,connector_id,asset_key,path,size,emby_item_id,verified_at,labels) VALUES(%s,%s,'fixture','/file.mp4',5,'13',now(),%s)",(rid,cid,Jsonb({'library_path':str(library),'metadata_path':str(metadata)})))
    class Cloud:
        def __init__(self,*a):pass
        def stat(self,*a):return {'size':5}
    monkeypatch.setattr(download_cleanup,'OpenList',Cloud)
    entry={'source':str(path),'id':rid}
    job['context']['seeding']=True
    assert download_cleanup.one_file(job,entry)=='retained_seeding_source' and path.exists()
    job['context']['seeding']=False
    assert download_cleanup.one_file(job,entry)=='deleted' and not path.exists()
    with db.tx() as c:assert c.execute('SELECT state FROM cleanup_receipts').fetchone()['state']=='deleted'

def test_failed_auto_match_backs_off_instead_of_creating_a_batch_each_minute(monkeypatch):
    db.save_setting('system',{'paused':False});db.save_setting('automation',{'auto_import':True})
    rid=uuid.uuid4();cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'openlist','fixture',true)",(cid,))
        c.execute("INSERT INTO resources(id,connector_id,path,size,asset_key) VALUES(%s,%s,'/cloud/fixture.mp4',10,'unknown')",(rid,cid))
    def fail(*a):raise ValueError('fixture unavailable')
    monkeypatch.setattr(recognition,'identify',fail)
    assert automation.one() and recognition.one()
    db.save_setting('automation_last_submit',0)
    assert not automation.one()

