import uuid
from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from orchestrator import db, sources, feeds, media, dianying
from orchestrator.adapters import Deferred
from test_workflow import isolated
from test_sources_and_retention import source
from test_dec11_budgets import provider

@pytest.fixture
def fake_site(monkeypatch):
    # The ledger tests have no network dependency.
    monkeypatch.setattr('orchestrator.adapters.endpoint',lambda url,*args:url)
    return provider()


TV={'source':'tmdb','media_id':236534,'media_type':'tv','season':1,'episode':115}

def card(sid,id,scope,unlocked):
    return {'source':sid,'kind':'cloud_share','id':id,'size':1200000,'seeders':1,'dian_scope':scope,
        'title':'牧神记 (2024) '+scope+' 2160p','dian_cost':5,'dian_unlocked':unlocked}

@pytest.mark.parametrize('leaf', ['牧神记 - S01E115 - 第115集.4K.HEVC.mp4','牧神记115.mp4','牧神记 115 4K.mkv',
    '牧神记.115.2160p.mkv','牧神记第115集4K.mkv','115 4K.mkv','牧神记.S01E115.mkv'])
def test_only_bound_leaf(leaf):
    feed={'kind':'share','name':'牧神记','config':{'title_hint':'牧神记','dian_candidate':{'id':'x'},
          'identity':TV|{'episode_start':115,'episode_end':115},'collection_only':True}}
    assert feeds.entry_identity(feed,'牧神记 - S01E104 - 第104集.mp4 etc 12 files/'+leaf)==TV

def test_conflicts_do_not_transfer():
    feed={'kind':'share','name':'牧神记','config':{'title_hint':'牧神记','dian_candidate':{'id':'x'},
          'identity':TV|{'episode_start':115,'episode_end':115},'collection_only':True}}
    for leaf in ['牧神记.S01E114.mkv','牧神记.S02E115.mkv','别的剧.S01E115.mkv','牧神记 S01E115 - 第112集.mp4',
                 '牧神记.S01E115-E117.mkv','牧神记.2160p.mkv','牧神记.114.4K.mkv','牧神记[tmdb-123].S01E115.mkv']:
        assert not feeds.entry_identity(feed,leaf),leaf

@pytest.mark.parametrize('origin', ['follow','request','search'])
def test_unlocked_missing_episode_can_find_locked_release(origin,monkeypatch):
    sid=source('dianying',allow_unlock=True)
    stale=card(sid,'a','第1季 · 第1-114集',True)
    stale2=card(sid,'b','第1季',True)
    single=card(sid,'c','第1季 · 第115集',False)
    pack=card(sid,'d','第1季 · 第104-115集',False)
    pack.update(dian_raw_title='牧神记 - S01E104 - 第104集.4K.HEVC.mp4 etc 12 files')
    monkeypatch.setattr(sources,'acquired_collections',lambda *a:[stale,stale2])
    monkeypatch.setattr(sources,'query',lambda *a:[stale,single,pack])
    policy={'mode':'cloud_direct','source_mode':'only','site_ids':[sid],'quality':'highest','_prefer_large_release':True}
    if origin=='follow':policy['_subscription_id']='fixture'
    if origin=='request':policy['_request_origin']=True
    def matches(p,excluded=(stale2,)):
        return [x['id'] for x in sources.collect(TV,'牧神记',['牧神记'],p,rejected=[sources.fingerprint(x) for x in excluded],browse_only=origin=='search')]
    assert set(matches(policy))=={'c','d'}
    assert matches(policy,[stale2,single])==['d']
    assert matches(policy,[stale2,pack])==['c']
    assert matches(policy|{'_dian_existing_only':True})==[]
    assert matches(policy,[])[0] in ('c','d')

def test_browser_deferred_is_not_negative_search(monkeypatch):
    sid=source('dianying',allow_unlock=True)
    def unavailable(*args):raise Deferred('共享内存预算不足',retry_after=60)
    monkeypatch.setattr(sources,'query',unavailable)
    with pytest.raises(Deferred,match='共享内存') as err:sources.collect(TV,'牧神记',['牧神记'],{})
    assert err.value.retry_after==60
    with pytest.raises(HTTPException) as e:sources.collect(TV,'牧神记',['牧神记'],{},browse_only=True)
    assert e.value.status_code==503
    monkeypatch.setattr(sources,'acquired_collections',lambda *a:[card(sid,'a','第1季 · 第104-115集',True)])
    assert sources.collect(TV,'牧神记',['牧神记'],{'_prefer_large_release':True})[0]['id']=='a'

def test_window_refreshes_one_cache_for_all_episodes(monkeypatch):
    sid=source('dianying',allow_unlock=True,poll_seconds=1800)
    row=sources.catalog()[sid];seen=[]
    monkeypatch.setattr(sources,'adapter',lambda r:SimpleNamespace(search=lambda *a:seen.append(1) or []))
    options={'_subscription_id':'fixture','_follow_poll_seconds':600}
    sources.query(row,TV,'牧神记',{})
    with db.tx() as c:c.execute("update source_search_cache set fetched_at=now()-interval '11 minutes'")
    sources.query(row,TV,'牧神记',options)
    sources.query(row,TV|{'episode':116},'牧神记',options)
    assert len(seen)==2

def test_paced_probe_preserves_budget_and_rechecks_on_acquisition(monkeypatch,fake_site):
    p=fake_site;actions=[]
    def browse(action,ident,**kwargs):
        actions.append(action)
        if action=='probe':
            with db.tx() as c:c.execute("UPDATE connectors SET next_allowed=now()+interval '60 seconds' WHERE id=%s",(p.row['id'],))
            return {'candidate':'episode','unlocked':False,'cost':5}
        assert kwargs['allow_unlock'] and kwargs['max_points']==5
        return {'url':'https://115cdn.com/s/fixture?password=abcd','new_unlock':True,'paid_points':5}
    monkeypatch.setattr(p,'browser',browse)
    entry=card(str(p.row['id']),'episode','第1季 · 第115集',False)
    for _ in range(2):
        with pytest.raises(Deferred,match='请求间隔'):p.acquire(entry,TV)
    assert actions==['probe'] and dianying.budget(p.row)['points']==0
    with db.tx() as c:c.execute("UPDATE connectors SET next_allowed=now() WHERE id=%s",(p.row['id'],))
    assert p.acquire(entry,TV)==p.acquire(entry,TV)
    assert actions==['probe','acquire'] and dianying.budget(p.row)['points']==5

def test_browser_busy_before_purchase_is_not_a_charge(monkeypatch,fake_site):
    p=fake_site
    def browse(action,*args,**kwargs):
        if action=='probe':return {'unlocked':False,'cost':5}
        raise dianying.BrowserWaiting('浏览器忙',retry_after=60)
    monkeypatch.setattr(p,'browser',browse)
    with pytest.raises(Deferred):p.acquire({'id':'x'},TV)
    assert dianying.budget(p.row)['points']==0

def test_busy_while_playing_defers_before_reclaim(monkeypatch):
    from orchestrator import background_budget,api
    monkeypatch.setenv('JW_RESOURCE_SHARED','1')
    monkeypatch.delenv('JW_TEST_MODE')
    monkeypatch.setattr(background_budget,'playback_active',lambda:True)
    monkeypatch.setattr(api,'control',lambda *args:pytest.fail('reclaim while playing'))
    with pytest.raises(dianying.BrowserWaiting,match='播放优先'):
        dianying.prepare_browser()


def test_no_reclaim_when_telemetry_or_swap_unavailable(tmp_path):
    pytest.importorskip('fcntl')
    from scripts import manager
    emby=tmp_path/'emby';emby.mkdir()
    assert not manager.collector_headroom(tmp_path,emby,lambda:True)
    (emby/'memory.reclaim').write_text('')
    (tmp_path/'memory.swap.max').write_text('max')
    assert not manager.collector_headroom(tmp_path,emby,lambda:True)
    assert (tmp_path/'memory.swap.max').read_text()=='max'
    assert manager.browser_available(1200*2**20,1117*2**20,594*2**20,381*2**20)==432*2**20
    assert manager.browser_available(1200*2**20,1117*2**20,150*2**20,381*2**20)==22*2**20


def test_173_all_card_variants_while_old_pack_stops_at_172(monkeypatch,fake_site):
    from orchestrator import dian_browser as reader
    movie={'source':'tmdb','media_type':'tv','media_id':223911,'season':1,'episode':173}
    cards=[]
    for raw,end,size,price in [('S01E01等173个文件','1-173','221.25',10),('','173','1.22',4),
            ('Renegade.Immortal.S01E173.2023.2160p.TX.WEB-DL.H.265.DDP2.mkv','173','1.2',5)]:
        label='第1季 · 第 '+end+' 集'
        cards.append(reader.card_value({'text':f'作者\n{raw}\n{label}\n115\n4K\n{size} GB\n获取',
            'titles':[raw] if raw else [],'unlocked':False,'cost':str(price)}))
    monkeypatch.setattr(fake_site,'browser',lambda *args:{'items':cards,'title':'仙逆 (2023)'})
    results=fake_site.search(movie,'仙逆')
    assert len(results)==3
    assert [media.candidate_scope(x).get('pack') for x in results]==[True,False,False]
    assert all(media.matches(x,movie,['仙逆']) for x in results)
    assert all(not media.matches(x,movie|{'episode':174},['仙逆']) for x in results)
    assert not media.matches(results[0]|{'dian_scope':'第1季 · 第 1-172 集','dian_unlocked':True},movie,['仙逆'])
    for row in results:
        feed={'kind':'share','name':'仙逆','config':{'title_hint':'仙逆','dian_candidate':row,
            'identity':movie|{'episode_start':173,'episode_end':173},'collection_only':True}}
        assert feeds.entry_identity(feed,'Renegade.Immortal.S01E173.2023.2160p.TX.WEB-DL.H.265.DDP2.mkv')==movie
        assert not feeds.entry_identity(feed,'仙逆.S01E172.4K.mkv')


def test_fallback_range_inherits_confirmation_and_only_missing(monkeypatch):
    from orchestrator import workflow
    scope={k:v for k,v in TV.items() if k!='episode'}
    parent=workflow.create_job('牧神记',scope|{'episode_start':114,'episode_end':115},
        {'collection_only':True},context={'expected':[114,115],'selected_candidate':card('s','c','第1季 · 第114-115集',True),
        'search_result_id':'fixture','execution_confirmed':True,'dian_existing_only':True})
    job=workflow.claim('selected')
    assert job['id']==parent['id']
    monkeypatch.setattr(workflow,'transition',lambda *a,**kw:None)
    workflow.retry_share_source(job,'缺集',partial=True)
    workflow.advance_episode_range(job,[{'name':'牧神记.S01E114.mkv'}])
    with db.tx() as c:
        children=c.execute('SELECT identity,context FROM jobs WHERE id<>%s',(parent['id'],)).fetchall()
    assert len(children)==1 and children[0]['identity']['episode']==115
    ctx=children[0]['context']
    assert ctx['confirm_new_unlock'] and ctx['dian_existing_only'] and not ctx.get('execution_confirmed')


def test_resume_after_poll_expiry_checks_scope_and_current_rules():
    sid=source('dianying',allow_unlock=True)
    pending=card(sid,'a','第1季 · 第115集',False)
    policy={'mode':'cloud_direct','site_ids':[sid],'source_mode':'only'}
    assert sources.resume_dian(pending,TV,['牧神记'],policy,[])==[pending]
    assert not sources.resume_dian(pending,TV|{'episode':116},['牧神记'],policy,[])
    assert not sources.resume_dian(pending,TV,['牧神记'],policy,[sources.fingerprint(pending)])
    assert not sources.resume_dian(pending,TV,['牧神记'],policy|{'_dian_existing_only':True},[])
    with db.tx() as c:c.execute('UPDATE connectors SET enabled=false WHERE id=%s',(sid,))
    assert not sources.resume_dian(pending,TV,['牧神记'],policy,[])


def test_unknown_pack_relocked_during_probe_never_charged(monkeypatch,fake_site):
    candidate=card(str(fake_site.row['id']),'unknown','第1季',True)
    monkeypatch.setattr(fake_site,'checked_card',lambda *a:{'unlocked':False,'cost':4})
    monkeypatch.setattr(fake_site,'browser',lambda *a,**kw:pytest.fail('unexpected purchase'))
    season={k:v for k,v in TV.items() if k!='episode'}
    for requested in [season,season|{'episode_start':101,'episode_end':115}]:
        with pytest.raises(dianying.CandidateChanged):fake_site.acquire(candidate,requested)
        assert not media.matches(candidate|{'dian_unlocked':False},requested,['牧神记'])
    assert dianying.budget(fake_site.row)['points']==0
