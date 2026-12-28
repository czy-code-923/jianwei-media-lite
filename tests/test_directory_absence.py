from hashlib import sha256
import uuid
from psycopg.types.json import Jsonb
from orchestrator import db, directory_checks as checks, path_repair, reconcile, scan_schedule, indexer
from orchestrator.adapters import CloudObjectMissing
from test_workflow import isolated
from test_automation import resource, row
from test_sources_and_retention import source

PARENT='/drive/shows'
SHOW=PARENT+'/Example'
IDENT={'source':'tmdb','media_id':123,'media_type':'tv','season':1,'episode':1}


def setup_drive():
    cid=source('openlist',root='/drive')
    with db.tx() as c:
        for folder in ['/drive',PARENT,SHOW]:
            c.execute("""INSERT INTO index_cursors(connector_id,path,last_success,next_run)
                VALUES(%s,%s,now()-interval '1 day',now()+interval '1 hour')""",(cid,folder))
    return cid


def seen(*names):
    return {sha256(n.encode()).hexdigest() for n in names}


def test_disappeared_tree_cross_check_and_persistent_batches(tmp_path,monkeypatch):
    cid=setup_drive()
    mapping=tmp_path/'library'/'Example'/'one.strm'
    mapping.parent.mkdir(parents=True)
    mapping.write_text('reference')
    ids=[resource(SHOW+'/S01/'+str(i)+'.mkv',IDENT,cid,('%040x'%i),mapped=i==0,
                  labels={'library_path':str(mapping)} if i==0 else {}) for i in range(55)]
    sibling=resource(SHOW+'2/some.mkv',IDENT,cid)
    mirror=resource(SHOW+'/见微副本/1.mkv',IDENT,cid)
    with db.tx() as c:
        for i,rid in enumerate(ids[:2]):
            ctx={'automatic_origin':True,'files':[{'id':str(rid)}]}
            c.execute("""INSERT INTO jobs(id,asset_key,state,title,identity,policy,context)
                VALUES(%s,%s,'importing','episode','{}',%s,%s)""",(uuid.uuid4(),'asset@resource:'+str(rid),
                Jsonb({'_request_origin':True} if i else {}),Jsonb(ctx)))
        checks.not_found(c,cid,SHOW,'/drive')
        assert c.execute('SELECT refresh_requested_at FROM index_cursors WHERE path=%s',(PARENT,)).fetchone()['refresh_requested_at']
    assert not checks.one()
    with db.tx() as c:
        checks.snapshot(c,cid,PARENT,seen('Other','Example2'),c.execute('select now() as t').fetchone()['t'],fresh=True)
    for n in (20,40,55):
        assert checks.one()
        with db.tx() as c:
            assert c.execute("select count(*) n from resources where not available").fetchone()['n']==n
            c.execute("update directory_checks set next_run=now()")
    assert not checks.one()
    assert row(sibling)['available'] and row(mirror)['available']
    with db.tx() as c:
        assert {j['state'] for j in c.execute('select state from jobs')}=={'cancelled','importing'}
    sent=[]
    monkeypatch.setattr(path_repair,'notify',lambda path,kind:sent.append(kind))
    assert path_repair.one(directory_only=True)
    assert not mapping.exists() and sent==['Deleted']
    with db.tx() as c:
        reconcile.observed(c,{'id':cid},PARENT+'/Renamed/one.mkv',{'size':100,'sha1':'0'*40})
    assert path_repair.one()
    assert row(ids[0])['available'] and row(ids[0])['emby_item_id']=='native'
    assert mapping.read_text()=='reference' and sent==['Deleted','Created']


def test_empty_stale_or_reappeared_parent_does_not_withdraw():
    cid=setup_drive()
    rid=resource(SHOW+'/1.mkv',IDENT,cid)
    with db.tx() as c:
        now=c.execute('select now() as t').fetchone()['t']
        checks.not_found(c,cid,SHOW,'/drive')
        checks.snapshot(c,cid,PARENT,set(),now,fresh=True)
        checks.snapshot(c,cid,PARENT,seen('Other'),now,fresh=False)
    assert not checks.one()
    with db.tx() as c:
        checks.snapshot(c,cid,PARENT,seen('Other'),now,fresh=True)
        checks.snapshot(c,cid,PARENT,seen('Other','Example'),now,fresh=True)
    assert not checks.one() and row(rid)['available']


def test_paced_cursor_checks_complete_pages_and_skips_newer_observation(monkeypatch):
    cid=setup_drive()
    one=resource(SHOW+'/1.mkv',IDENT,cid)
    two=resource(SHOW+'/2.mkv',IDENT,cid)
    pages=[]
    class Drive:
        def __init__(self,account):pass
        def list(self,path,page,**kwargs):
            pages.append((path,page,kwargs.get('refresh')))
            if path==SHOW:raise CloudObjectMissing()
            return {'total':101,'content':[{'name':str(x)} for x in (range(100) if page==1 else [100])]}
    monkeypatch.setattr(indexer,'OpenList',Drive)
    with db.tx() as c:checks.request(c,cid,SHOW)
    for step in range(3):
        with db.tx() as c:
            c.execute("delete from settings where key='scan_account_budget'")
            if step==2:c.execute("update index_cursors set next_run=now() where path=%s",(PARENT,))
        assert indexer.one()
        if step<2:assert not checks.one()
    assert pages==[(SHOW,1,True),(PARENT,1,True),(PARENT,2,None)]
    with db.tx() as c:c.execute('update resources set last_seen_at=now() where id=%s',(two,))
    assert checks.one()
    assert not row(one)['available'] and row(two)['available']


def test_system_proxy_transfer_is_not_viewing_but_real_proxy_still_pauses():
    from orchestrator import background_budget
    cid=setup_drive()
    with db.tx() as c:
        c.execute("""INSERT INTO proxy_transfers(id,connector_id,viewer,expires_at,system_probe)
            VALUES(%s,%s,'system',now()+interval '30 seconds',true)""",(uuid.uuid4(),cid))
        assert not background_budget.playback_active(c)
        c.execute("UPDATE proxy_transfers SET system_probe=false")
        assert background_budget.playback_active(c)


def test_season_updates_merge_and_validate_only_that_season(tmp_path,monkeypatch):
    from orchestrator import adapters
    cid=setup_drive()
    source('emby')
    path=tmp_path/'library'/'Example'/'test.strm'
    path.parent.mkdir(parents=True)
    rid=resource(SHOW+'/1.mkv',IDENT,cid,mapped=True,labels={'library_path':str(path),'mapping_parent_id':'season'})
    with db.tx() as c:
        c.execute('update resources set available=false,missing_since=now() where id=%s',(rid,))
    calls=[]
    class Native:
        def __init__(self,*a):pass
        def api(self,verb,url,**kwargs):
            calls.append((verb,url))
            return self
        def json(self):return {'Items':[{'Type':'Season','Id':'season'}]}
    monkeypatch.setattr(adapters,'Emby',Native)
    for _ in range(4):path_repair.notify(path,'Deleted')
    with db.tx() as c:
        assert c.execute('update season_rechecks set next_run=now()').rowcount==1
    assert path_repair.recheck_season()
    assert not path_repair.recheck_season()
    assert calls.count(('POST','/Items/season/Refresh'))==2
