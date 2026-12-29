"""Check dashboard summaries against authoritative reads, including odd page boundaries."""
import uuid
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from orchestrator import api, db, automation, recognition, queue_capacity, lite_storage, storage_inspection, config
from test_workflow import isolated


def test_lists_search_and_count_before_enrichment(isolated):
    with db.tx() as c:
        c.execute("""INSERT INTO jobs(id,title,asset_key,identity,policy)
            SELECT gen_random_uuid(),'电影 '||n,'film-'||n,'{}','{}' FROM generate_series(1,33) n""")
        c.execute("UPDATE jobs SET archived_at=now() WHERE asset_key='film-1'")
        c.execute("""INSERT INTO resources(id,asset_key,path,size,labels)
            SELECT gen_random_uuid(),'r-'||n,'/shows/'||n||'.mkv',n,
              jsonb_build_object('title','电影 '||n,'category','Cinema') FROM generate_series(1,34) n""")
        c.execute("UPDATE resources SET retired_at=now() WHERE size=1")
        c.execute("INSERT INTO audit(category,message) SELECT 'record','电影 '||n FROM generate_series(1,53) n")
    assert api.jobs(archived=True)['total']==1
    for fetch,total in [(api.jobs,32),(api.resources,33),(api.audit,53)]:
        first=fetch()
        second=fetch(page=2,q='电影')
        assert first['total']==second['total']==total
        assert len({r['id'] for r in first['items']+second['items']})==total
        assert fetch(page=3,q='电影')=={'items':[],'total':total,'page':3,'page_size':first['page_size']}
    assert api.jobs(q='FILM-33')['total']==1
    assert api.jobs(state='failed')['total']==0
    assert api.resources(status='unmatched',category='Cinema',q='/SHOWS/2.')['total']==1
    assert api.resources(status='pending',category='Cinema',q='/SHOWS/2.')['total']==0
    assert api.resources(status='invalid')['total']==0
    assert api.resources(category='missing')['total']==0


def test_search_names_follow_backfill_and_resource_changes(isolated):
    rid=uuid.uuid4()
    with db.tx() as c:
        c.execute("""INSERT INTO resources(id,asset_key,path,size,labels,identity) VALUES
          (%s,'item','/before/movie.mkv',1,'{"title":"仙逆"}','{"source":"tmdb"}')""",(rid,))
        c.execute('DELETE FROM resource_search_names WHERE id=%s',(rid,))
        c.execute("DELETE FROM settings WHERE key='database_schema_hash'")
    db.migrate()
    def count(term):
        return api.resources(q=term)['total']
    assert count('仙逆')==count('TMDB')==count('Before')==1
    with db.tx() as c:
        c.execute("""UPDATE resources SET path='/after/movie.mkv',labels='{"title":"新片"}',
                    identity='{"source":"tvdb"}' WHERE id=%s""",(rid,))
    assert count('仙逆')==count('tmdb')==count('before')==0
    assert count('新片')==count('TVDB')==count('AFTER')==1
    with db.tx() as c:
        c.execute("UPDATE resources SET retired_at=now() WHERE id=%s",(rid,))
        assert not c.execute('SELECT 1 FROM resource_search_names WHERE id=%s',(rid,)).fetchone()
    assert count('新片')==0
    with db.tx() as c:
        c.execute("UPDATE resources SET retired_at=NULL WHERE id=%s",(rid,))
    assert count('新片')==1
    with db.tx() as c:
        c.execute("DELETE FROM resources WHERE id=%s",(rid,))
        assert not c.execute('SELECT 1 FROM resource_search_names WHERE id=%s',(rid,)).fetchone()


def test_projection_keeps_expiry_category_and_invalid_status(isolated):
    with db.tx() as c:
        c.execute("""INSERT INTO resources(id,asset_key,path,size,labels,identity,available,verified_at,emby_item_id,expires_at)
            SELECT gen_random_uuid(),'media'||n,'/source/'||n,n+10,'{"category":"fallback"}','{"category":"Film","media_id":"8"}',
            true,now(),'item'||n,now()+interval '1 day'*n FROM generate_series(-1,2) n""")
    assert api.resources(status='imported',category='Film')['total']==2
    assert api.resources(status='imported',category='fallback')['total']==0
    with db.tx() as c:
        c.execute("UPDATE resources SET labels=labels||'{\"invalid_media\":true}'::jsonb WHERE size=11")
        c.execute("UPDATE resources SET available=false WHERE size=12")
    assert api.resources(status='imported')['total']==0
    assert api.resources(status='damaged')['total']==1
    assert api.resources(status='pending')['total']==0
    assert api.resources(status='unmatched')['total']==0


def test_activity_preserves_manual_unlinked_and_active_states(isolated):
    connector=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,name,kind) VALUES(%s,'disk','openlist')",(connector,))
        job=c.execute("INSERT INTO jobs(id,title,asset_key,state,identity,policy) VALUES(gen_random_uuid(),'A','A','importing','{}','{}') RETURNING id").fetchone()
        for index,link in enumerate([str(job['id']),'broken',None]):
            c.execute("INSERT INTO resources(id,asset_key,path,size,labels,connector_id) VALUES(%s,'r',%s,12,%s,%s)",
                      (uuid.uuid4(),'/shows/'+str(index),Jsonb({'intake_job_id':link}),connector))
        c.execute("""INSERT INTO resources(id,asset_key,path,size,labels,connector_id)
            VALUES(gen_random_uuid(),'review','/review',10,jsonb_build_object('recognition',jsonb_build_object('state','manual'),
            'automation_snapshot',jsonb_build_array('/review',10,'','{}'::jsonb,%s::int)),%s)""",(recognition.RECOGNITION_VERSION,connector))
    def counts():
        return automation.intake_status(automation.settings(),{'stale':False})
    assert counts()['eligible']==2 and counts()['review']==1
    with db.tx() as c:c.execute("UPDATE jobs SET cancel_requested=true WHERE id=%s",(job['id'],))
    assert counts()['eligible']==3


def test_edit_panels_avoid_full_inventory_and_preserve_admin_scope(isolated,monkeypatch):
    def fail(*args,**kwargs):
        raise AssertionError('unexpected full scan')
    monkeypatch.setattr(queue_capacity,'snapshot',fail)
    monkeypatch.setattr(lite_storage,'inventory',fail)
    with TestClient(api.app) as client:
        paths=['automation/settings','automation?summary=true','lite/artwork-quality?summary=true',
               'resources/automation?summary=true','automation/alerts']
        assert client.get('/api/lite/storage-usage').status_code==401
        for path in paths:
            assert client.get('/api/'+path).status_code==401
        api.app.dependency_overrides[api.admin]=lambda:None
        try:
            data=[client.get('/api/'+path).json() for path in paths]
            assert data[0]['settings']==data[1]['settings']
            assert data[2]['profile'] in data[2]['profiles'] and 'allocated_bytes' not in data[2]
            assert data[3]['items']==data[4]['items']==[]
        finally:
            api.app.dependency_overrides.clear()


def test_inventory_reads_just_present_downloads(isolated):
    jid=uuid.uuid4()
    with db.tx() as c:
        c.execute("""INSERT INTO jobs(id,title,asset_key,state,identity,policy,context)
          VALUES(%s,'fixture','source','completed','{}','{}','{"seeding":true}')""",(jid,))
    for folder in ('untracked',str(jid)):
        (config.ROOT/'downloads'/folder).mkdir()
    rows={row['id']:row for row in storage_inspection.inventory()['downloads']}
    assert rows['untracked']['state']=='untracked'
    assert rows[str(jid)]['title']=='fixture' and '保种' in rows[str(jid)]['reason']


def test_native_lookup_overlaps_metadata_and_keeps_the_viewer_scope(monkeypatch):
    from threading import Event
    from orchestrator import discovery
    started=Event()
    ready=Event()

    class Library:
        def api(self,method,path,params):
            assert path=='/Users/member-1/Items' and method=='GET'
            started.set()
            assert ready.wait(3)
            return self

        def json(self):
            return {'Items':[{'Id':'n1','Name':'电影','Type':'Movie','ProviderIds':{'Tmdb':'42'}}]}

    def lookup(*args):
        assert started.wait(3)
        ready.set()
        return {'items':[{'source':'tmdb','id':42,'title':'电影'}]}

    monkeypatch.setattr(discovery,'native_lookup',lambda viewer:(Library(),'/Users/member-1/Items'))
    monkeypatch.setattr(discovery.catalog,'canonical_search',lookup)
    result=discovery.titles('电影','movie',{'role':'member'})
    assert len(result['items'])==1 and result['items'][0]['available'] is True
