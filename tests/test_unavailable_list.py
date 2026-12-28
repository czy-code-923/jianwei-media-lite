"""Missing cloud sources stay recoverable without counting as active resources."""
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import api, background_budget, config, db, subtitles
from orchestrator.adapters import Deferred
from test_automation import resource, row
from test_workflow import isolated


def test_missing_page_counts_are_separate_before_search_and_pagination(isolated):
    with db.tx() as c:
        c.execute("""INSERT INTO resources(id,asset_key,path,size,labels,available,missing_since,retired_at)
            SELECT gen_random_uuid(),'r-'||n,'/shows/'||n||'.mkv',n,
              '{"title":"动画剧集","category":"TV"}',n<=31,
              CASE WHEN n>31 THEN now() END,CASE WHEN n=64 THEN now() END
            FROM generate_series(1,64) n""")
    for status in ('all','pending','unmatched','missing'):
        expected=set(range(32,64)) if status=='missing' else set(range(1,32))
        first=api.resources(status=status)
        second=api.resources(status=status,page=2,q='动画',category='TV')
        beyond=api.resources(status=status,page=3,q='/SHOWS/')
        assert first['total']==second['total']==beyond['total']==len(expected)
        assert len(first['items'])==30 and not beyond['items']
        rows=first['items']+second['items']
        assert {r['size'] for r in rows}==expected
        assert all(r['source_missing']==(status=='missing') for r in rows)
    assert api.resources(status='missing',q='/shows/4.',category='TV')['total']==0
    assert api.resources(status='missing',q='/shows/45.',category='TV')['total']==1


def test_upgrade_backfills_existing_entries_and_tracks_missing_timestamp_only(isolated):
    rid=resource('/shows/episode.mkv',mapped=True)
    with db.tx() as c:
        c.execute("UPDATE resources SET available=false,missing_since=now() WHERE id=%s",(rid,))
        # Pre-upgrade rows receive the new column default even if already missing.
        c.execute("UPDATE resource_search_names SET source_missing=false WHERE id=%s",(rid,))
        c.execute("DELETE FROM settings WHERE key='database_schema_hash'")
    db.migrate()
    assert api.resources()['total']==api.resources(status='imported')['total']==0
    assert api.resources(status='missing')['items'][0]['id']==rid
    with db.tx() as c:
        c.execute("UPDATE resources SET missing_since=NULL WHERE id=%s",(rid,))
    # Unavailable accounts still need to be visible for repair.
    assert api.resources()['total']==1 and api.resources(status='missing')['total']==0
    with db.tx() as c:
        c.execute("UPDATE resources SET missing_since=now() WHERE id=%s",(rid,))
    assert api.resources(status='missing')['total']==1
    with db.tx() as c:
        c.execute("UPDATE resources SET available=true,missing_since=NULL WHERE id=%s",(rid,))
    assert api.resources(status='imported')['total']==1 and api.resources(status='missing')['total']==0


def test_subtitle_jobs_pause_during_absence_and_resume_after_restore(isolated,monkeypatch):
    monkeypatch.setattr(background_budget,'busy',lambda:False)
    monkeypatch.setattr(background_budget,'playback_active',lambda *args:False)
    monkeypatch.setitem(api.app.dependency_overrides,api.admin,lambda:None)
    processed=[]
    monkeypatch.setattr(subtitles,'process',lambda r:processed.append(r['id']) or 0)
    rid=resource('/shows/episode.mkv',mapped=True,labels={'library_path':'/data/library/episode.strm'})
    subtitles.enqueue(rid)
    for available,missing in ((True,True),(False,True),(False,False)):
        with db.tx() as c:
            c.execute("""UPDATE resources SET available=%s,missing_since=CASE WHEN %s THEN now() END
                WHERE id=%s""",(available,missing,rid))
        status='missing' if missing and not available else 'all'
        item=api.resources(status=status)['items'][0]
        assert not item['subtitle_enabled'] and item['subtitle_state'] is None and item['subtitle_error'] is None
        assert not subtitles.one() and not processed
    with db.tx() as c:
        c.execute("UPDATE resources SET available=true,missing_since=NULL WHERE id=%s",(rid,))
    assert api.resources()['items'][0]['subtitle_state']=='queued'
    assert subtitles.one() and processed==[rid]
    with db.tx() as c:
        c.execute("UPDATE resources SET available=false,missing_since=now() WHERE id=%s",(rid,))
    subtitles.enqueue(rid)
    response=TestClient(api.app).post('/api/resources/subtitles',headers={'X-JW-Intent':'admin'},json={'ids':[str(rid)]})
    assert response.status_code==200 and '没有可检查的映射' in response.json()['message']
    with db.tx() as c:
        assert c.execute("SELECT state FROM subtitle_jobs WHERE resource_id=%s",(rid,)).fetchone()['state']=='completed'


def test_disappearance_during_subtitle_read_cannot_write_old_mapping(isolated,monkeypatch):
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,name,kind,enabled) VALUES(%s,'disk','openlist',true)",(cid,))
    mapping=config.ROOT/'library'/'episode.strm'
    mapping.parent.mkdir()
    mapping.write_text('reference')
    rid=resource('/shows/episode.mkv',account=cid,mapped=True,labels={'library_path':str(mapping)})
    with db.tx() as c:
        subtitles.observe(c,{'id':cid},'/shows/episode.eng.srt',{'size':3})
    def disappear(*args):
        with db.tx() as c:
            c.execute("UPDATE resources SET available=false,missing_since=now() WHERE id=%s",(rid,))
        return b'abc'
    monkeypatch.setattr(subtitles,'read',disappear)
    with pytest.raises(Deferred,match='源文件或映射已变化'):
        subtitles.process(row(rid),discover_missing=False)
    assert not list(mapping.parent.glob('*.srt'))
    assert 'subtitles' not in row(rid)['labels']
