import uuid
import pytest
from contextlib import contextmanager
from orchestrator import cloud_links,cloud_mirrors,feeds,db,adapters
from test_workflow import isolated
from test_dec07_features import account
from psycopg.types.json import Jsonb

def test_cold_native_lookup_is_foreground_but_background_lookup_stays_background(monkeypatch):
    from orchestrator.security import seal
    row=account();seen=[]
    class API:
        addition={'root_folder_id':'0'}
        def __init__(self,row,priority=False):seen.append(priority)
        def request(self,*args,**kw):return {'data':[{'fid':'123','n':'Movie.mp4','s':100,'sha':'a'*40,'pc':'abcdefghijklmnopq','aid':'1'}]}
    monkeypatch.setattr(cloud_mirrors,'Share115',API)
    monkeypatch.setattr(cloud_links,'download',lambda *args,**kw:seen.append(kw['priority']) or 'verified')
    resource={'id':uuid.uuid4(),'path':'/A/Movie.mp4','size':100,'provider_file_id':'123','provider_hash':'a'*40}
    assert cloud_links.resolve(resource,row,'player',priority=True)=='verified'
    assert seen==[True,True]
    seen.clear()
    assert cloud_links.resolve(resource|{'path':'/A/other/Movie.mp4'},row,'worker',priority=False)=='verified'
    assert seen==[False,False]

def test_missing_native_id_enters_path_repair_instead_of_account_circuit(monkeypatch):
    row=account()
    class API:
        def __init__(self,*args,**kw):pass
        def request(self,*args,**kw):return {'data':[]}
    monkeypatch.setattr(cloud_mirrors,'Share115',API)
    with pytest.raises(adapters.CloudObjectMissing):cloud_mirrors.file_info({'provider_file_id':'123'},row)
    with pytest.raises(adapters.CloudObjectMissing):
        with adapters.account_slot(row,'link'):raise adapters.CloudObjectMissing()
    with db.tx() as c:
        value=c.execute('SELECT failures,circuit_until FROM connectors WHERE id=%s',(row['id'],)).fetchone()
        assert value['failures']==0 and value['circuit_until'] is None


def test_prepared_direct_proof_is_bound_to_current_mapping_and_credential(monkeypatch):
    from orchestrator.security import seal
    row=account()
    rid=uuid.uuid4()
    with db.tx() as c:
        resource=c.execute("""INSERT INTO resources(id,asset_key,connector_id,path,size,provider_hash,provider_file_id)
            VALUES(%s,'fixture',%s,'/A/movie.mkv',100,%s,'123') RETURNING *""",(rid,row['id'],'a'*40)).fetchone()
    called=[]
    monkeypatch.setattr(cloud_mirrors,'file_info',lambda *a,**k:(None,'123',{'pc':'abcdefghijklm123'}))
    monkeypatch.setattr(cloud_links,'download',lambda *a,**k:called.append(a[1:3]) or 'verified')
    assert cloud_links.prepared(resource,row,'player') is None
    assert cloud_links.prepare_hint(resource,row)
    assert cloud_links.prepared(resource,row,'player')=='verified'
    assert cloud_links.prepared(resource|{'mapping_version':resource['mapping_version']+1},row,'player') is None
    assert cloud_links.prepared(resource,row|{'secret':seal({'something':'different'})},'player') is None
    cloud_links.queue_hint(resource,row,invalidate=True)
    assert cloud_links.prepared(resource,row,'player') is None
    assert called==[('123','abcdefghijklm123')]

def test_due_native_receipt_refresh_only_for_recently_played_media(monkeypatch):
    import time
    row=account()
    examined=[]
    def info(resource,*a,**k):
        examined.append(resource['emby_item_id'])
        return None,resource['provider_file_id'],{'pc':'abcdefghijklm123'}
    monkeypatch.setattr(cloud_mirrors,'file_info',info)
    from orchestrator import background_budget,records
    monkeypatch.setattr(background_budget,'busy',lambda:False)
    with db.tx() as c:
        c.execute("UPDATE connectors SET config=config||%s WHERE id=%s",(Jsonb({'native_id_links':True}),row['id']))
        for item in ('played','unplayed'):
            c.execute("""INSERT INTO resources(id,asset_key,connector_id,path,size,provider_hash,provider_file_id,
                emby_item_id,verified_at,labels) VALUES(%s,%s,%s,%s,100,%s,'123',%s,now(),%s)""",
                (uuid.uuid4(),item,row['id'],'/A/'+item+'.mkv','a'*40,item,
                 Jsonb({cloud_links.REFRESH_DUE:int(time.time())-10})))
        c.execute("INSERT INTO playback_starts(connector_id,item_id,created_at) VALUES(%s,'played',now()-interval '2 days')",(row['id'],))
        c.execute("INSERT INTO playback_starts(connector_id,item_id,created_at) VALUES(%s,'expired',now()-interval '4 days')",(row['id'],))
    records.maintain()
    with db.tx() as c:
        assert c.execute('SELECT item_id FROM playback_starts WHERE connector_id=%s',(row['id'],)).fetchall()==[{'item_id':'played'}]
    db.save_setting('playback_startup',{'warm_links':False})
    cloud_links.prepare_one()
    assert not examined
    db.save_setting('playback_startup',{'warm_links':True})
    cloud_links.prepare_one()
    cloud_links.prepare_one()
    assert examined==['played']
    with db.tx() as c:
        saved=c.execute("SELECT labels FROM resources WHERE emby_item_id='played'").fetchone()['labels']
    assert saved[cloud_links.REFRESH_DUE]>int(time.time())+4*3600
