import asyncio
from unittest.mock import AsyncMock,MagicMock

import pytest

from orchestrator import dian_browser as reader,media,sources,db,workflow
from test_lite import household,member_client
from test_workflow import isolated
from test_episode_groups import group


TV=reader.Query(media_type='tv',media_id=124003,lookup_title='完美世界',lookup_year=2021,lookup_imdb='tt14986786')
SHOW='完美世界\n(2021)\n剧集\n·\n8.0'
SAME_NAME=['完美世界\n(2000)\n剧集','完美世界\n(2021)\n电影','完美世界剧场版\n(2021)\n剧集']


def test_dian_unique_search_requires_identity_and_matching_detail():
    assert reader.select_result([*SAME_NAME,SHOW],TV)==(3,'完美世界',2021)
    for rows in [SAME_NAME,[SHOW,SHOW],['完美世界\n剧集']]:
        with pytest.raises(reader.PageNotReady):reader.select_result(rows,TV)
    with pytest.raises(reader.PageNotReady):
        reader.select_result([SHOW],reader.Query(media_id=1,lookup_title='完美世界'))
    reader.verify_work(TV,'完美世界',2021,'完美世界 (2021)',['https://www.imdb.com/title/tt14986786/'])
    for text,links in [('完美世界 (2000)',[]),('完美世界 (2021)',['https://www.imdb.com/title/tt1234567/'])]:
        with pytest.raises(reader.PageNotReady):reader.verify_work(TV,'完美世界',2021,text,links)


def test_lookup_adds_canonical_tmdb_metadata_only_to_interactive_lookup():
    policy={'_dian_lookup':{'title':'ignore'},'quality':'2160p'}
    original=dict(media_type='tv',media_id=124003,source='tmdb')
    data={'id':124003,'first_air_date':'2021-04-23','name':'完美世界','external_ids':{'imdb_id':'tt14986786'}}
    assert sources.with_lookup(policy,original,data)['_dian_lookup']==dict(title='完美世界',year=2021,imdb_id='tt14986786')
    assert sources.with_lookup(policy,original,data|{'id':13})=={'quality':'2160p'}
    assert 'year' not in original


def test_same_title_wrong_year_and_movie_cannot_be_selected():
    page=MagicMock()
    page.get_by_role.return_value.first=AsyncMock()
    results=page.locator.return_value.filter.return_value.locator.return_value
    results.first=AsyncMock()
    results.all_inner_texts=AsyncMock(return_value=[*SAME_NAME,SHOW])
    el=AsyncMock()
    el.inner_text.return_value=SHOW
    results.nth.return_value.element_handle=AsyncMock(return_value=el)
    page.wait_for_url=AsyncMock()
    page.get_by_role.return_value.first.inner_text.return_value='完美世界 (2021)'
    page.locator.return_value.evaluate_all=AsyncMock(return_value=['https://www.imdb.com/title/tt14986786/'])
    assert asyncio.run(reader.find_work(page,TV))=='完美世界 (2021)'
    results.nth.assert_called_once_with(3)
    el.click.assert_awaited_once()
    el.inner_text.return_value=SAME_NAME[0]
    with pytest.raises(reader.PageNotReady):asyncio.run(reader.find_work(page,TV))
    el.click.assert_awaited_once()


def test_work_detail_hint_is_private_bounded_and_single_use(monkeypatch):
    monkeypatch.setattr(reader,'_details',{})
    now=[100]
    monkeypatch.setattr(reader,'time',type('Clock',(),{'monotonic':lambda:now[0]}))
    probe=TV.model_copy(update={'action':'probe'})
    url=reader.ORIGIN+'/r/opaque_reference'
    heading='完美世界 (2021)'
    base=reader.ORIGIN+'/me'
    for wrong in ['https://example.org/r/opaque_reference',url+'?query=value',reader.ORIGIN+'/r/../me']:
        reader.remember_detail(TV,wrong,heading)
    reader.remember_detail(TV,url,'完美世界 (2018)')
    assert not reader._details
    reader.remember_detail(TV,url,heading)
    assert reader.landing_for(TV)==base
    for changes in [{'cookies':[{'name':'sample','value':'other'}]},{'season':2},{'media_id':9},{'lookup_imdb':'tt1122334'}]:
        assert reader.landing_for(probe.model_copy(update=changes))==base
    assert reader.landing_for(probe)==url
    assert reader.landing_for(probe)==base
    reader.remember_detail(probe,url,heading)
    now[0]+=901
    assert reader.landing_for(probe.model_copy(update={'action':'acquire'}))==base
    assert not reader._details


def test_actual_two_episode_scope_does_not_admit_neighbors():
    raw={'text':'示例\n分享于 26/12/31\n21\n4\n文件列表\nS01E289等2个文件\n第1季 · 第 289-290 集\n115\n4K\nMP4\n3.49 GB\n获取',
         'titles':['已解锁次数','解锁积分','S01E289等2个文件','115 网盘分享',''],'cost':'4','unlocked':False}
    card=reader.card_value(raw)
    assert card['cost']==4 and card['size']>3*1024**3 and not card['unlocked']
    candidate={'kind':'cloud_share','title':'完美世界 (2021) '+card['raw_title']+' '+card['scope']+' 2160p',
               'dian_scope':card['scope'],'dian_raw_title':card['raw_title'],'dian_series_title':'完美世界 (2021)'}
    base=dict(source='tmdb',season=1,media_id=124003,media_type='tv')
    assert [n for n in range(288,292) if media.matches(candidate,base|{'episode':n},['完美世界'])]==[289,290]


def test_old_waiting_children_gain_sorting_hint_without_changing_schedule(household):
    member,_=member_client(household,'legacy-episode-viewer')
    request,children=group(member)
    with db.tx() as c:
        parent=c.execute('SELECT * FROM jobs WHERE id=%s',(request['job_id'],)).fetchone()
        before=c.execute("""UPDATE jobs SET context=(context-'range_targets'-'range_owner')||'{"source_wait":true}'::jsonb
            WHERE id=ANY(%s) RETURNING id,next_run""",(list(children.values()),)).fetchall()
    workflow.advance_episode_range(parent,[])
    with db.tx() as c:
        after=c.execute('SELECT id,next_run,context FROM jobs WHERE id=ANY(%s)',(list(children.values()),)).fetchall()
    assert len(after)==2
    assert {(r['id'],r['next_run']) for r in before}=={(r['id'],r['next_run']) for r in after}
    assert all(r['context']['range_targets']==[289,290] and 'range_owner' not in r['context'] for r in after)
