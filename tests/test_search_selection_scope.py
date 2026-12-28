import pytest

from orchestrator import db, management, media, sources
from orchestrator.security import unseal
from test_lite import household
from test_sources_and_retention import source
from test_workflow import isolated


TV={'media_type':'tv','source':'tmdb','media_id':236534,'season':1}


def card(label,raw='牧神记 S01E01.mp4 etc 115 files'):
    return {'id':'fixture','kind':'cloud_share','dian_unlocked':True,'dian_raw_title':raw,
            'dian_scope':label,'title':'牧神记 '+raw+' '+label+' 2160p','size':1000,'seeders':1}


@pytest.mark.parametrize('query,scope,selected',[
    ({},'第1季 · 第1-115集',{'episode_start':1,'episode_end':115}),
    ({'episode':115},'第1季 · 第1-115集',{'episode':115}),
    ({'episode_start':110,'episode_end':114},'第1季 · 第1-115集',{'episode_start':110,'episode_end':114}),
    ({'episode':115},'第1季 · 第1-99集、第112-115集',{'episode':115}),
])
def test_clicking_pack_never_expands_the_requested_scope(query,scope,selected):
    parsed=management.search_scope(card(scope))
    for only in (True,False):
        assert management.selected_identity(TV|query,parsed,collection_only=only)==TV|selected


def test_sparse_or_wrong_pack_does_not_create_a_continuous_range():
    scope=management.search_scope(card('第1季 · 第1-99集、第112-115集'))
    for query in ({},{'episode':110},{'season':2}):
        with pytest.raises(ValueError):
            management.selected_identity(TV|query,scope)
    assert management.selected_identity(TV|{'episode_start':112,'episode_end':115},scope)==TV|{'episode_start':112,'episode_end':115}


def test_explicit_season_search_uses_the_single_episode_from_a_pt_release():
    scope=management.search_scope({'title':'Show.S01E115.2160p.WEB-DL'})
    assert management.selected_identity(TV,scope)==TV|{'episode':115}
    with pytest.raises(ValueError):
        management.selected_identity(TV|{'episode':114},scope)


@pytest.mark.parametrize('query,release,only',[
    ({},card('第1季 · 第115集','牧神记 S01E115.mp4'),False),
    ({'episode_start':112,'episode_end':116},card('第1季 · 第115集','牧神记 S01E115.mp4'),False),
    ({'episode':115},card('第1季 · 第1-115集'),True),
])
def test_search_receipt_and_execution_transfer_only_the_selected_episode(household,monkeypatch,query,release,only):
    site=source('dianying')
    monkeypatch.setattr(media,'search_metadata',lambda *a:{'_title':'牧神记'})
    monkeypatch.setattr(sources,'query',lambda *a,**kw:[release|{'source':site}])
    reply=household.post('/api/search/resources',json={'title':'牧神记','identity':TV|query})
    assert reply.status_code==200,reply.text
    item=reply.json()['items'][0]
    assert not item['download_blocked']
    with db.tx() as c:
        receipt=unseal(c.execute('SELECT secret FROM search_results WHERE id=%s',(item['id'],)).fetchone()['secret'])
    assert receipt['identity']==TV|{'episode':115}
    result=household.post('/api/search/execute',json={'result_id':item['id'],'collection_only':only,'subscribe':only})
    assert result.status_code==200,result.text
    with db.tx() as c:
        job=c.execute('SELECT identity FROM jobs WHERE id=%s',(result.json()['id'],)).fetchone()
        assert job['identity']==TV|{'episode':115}
        if only:
            sub=c.execute('SELECT identity FROM subscriptions WHERE id=%s',(result.json()['subscription_id'],)).fetchone()
            assert sub['identity']==TV|{'episode_start':115,'episode_end':115}
