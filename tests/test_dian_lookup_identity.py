"""The reader must resolve the work afresh for a quote and a resumed read."""
from contextlib import nullcontext

import pytest

from orchestrator import dian_browser, dianying, resource_budget
from orchestrator.adapters import Deferred


TV={'source':'tmdb','media_id':124003,'media_type':'tv','season':1}
SCOPE='第1季 · 第 289-290 集'
IMDB='tt14986786'
HEADING='完美世界 (2021)'


def test_browser_wait_is_not_extended_past_quote_by_global_retry():
    from orchestrator.task_retry import schedule
    job={'policy':{'retry_minutes':30},'context':{}}
    for delay in [20,300,360,720]:
        assert schedule(job,dianying.BrowserWaiting('等待报价',retry_after=delay),0)==delay
        assert job['context']['retry_schedule']['kind']=='temporary'
    assert schedule(job,Deferred('普通任务',retry_after=360),0)==1800
    assert schedule(job,dianying.DailyUnlockBudgetExceeded('每日上限',retry_after=360),0)==1800


@pytest.fixture
def session(monkeypatch):
    seen=[]
    class Client:
        def post(self,url,*,headers,json):
            query=dian_browser.Query.model_validate(json)
            seen.append(query)
            if query.action=='search':
                card={'id':'pair','raw_title':'S01E289等2个文件','scope':SCOPE,'quality':'2160p',
                      'size':3747000000,'unlocked':True,'cost':4}
                data={'items':[card],'title':HEADING}
            elif query.action=='probe':
                data={'unlocked':True,'cost':0,'candidate':'pair'}
            else:
                assert query.action=='acquire' and not query.allow_unlock
                data={'url':'https://115cdn.com/s/synthetic?password=abcd'}
            return dianying.httpx.Response(200,json=data)

    class Transaction:
        def execute(self,sql,params):
            assert sql.startswith(('SELECT','UPDATE'))
            return self
        def fetchone(self):
            return None

    monkeypatch.setattr(resource_budget,'browser_enabled',lambda:True)
    monkeypatch.setenv('JW_BROWSER_TOKEN','x'*32)
    monkeypatch.setattr(dianying,'browser_slot',lambda row:nullcontext())
    monkeypatch.setattr(dianying,'prepare_browser',lambda:None)
    monkeypatch.setattr(dianying.httpx,'Client',lambda **kwargs:nullcontext(Client()))
    monkeypatch.setattr(dianying.db,'tx',lambda:nullcontext(Transaction()))
    monkeypatch.setattr(dianying.db,'setting',lambda key,default:default)
    monkeypatch.setattr(dianying.db,'save_setting',lambda *args:None)
    monkeypatch.setattr(dianying,'seal',lambda _:None)
    site=object.__new__(dianying.Dianying)
    site.row={'id':'site'}
    site.secret={'cookie':'fixture=1'}
    site.cfg={'allow_unlock':False}
    return site,seen


def test_site_search_probe_and_read_carry_verified_identity(session):
    site,seen=session
    identity=TV|{'year':'2021','imdb_id':IMDB,'episode_start':289,'episode_end':290}
    result,=site.search(identity,'完美世界')
    assert 'page_url' not in result and 'lookup_title' not in identity
    # A later per-episode job may resume with just the original TMDB ID.
    site._acquire(result,TV|{'episode':290})
    assert [q.action for q in seen]==['search','probe','acquire']
    for q in seen:
        assert (q.media_id,q.season,q.lookup_title,q.lookup_year,q.lookup_imdb)==(124003,1,'完美世界',2021,IMDB)


@pytest.mark.parametrize('legacy',[
    {'dian_series_title':HEADING},
    {'alt_title':HEADING+' '+SCOPE,'dian_scope':SCOPE},
])
def test_legacy_pending_candidate_uses_heading_not_filename_or_expired_url(session,legacy):
    site,seen=session
    site._acquire(legacy|{'id':'pair','title':'S01E289等2个文件','page_url':'https://example.invalid/expired'},TV)
    assert [q.action for q in seen]==['probe','acquire']
    assert all(q.lookup_title=='完美世界' and q.lookup_year==2021 and not q.lookup_imdb for q in seen)


def test_no_guess_or_debit_on_missing_or_conflicting_identity(session):
    site,seen=session
    with pytest.raises(Deferred):
        site.search(TV|{'imdb_id':'not-an-imdb-id'},'完美世界')
    for conflicting in ({'year':2000},{'imdb_id':'tt0000001'}):
        with pytest.raises(dianying.CandidateChanged):
            site._acquire({'id':'pair','dian_series_title':HEADING,'dian_imdb_id':IMDB},TV|conflicting)
    assert not seen
