from orchestrator import db, media, sources
from orchestrator.security import unseal
from test_cloud_pack_overlap import card, TV, QUERY
from test_lite import household
from test_workflow import isolated


def test_sparse_pack_clicks_only_the_chosen_run(household,monkeypatch):
    from test_sources_and_retention import source
    candidate=card('第1季 · 第1-289、291-293集')|{'source':source('dianying',allow_unlock=True)}
    monkeypatch.setattr(media,'search_metadata',lambda *a:{'_title':'完美世界'})
    monkeypatch.setattr(sources,'query',lambda *a,**kw:[candidate])
    response=household.post('/api/search/resources',json={
        'title':'完美世界','scope':'collection','identity':QUERY|{'episode_end':292}})
    assert response.status_code==200,response.text
    results=response.json()['items']
    assert [x['title'].split(' · ')[0] for x in results]==['仅取第 289 集','仅取第 291–292 集']
    targets=[TV|{'episode':289},TV|{'episode_start':291,'episode_end':292}]
    for result,target in zip(results,targets):
        with db.tx() as c:
            receipt=unseal(c.execute('SELECT secret FROM search_results WHERE id=%s',(result['id'],)).fetchone()['secret'])
        assert receipt['candidate']==candidate and receipt['identity']==target
        reply=household.post('/api/search/execute',json={'result_id':result['id'],'collection_only':True})
        assert reply.status_code==200,reply.text
        with db.tx() as c:
            job=c.execute('SELECT identity FROM jobs WHERE id=%s',(reply.json()['id'],)).fetchone()
        assert job['identity']==target
