from pathlib import Path
import pytest

from orchestrator import subtitles, db, config, background_budget
from orchestrator.adapters import Deferred
from test_workflow import isolated
from test_automation import resource, row
from test_dec07_features import account

SERIES=dict(source='tmdb',media_type='tv',media_id=66025,season=1,episode=3)


def video(drive,filename='Animal.Kingdom.US.S01E03.1080p.mkv',identity=SERIES):
    target=config.ROOT/'library'/(filename+'.strm')
    target.parent.mkdir(exist_ok=True)
    target.write_text('sample')
    return resource('/A/Season_01/'+filename,identity,drive['id'],mapped=True,labels={'library_path':str(target)})


def job(rid):
    with db.tx() as c:
        return c.execute('SELECT * FROM subtitle_jobs WHERE resource_id=%s',(rid,)).fetchone()


def test_joined_subtitle_must_cover_both_episodes():
    r={'path':'/A/Animal.Kingdom.US.S01E01E02.1080p.BluRay.REMUX.mkv',
       'identity':dict(SERIES,episode=1,joined_through=2)}
    assert subtitles.matches(r,'/A/Animal.Kingdom.US.S01E01E02.720p.BluRay.X264-REWARD.ass')
    assert not subtitles.matches(r,'/A/Animal.Kingdom.US.S01E01.720p.srt')
    assert not subtitles.matches(r,'/A/Animal.Kingdom.US.S01E01E03.720p.srt')
    assert not subtitles.matches(r,'/A/Elsewhere.S01E01E02.720p.srt')
    assert not subtitles.matches(r,'/B/Animal.Kingdom.US.S01E01E02.720p.srt')


def test_scanned_subtitle_before_video_and_late_addition(isolated,monkeypatch):
    a=account()
    with db.tx() as c:
        c.execute("""INSERT INTO index_cursors(connector_id,path,last_success,scan_state)
                   VALUES(%s,'/A/Season_01',now(),'{"last_page":{"page":1}}')""",(a['id'],))
        subtitles.observe(c,a,'/A/Season_01/Animal.Kingdom.US.S01E03.720p.srt',{'size':5})
    rid=video(a)
    other=video(a,'Animal.Kingdom.US.S01E04.mkv',dict(SERIES,episode=4))
    subtitles.enqueue(other)
    assert job(other)['state']=='completed'
    subtitles.enqueue(rid)
    assert job(rid)['priority']==1
    monkeypatch.setattr(subtitles,'discover',lambda *_:(_ for _ in ()).throw(AssertionError('no list')))
    monkeypatch.setattr(subtitles,'read',lambda *_:'你好'.encode('gb18030'))
    assert subtitles.one() and job(rid)['state']=='completed'
    entry=next(iter(row(rid)['labels']['subtitles'].values()))
    assert Path(entry['local_path']).read_text('utf-8')=='你好'
    with db.tx() as c:
        subtitles.observe(c,a,'/A/Season_01/Subs/Animal.Kingdom.US.S01E04.720p.ass',{'size':5})
    assert job(other)['priority']==1 and job(other)['state']=='queued'
    subtitles.enqueue(other,manual=True)
    assert job(other)['priority']==2


def test_classify_existing_queue_and_resume_after_deferral(isolated,monkeypatch):
    a=account()
    rid=video(a)
    other=video(a,'Animal.Kingdom.US.S01E04.mkv',dict(SERIES,episode=4))
    with db.tx() as c:
        for suffix in ('eng.srt','zh.ass'):
            subtitles.observe(c,a,'/A/Season_01/Animal.Kingdom.US.S01E03.'+suffix,{'size':5})
        c.execute('UPDATE subtitle_jobs SET priority=-1')
        c.execute("INSERT INTO subtitle_jobs(resource_id,priority,next_run) VALUES(%s,-1,now()-interval '1 day')",(other,))
    calls=[]
    def read(*args):
        calls.append(args[1])
        if len(calls)==2:raise Deferred('busy',retry_after=60)
        return b'utf-8'
    monkeypatch.setattr(subtitles,'read',read)
    monkeypatch.setattr(background_budget,'playback_active',lambda *_:True)
    assert not subtitles.one() and not calls
    monkeypatch.setattr(background_budget,'playback_active',lambda *_:False)
    assert subtitles.one() and len(calls)==2
    assert job(rid)['state']=='queued' and job(rid)['attempts']==0
    assert job(other)['priority']==0 and len(row(rid)['labels']['subtitles'])==1
    with db.tx() as c:c.execute('UPDATE subtitle_jobs SET next_run=now() WHERE resource_id=%s',(rid,))
    assert subtitles.one() and len(calls)==3 and calls[2]==calls[1]
    assert job(rid)['state']=='completed' and len(row(rid)['labels']['subtitles'])==2


def test_old_snapshot_only_covers_videos_seen_in_completed_scan(isolated):
    a=account()
    old=video(a)
    new=video(a,'Other.S01E04.mkv',dict(SERIES,episode=4))
    with db.tx() as c:
        c.execute("""INSERT INTO index_cursors(connector_id,path,scan_started_at,last_success,scan_state)
             VALUES(%s,'/A/Season_01',now()-interval '4 days',now()-interval '2 days','{"last_page":{"page":2}}')""",(a['id'],))
        c.execute("UPDATE resources SET last_seen_at=now()-interval '3 days' WHERE id=%s",(old,))
        c.execute("INSERT INTO subtitle_jobs(resource_id,priority) VALUES(%s,-1),(%s,-1)",(old,new))
        assert subtitles.classify_pending(c)==2
    assert job(old)['state']=='completed' and job(new)['state']=='queued'
    with db.tx() as c:
        started=c.execute("select now()-interval '1 day' t").fetchone()['t']
        subtitles.scanned(c,a['id'],'/A/Season_01',started)
    assert job(new)['state']=='completed'
    subtitles.enqueue(new,manual=True)
    with db.tx() as c:
        subtitles.scanned(c,a['id'],'/A/Season_01',started)
        subtitles.observe(c,a,'/A/Season_01/Animal.Kingdom.US.S01E03.chs.srt',{'size':3})
    assert job(new)['priority']==2 and job(new)['state']=='queued'
    assert job(old)['priority']==1 and job(old)['state']=='queued'


def test_completed_multi_page_season_reconciles_beyond_first_128(isolated):
    a=account()
    with db.tx() as c:
        c.execute("""WITH inserted AS (
              INSERT INTO resources(id,connector_id,path,asset_key,size,labels,emby_item_id,last_seen_at)
              SELECT gen_random_uuid(),%s,'/A/Season_01/E'||n||'.mkv','episode-'||n,100,
                     jsonb_build_object('library_path','/library/E'||n||'.strm'),n::text,now()
              FROM generate_series(1,185) AS n RETURNING id)
            INSERT INTO subtitle_jobs(resource_id,priority) SELECT id,0 FROM inserted""",(a['id'],))
        started=c.execute("SELECT now() t").fetchone()['t']
        subtitles.scanned(c,a['id'],'/A/Season_01',started)
        assert c.execute("SELECT count(*) n FROM subtitle_jobs WHERE state='completed'").fetchone()['n']==185


@pytest.mark.parametrize('method',['scan','rebind','quarantine','reimport','live_move','live_rebind'])
def test_restored_source_syncs_late_indexed_subtitle_once(isolated,tmp_path,monkeypatch,method):
    from orchestrator import path_repair,reconcile
    from test_path_repair import fixture,SHA
    rid,task,a,mapping=fixture(tmp_path)
    live=method in ('live_move','live_rebind')
    info={'size':100,'sha1':SHA}
    if live:
        info['id']='42'
        with db.tx() as c:
            c.execute("UPDATE resources SET available=true,missing_since=NULL,provider_file_id='42' WHERE id=%s",(rid,))
    original=row(rid)
    path=original['path'].replace('/old/','/new/') if live or method=='rebind' else original['path']
    track=path.replace('/Series.','/Subs/Series.').replace('.mkv','.eng.srt')
    with db.tx() as c:
        c.execute("INSERT INTO subtitle_jobs(resource_id,state) VALUES(%s,'completed')",(rid,))
        subtitles.observe(c,a,track,{'size':3})
    assert job(rid)['state']=='completed'
    if method in ('rebind','live_rebind'):
        path_repair.rebind(task,original,a,path,info)
    else:
        if method in ('quarantine','reimport'):
            monkeypatch.setattr(path_repair,'notify',lambda *_:method!='reimport')
            path_repair.hide_mapping(task,original)
        with db.tx() as c:
            needs_import=reconcile.observed(c,a,path,info)
            if live:assert not needs_import
        if method in ('quarantine','reimport'):
            assert not mapping.exists() and job(rid)['state']=='completed'
            path_repair.restore_mapping(row(rid))
            if method=='reimport':
                assert not row(rid)['emby_item_id'] and job(rid)['state']=='completed'
                return
    current=row(rid)
    assert current['path']==path and current['emby_item_id']==original['emby_item_id']
    assert mapping.exists() and job(rid)['priority']==1 and job(rid)['state']=='queued'
    reads=[]
    monkeypatch.setattr(subtitles,'discover',lambda *_:pytest.fail('no directory listing needed'))
    monkeypatch.setattr(subtitles,'read',lambda _,path,size:reads.append(path) or b'abc')
    assert subtitles.one() and reads==[track]
    entry=next(iter(row(rid)['labels']['subtitles'].values()))
    assert Path(entry['local_path']).read_bytes()==b'abc'
    done=job(rid)
    assert done['state']=='completed'
    with db.tx() as c:
        reconcile.observed(c,a,path,info)
        subtitles.observe(c,a,track,{'size':3})
        c.execute('UPDATE resources SET available=false,missing_since=now() WHERE id=%s',(rid,))
        reconcile.observed(c,a,path,info)
    assert job(rid)==done and not subtitles.one() and reads==[track]


@pytest.mark.parametrize('state,priority,leased',[
    ('queued',2,False),('queued',1,True),('failed',1,False),('queued',-1,False),('completed',0,True)])
def test_restoration_preserves_existing_subtitle_work(isolated,tmp_path,state,priority,leased):
    from orchestrator import reconcile
    from test_path_repair import fixture,SHA
    rid,_,a,_=fixture(tmp_path)
    path=row(rid)['path']
    with db.tx() as c:
        c.execute("""INSERT INTO subtitle_jobs(resource_id,state,priority,lease_until,error,attempts)
            VALUES(%s,%s,%s,CASE WHEN %s THEN now()+interval '1 minute' END,'prior',2)""",(rid,state,priority,leased))
        subtitles.observe(c,a,path.replace('.mkv','.srt'),{'size':3})
    previous=job(rid)
    with db.tx() as c:reconcile.observed(c,a,path,{'size':100,'sha1':SHA})
    assert row(rid)['available'] and job(rid)==previous


def test_manual_refresh_after_import_pages_share_quota_and_resume(isolated,monkeypatch):
    from orchestrator import scan_schedule
    a=account()
    rid=video(a)
    folder='/A/Season_01'
    pages=[]
    def listing(self,path,page,*,refresh,per_page):
        pages.append((path,page,refresh))
        assert per_page==1
        if len(pages)==1:return {'total':0,'content':None}
        name='ignored.txt' if page==1 else 'Animal.Kingdom.US.S01E03.1080p.chs.ass'
        return {'total':2,'content':[{'name':name,'size':7}]}
    monkeypatch.setattr(scan_schedule,'limits',lambda *_:dict(pages_per_hour=10,page_size=1,spacing_seconds=15))
    class FakeDrive:
        list=listing
    monkeypatch.setattr(subtitles,'OpenList',lambda _:FakeDrive())
    subtitles.discover(a,folder)
    subtitles.enqueue(rid,manual=True)
    with pytest.raises(Deferred):
        subtitles.discover(a,folder,requested=True)
    assert len(pages)==1
    db.save_setting('scan_account_budget',{})
    with pytest.raises(Deferred):
        subtitles.discover(a,folder,requested=True)
    db.save_setting('scan_account_budget',{})
    subtitles.discover(a,folder,requested=True)
    subtitles.discover(a,folder,requested=True)
    assert pages==[(folder,1,False),(folder,1,True),(folder,2,False)]
    assert job(rid)['priority']==2
    monkeypatch.setattr(subtitles,'read',lambda *_:b'english')
    assert subtitles.one()
    assert job(rid)['state']=='completed' and len(row(rid)['labels']['subtitles'])==1
    assert len(pages)==3
