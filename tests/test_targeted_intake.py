import uuid
from types import SimpleNamespace

from psycopg.types.json import Jsonb

from orchestrator import config, db, feeds, sources, workflow
from orchestrator.security import seal
from test_sources_and_retention import source
from test_workflow import IDENT, isolated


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
