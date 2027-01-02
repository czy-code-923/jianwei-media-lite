import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock

import pytest
from orchestrator import db,workflow,sources,media,dian_browser as browser
from orchestrator.adapters import Deferred
from test_sources_and_retention import source
from test_workflow import isolated

TV={'source':'tmdb','media_type':'tv','media_id':124003,'season':1}

@pytest.mark.parametrize('value', [True,'login','challenge',False])
def test_menu_is_not_the_only_session_signal(value):
    async def run():
        page=MagicMock()
        page.get_by_role.return_value.first.wait_for=AsyncMock(side_effect=TimeoutError())
        ready=asyncio.get_running_loop().create_future()
        ready.set_result(value)
        if value is True:await browser.session_ready(page,ready,test=True)
        else:
            with pytest.raises(browser.PageNotReady if value is False else browser.LoginRequired):
                await browser.session_ready(page,ready)
    asyncio.run(run())

def test_group_reuses_pack_without_relaxing_quality_or_unlocks():
    row={'id':'site','kind':'dianying','enabled':True,'config':{}}
    common={'source':'site','kind':'cloud_share','size':2000,'seeders':1,'dian_unlocked':False,'dian_cost':5}
    single=common|{'title':'完美世界 S01E289 2160p','id':'a','dian_scope':'第1季 · 第289集'}
    pack=common|{'title':'完美世界 S01E01 etc 290 files 2160p','id':'b','dian_scope':'第1季 · 第1-290集'}
    options={'_cloud_episode':True,'_range_targets':[289,290],'_prefer_large_release':True}
    def choose(x,y):return sources.rank([x,y],options,{'site':row})[0]['id']
    assert choose(single,pack)=='b'
    assert choose(single|{'dian_unlocked':True},pack)=='a'
    assert choose(single,pack|{'dian_scope':'第1季 · 第1-289、291集'})=='a'
    assert choose(single,pack|{'title':'完美世界 1080p'})=='a'

def test_failed_season_read_is_shared_but_not_cached_as_empty(isolated,monkeypatch):
    sid=source('dianying',allow_unlock=True)
    row=sources.catalog()[sid];calls=[]
    def timeout(*args):
        calls.append(1)
        raise Deferred('癫影页面响应超时',status=504,retry_after=300)
    monkeypatch.setattr(sources,'adapter',lambda row:SimpleNamespace(search=timeout))
    for n in (289,290):
        with pytest.raises(Deferred,match='页面响应超时'):
            sources.query(row,TV|{'episode':n},'完美世界',{})
    assert len(calls)==1
    with db.tx() as c:
        assert not c.execute('select 1 from source_search_cache').fetchone()
    monkeypatch.setattr(sources,'adapter',lambda row:SimpleNamespace(search=lambda *a:[{'id':'pack'}]))
    assert sources.query(row,TV,'完美世界',{},force=True)==[{'id':'pack'}]
    assert sources.query(row,TV|{'episode':290},'完美世界',{})==[{'id':'pack'}]

def test_automatic_collection_uses_missing_episodes_if_only_singles_remain(isolated,monkeypatch):
    import uuid
    policy={'_subscription_id':str(uuid.uuid4()),'collection_only':True,'execution_mode':'auto'}
    root=workflow.create_job('完美世界',TV|{'episode_start':289,'episode_end':290},policy)
    monkeypatch.setattr(workflow.db,'connectors',lambda kind:[{}] if kind=='emby' else [])
    monkeypatch.setattr(workflow,'adapter',lambda row:SimpleNamespace(find=lambda identity:[]))
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'完美世界'})
    monkeypatch.setattr(sources,'collect',lambda *a,**kw:[{'title':'完美世界 S01E289 2160p'}])
    workflow.step(workflow.claim('range'))
    with db.tx() as c:
        children=c.execute('SELECT identity,policy,context FROM jobs WHERE id<>%s ORDER BY identity->>\'episode\'',(root['id'],)).fetchall()
        assert [x['identity']['episode'] for x in children]==[289,290]
        assert all(not x['policy']['collection_only'] and x['context']['range_targets']==[289,290] for x in children)
        assert all(x['policy']['_subscription_id']==policy['_subscription_id'] for x in children)
