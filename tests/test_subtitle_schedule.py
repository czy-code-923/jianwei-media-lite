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
