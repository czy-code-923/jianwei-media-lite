import uuid
from concurrent.futures import ThreadPoolExecutor
import pytest
from psycopg.types.json import Jsonb
from orchestrator import db,pt_accounting
from orchestrator.adapters import Deferred
from test_workflow import isolated

def source(**settings):
    with db.tx() as c:return c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'mteam','fixture',true,%s) RETURNING *",(uuid.uuid4(),Jsonb({'download_cost_mode':'budget','metered_daily_gb':1,**settings}))).fetchone()

def test_seedbox_promotion_exclusion_and_unknown_discount_are_conservative():
    row=source(seedbox_accounting=True,download_cost_mode='free_only')
    candidate={'discount':'FREE','size':123}
    assert pt_accounting.estimate(row,candidate)['factor']==1
    assert pt_accounting.blocked_reason(row,candidate)
    normal=source(download_cost_mode='free_only')
    assert not pt_accounting.blocked_reason(normal,candidate)
    assert pt_accounting.blocked_reason(normal,{'size':123})
    assert pt_accounting.blocked_reason(normal,candidate|{'discount_until':1})

def test_linked_rss_and_api_share_atomic_budget():
    row=source()
    rss={'id':uuid.uuid4(),'kind':'rss','config':{'download_site_id':str(row['id'])}}
    def admit(index):
        try:pt_accounting.admit({'id':uuid.uuid4()},rss if index%2 else row,{'discount':'NORMAL'},400*1024**2);return True
        except Deferred:return False
    with ThreadPoolExecutor(max_workers=5) as pool:results=list(pool.map(admit,range(5)))
    assert sum(results)==2
    assert pt_accounting.usage(row['id'])['estimated_bytes']==800*1024**2

def test_reservation_is_idempotent_and_independent_for_changed_site():
    a=source();b=source();job={'id':uuid.uuid4()}
    for _ in range(3):pt_accounting.admit(job,a,{'discount':'NORMAL'},100)
    assert pt_accounting.usage(a['id'])['tasks']==1
    pt_accounting.admit(job,b,{'discount':'NORMAL'},200)
    assert pt_accounting.usage(b['id'])['estimated_bytes']==200
    with db.tx() as c:c.execute("UPDATE pt_download_reservations SET job_key=job_key||':older',created_at=now()-interval '2 days'")
    pt_accounting.admit(job,a,{'discount':'NORMAL'},300)
    assert pt_accounting.usage(a['id'])['estimated_bytes']==300

def test_zero_budget_and_actual_ratio_floor_prevent_admission(monkeypatch):
    row=source(metered_daily_gb=0)
    with pytest.raises(Deferred):pt_accounting.admit({'id':uuid.uuid4()},row,{'discount':'NORMAL'},1)
    row=source(ratio_auto=True,ratio_floor=1.5)
    monkeypatch.setattr(pt_accounting,'refresh',lambda row:{'ratio':1.2,'allow_download':True})
    with pytest.raises(Deferred):pt_accounting.admit({'id':uuid.uuid4()},row,{'discount':'FREE'},1)
    assert pt_accounting.usage(row['id'])['tasks']==0


@pytest.mark.parametrize('manual,auto,sample,result',[
    (None,False,None,False),(1.24,False,None,False),(1.25,False,None,True),
    (None,True,1.24999,False),(None,True,1.25,True)])
def test_rn_ratio_floor_simulation(manual,auto,sample,result,monkeypatch):
    row=source(ratio_current=manual,ratio_auto=auto,ratio_floor=1.25,download_cost_mode='allow')
    monkeypatch.setattr(pt_accounting,'refresh',lambda _: {'ratio':sample,'allow_download':True})
    if result:
        assert pt_accounting.check_download(row,{'discount':'FREE'})['id']==row['id']
    else:
        with pytest.raises(Deferred,match='分享率'):pt_accounting.check_download(row,{'discount':'FREE'})
    fixture=row|{'config':row['config']|{'search_only':True}}
    with pytest.raises(Deferred,match='仅用于检索|分享率'):pt_accounting.check_download(fixture,{'discount':'FREE'})


def test_unknown_tracker_counters_fail_closed_and_verified_zero_is_distinct(monkeypatch):
    from orchestrator import adapters
    row=source(ratio_auto=True,ratio_floor=1.25)
    response={'allowDownload':True}
    class Tracker:
        def call(self,*args):return response
    monkeypatch.setattr(adapters,'adapter',lambda _:Tracker())
    with pytest.raises(Deferred,match='未返回可核实'):pt_accounting.check_download(row,{'size':1})
    response['memberCount']={'uploaded':0,'downloaded':0}
    assert pt_accounting.check_download(row,{'size':1})['id']==row['id']

def test_source_being_below_floor_does_not_hide_manual_search_results(monkeypatch):
    from orchestrator import sources
    row=source(ratio_current=None,ratio_floor=1.25,search_only=True)
    cid=str(row['id'])
    candidate={'id':'example','source':cid,'title':'Alien.1979.1080p','size':100,'seeders':3}
    monkeypatch.setattr(sources,'query',lambda *a:[candidate])
    identity={'source':'tmdb','media_type':'movie','media_id':348,'year':1979}
    assert not sources.collect(identity,'Alien',['Alien'],{})
    assert sources.collect(identity,'Alien',['Alien'],{},force_api=True,browse_only=True)==[candidate]
