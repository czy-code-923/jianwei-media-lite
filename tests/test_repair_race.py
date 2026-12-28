"""A refreshed source and a newer repair always win over a stale absence."""
import pytest
from psycopg.types.json import Jsonb

from orchestrator import background_budget,db,feeds,path_repair as repair,primary_lifecycle,reconcile
from orchestrator.adapters import Deferred,UpstreamError
from test_automation import row
from test_path_repair import fixture,missing_drive,SHA
from test_workflow import isolated


def queued(rid):
    with db.tx() as c:
        return c.execute('SELECT * FROM resource_repairs WHERE resource_id=%s',(rid,)).fetchone()


def unexpected(*args,**kwargs):
    pytest.fail('a stale or already confirmed task must not perform this operation')


@pytest.mark.parametrize('recycled',[False,True])
def test_reobserved_file_rejects_both_absence_proofs_and_discards_cached_results(tmp_path,monkeypatch,recycled):
    rid,task,account,mapping=fixture(tmp_path)
    with db.tx() as c:
        c.execute("""UPDATE resources SET available=true,missing_since=NULL,provider_file_id='12',
                     last_seen_at=now()-interval '1 day' WHERE id=%s""",(rid,))
    before=row(rid)
    def reobserve():
        with db.tx() as c:
            reconcile.observed(c,account,before['path'],{'id':'12','size':100,'sha1':SHA})
    class Native:
        addition={}
        def __init__(self,*args):pass
        def request(self,method,path,**kwargs):
            if path=='/files/get_info' and recycled:
                reobserve()
                return {'data':[{'fid':'12','aid':120}]}
            return {'data':[],'count':0}
    def refresh(*args):
        assert not recycled
        reobserve()
        return {'total':0,'content':[]}
    monkeypatch.setattr(feeds,'Share115',Native)
    monkeypatch.setattr(repair,'OpenList',lambda account:None)
    monkeypatch.setattr(repair,'refresh_parent',refresh)
    monkeypatch.setattr(primary_lifecycle,'confirmed_missing',unexpected)
    monkeypatch.setattr(repair,'notify',unexpected)
    with pytest.raises(Deferred):repair.perform(task,before,account)
    after=row(rid)
    assert after['mapping_version']==before['mapping_version'] and after['last_seen_at']>before['last_seen_at']
    assert after['available'] and after['missing_since'] is None and mapping.is_file()
    retry=queued(rid)
    assert not {'absence','candidate','provider_deleted','stable_id_missing','refreshed'}.intersection(retry['context'])
    # A transport failure on retry cannot revive a failed absence checkpoint.
    def offline(*args,**kwargs):raise UpstreamError('offline',503)
    monkeypatch.setattr(Native,'request',offline)
    with pytest.raises(UpstreamError):repair.perform(retry,after,account)
    assert row(rid)['available'] and mapping.is_file()


@pytest.mark.parametrize('still_marked',[True,False])
def test_absence_retry_never_turns_an_available_file_back_off(tmp_path,monkeypatch,still_marked):
    rid,task,account,mapping=fixture(tmp_path)
    task['context'].update(absence=True,provider_deleted=True)
    with db.tx() as c:
        c.execute('UPDATE resources SET available=true,missing_since=CASE WHEN %s THEN now() END WHERE id=%s',
                  (still_marked,rid))
    monkeypatch.setattr(repair,'OpenList',unexpected)
    monkeypatch.setattr(primary_lifecycle,'confirmed_missing',unexpected)
    monkeypatch.setattr(repair,'hide_mapping',unexpected)
    current=row(rid)
    assert current['mapping_version']==task['context']['observed_version']
    assert repair.perform(task,current,account)=='completed'
    assert row(rid)['available'] and mapping.is_file()


def test_preconfirmed_directory_retries_isolation_without_cloud_or_cascade(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    task['context']['absence']=True
    notices=[]
    def notify(path,kind):
        notices.append(kind)
        if len(notices)==1:raise Deferred('Emby busy',retry_after=15)
    monkeypatch.setattr(repair,'OpenList',unexpected)
    monkeypatch.setattr(primary_lifecycle,'confirmed_missing',unexpected)
    monkeypatch.setattr(repair,'notify',notify)
    before=row(rid)
    with pytest.raises(Deferred):repair.perform(task,before,account)
    assert not mapping.exists()
    assert repair.perform(task,row(rid),account)=='missing'
    assert notices==['Deleted','Deleted'] and row(rid)['mapping_version']==before['mapping_version']


@pytest.mark.parametrize('late_error',[True,False])
def test_reappearance_during_emby_notice_preserves_queued_restore(tmp_path,monkeypatch,late_error):
    rid,task,account,mapping=fixture(tmp_path)
    original=mapping.read_bytes()
    old=row(rid)
    with db.tx() as c:
        c.execute('UPDATE resource_repairs SET context=%s WHERE resource_id=%s',
                  (Jsonb(task['context']|{'absence':True}),rid))
    notices=[]
    def notify(path,kind):
        notices.append(kind)
        if kind=='Deleted':
            with db.tx() as c:
                reconcile.observed(c,account,old['path'],{'size':100,'sha1':SHA})
            if late_error:raise UpstreamError('notification failed',503)
    monkeypatch.setattr(background_budget,'busy',lambda **kwargs:False)
    monkeypatch.setattr(repair,'OpenList',unexpected)
    monkeypatch.setattr(repair,'notify',notify)
    assert repair.one()
    new=queued(rid)
    assert new['state']=='queued' and new['context']['applied'] and new['lease_until'] is None
    assert new['attempts']==0 and row(rid)['available']
    assert repair.one()
    assert notices==['Deleted','Created'] and mapping.read_bytes()==original
    assert queued(rid)['state']=='completed' and 'mapping_quarantine' not in row(rid)['labels']


def test_replaced_task_rolls_back_resource_update_with_checkpoint(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    with db.tx() as c:c.execute('UPDATE resources SET available=true,missing_since=NULL WHERE id=%s',(rid,))
    before=row(rid)
    def replaced(*args):
        with db.tx() as c:
            c.execute("UPDATE resource_repairs SET context=%s WHERE resource_id=%s",(Jsonb({'applied':True}),rid))
        return {'total':0,'content':[]}
    missing_drive(monkeypatch)
    monkeypatch.setattr(background_budget,'busy',lambda **kwargs:False)
    monkeypatch.setattr(repair,'refresh_parent',replaced)
    monkeypatch.setattr(repair,'notify',unexpected)
    assert repair.one()
    assert row(rid)['available'] and row(rid)['mapping_version']==before['mapping_version']
    assert mapping.is_file() and queued(rid)['context']=={'applied':True}


@pytest.mark.parametrize('entries',[[{}],[{'name':'other'},{'name':'other'}],[{'name':'../other'}]])
def test_malformed_snapshot_does_not_prove_absence(tmp_path,monkeypatch,entries):
    rid,task,account,mapping=fixture(tmp_path)
    missing_drive(monkeypatch,{'total':len(entries),'content':entries})
    monkeypatch.setattr(repair,'notify',unexpected)
    with pytest.raises(UpstreamError):repair.perform(task,row(rid),account)
    assert mapping.is_file() and not queued(rid)['context'].get('absence')
