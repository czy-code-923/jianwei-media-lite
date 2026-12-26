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
    assert cloud_links.prepared(resource|{'provider_file_id':'124'},row,'player') is None
    assert cloud_links.prepared(resource|{'provider_file_id':''},row,'player') is None
    assert cloud_links.prepared(resource|{'connector_id':uuid.uuid4()},row,'player') is None
    assert cloud_links.prepared(resource,row|{'config':row['config']|{'root':'/moved'}},'player') is None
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


def test_replica_reuses_only_fresh_native_identity_and_same_ua_range_proof(monkeypatch):
    from orchestrator import mirror_runtime,replicas
    from test_dec07_features import mapped
    from test_automation import row
    a,b=account('A'),account('B');rid=mapped(a);source=row(rid)
    task={'id':uuid.uuid4(),'source_id':rid,'target_id':b['id'],'state':'verifying','context':{'method':'share115','cloud_received':True,'target_cid':'123','remote_fid':'456','retention_days':1}}
    remote='/B/见微副本/'+str(task['id'])+'/'+source['path'].rsplit('/',1)[1]
    task['context']['native_copy_proof']=mirror_runtime.save_copy_proof(task,source,b,remote,'456')
    with db.tx() as c:c.execute("INSERT INTO replica_tasks(id,source_id,target_id,state) VALUES(%s,%s,%s,'verifying')",(task['id'],rid,b['id']))
    class Cloud:
        def __init__(self,*a):pass
        def stat(self,*a):pytest.fail('Fresh native hash/size receipt must avoid a duplicate stat')
        def link(self,path,ua):return adapters.VerifiedMediaURL('https://cdn.example.test/movie',source['size'],ua)
    monkeypatch.setattr(replicas,'OpenList',Cloud);monkeypatch.setattr(replicas,'endpoint',lambda *a:None)
    monkeypatch.setattr(replicas.httpx,'Client',lambda **kw:pytest.fail('Same-UA exact range proof already read the media byte'))
    replicas.step(task)
    with db.tx() as c:
        copy=c.execute('SELECT * FROM resources WHERE connector_id=%s AND path=%s',(b['id'],remote)).fetchone()
    assert copy['available'] and copy['provider_hash']==source['provider_hash'] and copy['verified_at']


@pytest.mark.parametrize('change',['none','credential','mapping','occupied','disabled'])
def test_native_replica_commits_only_to_current_target_and_gateway_version(monkeypatch,change):
    import time
    from orchestrator import mirror_runtime,replicas,gateway
    from orchestrator.security import seal,unseal
    from test_dec07_features import mapped
    from test_automation import row

    a,b=account('A'),account('B')
    rid=mapped(a);tid=uuid.uuid4();size=80*1024**3
    remote='/B/见微副本/'+str(tid)+'/Movie.mkv'
    client={'ua':'Player','viewer':'a'*64,'ip':'192.0.2.1','item_id':'native','at':int(time.time())}
    with db.tx() as c:
        c.execute('UPDATE resources SET size=%s,labels=%s WHERE id=%s',
                  (size,Jsonb({cloud_links.PENDING:1,cloud_links.REFRESH_DUE:2}),rid))
        b=c.execute('UPDATE connectors SET config=config||%s WHERE id=%s RETURNING *',
                    (Jsonb({'native_id_links':change!='disabled'}),b['id'])).fetchone()
        task=c.execute('INSERT INTO replica_tasks(id,source_id,target_id) VALUES(%s,%s,%s) RETURNING *',
                       (tid,rid,b['id'])).fetchone()
        if change=='occupied':
            c.execute("INSERT INTO resources(id,asset_key,connector_id,path,size) VALUES(%s,'other',%s,%s,%s)",
                      (uuid.uuid4(),b['id'],remote,size))
    source=row(rid)
    ctx=task['context']
    ctx.update(method='share115',remote=remote,cloud_received=True,target_cid='123',remote_fid='456',
               remote_pickcode='abcdefghijklm123',playback_client=seal(client))
    ctx['native_copy_proof']=mirror_runtime.save_copy_proof(task,source,b,remote,'456')
    replicas.update(task,'verifying',ctx)
    with db.tx() as c:
        task=c.execute('SELECT * FROM replica_tasks WHERE id=%s',(tid,)).fetchone()
    assert 'abcdefghijklm123' not in str(task['context'])
    calls=[]
    def download(account,fid,pc,name,total,ua,*,priority,**kwargs):
        assert (account['id'],fid,pc,name,total,priority)==(b['id'],'456','abcdefghijklm123','Movie.mkv',size,True)
        calls.append(ua)
        with db.tx() as c:
            if change=='credential':c.execute('UPDATE connectors SET secret=%s WHERE id=%s',(seal({}),b['id']))
            if change=='mapping':c.execute('UPDATE resources SET mapping_version=mapping_version+1 WHERE id=%s',(rid,))
        return adapters.VerifiedMediaURL('https://cdn.example.test/'+ua,total,ua)
    monkeypatch.setattr(cloud_links,'download',download)
    monkeypatch.setattr(replicas,'OpenList',lambda *_:None)
    monkeypatch.setattr(replicas,'endpoint',lambda *_:None)
    monkeypatch.setattr(gateway,'OpenList',lambda *_:pytest.fail('no OpenList fallback for verified copy'))
    if change in ('credential','mapping','occupied'):
        with pytest.raises(adapters.UpstreamError if change=='occupied' else adapters.Deferred):
            replicas.step(task)
    else:replicas.step(task)
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM lite_disk_reservations').fetchone()
        copy=c.execute('SELECT * FROM resources WHERE connector_id=%s',(b['id'],)).fetchone()
        hint=c.execute("SELECT key,value FROM source_search_cache WHERE key LIKE 'native-proof:%'").fetchone()
        if change!='none':
            assert not hint and not c.execute('SELECT 1 FROM link_cache').fetchone()
            if change=='occupied':assert copy['asset_key']=='other' and not copy['labels'] and not copy['verified_at']
            elif change=='disabled':assert copy['available'] and copy['verified_at']
            else:assert not copy
            return
    assert copy['provider_file_id']=='456' and copy['mapping_version']>1
    assert cloud_links.PENDING not in copy['labels'] and copy['labels'][cloud_links.REFRESH_DUE]>time.time()
    assert hint['key']=='native-proof:'+cloud_links.hint_scope(copy,b)
    assert 'abcdefghijklm123' not in hint['value'] and unseal(hint['value'])['pickcode']=='abcdefghijklm123'
    def play(ua):
        return gateway.choose('native',ua,client['ip'],client['viewer'],media_source_id='version',
                              delivery=True,route_mode='direct',connector_id=b['id'])
    first=play('Player')
    assert first['cache_hit'] and first['link_source']=='115-id' and calls==['Player']
    second=play('Other')
    assert not second['cache_hit'] and second['url'].endswith('/Other') and calls==['Player','Other']
