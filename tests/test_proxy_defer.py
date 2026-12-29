"""Idle-only cloud evidence and artwork must not stall other queued files."""
import os
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from psycopg.types.json import Jsonb

from orchestrator import (artwork, automation, db, media, nfo_evidence,
                          playback_intake, recognition, workflow)
from orchestrator.adapters import Deferred
from orchestrator.security import seal
from test_playback_intake import drive, file, job, start
from test_workflow import isolated, IDENT


def release(*,idle=False):
    with db.tx() as c:
        c.execute('UPDATE operation_leases SET expires_at=now() WHERE key=%s',(playback_intake.PACE_KEY,))
        if idle:
            c.execute('DELETE FROM playback_leases')
            c.execute('DELETE FROM proxy_transfers')
            c.execute('UPDATE jobs SET next_run=now()')


def saved(table,key):
    assert table in ('resources','jobs','resource_automation')
    with db.tx() as c:return c.execute('SELECT * FROM '+table+' WHERE id=%s',(key,)).fetchone()


def forbidden(*args,**kwargs):
    pytest.fail('unexpected cloud or media operation')


@pytest.mark.parametrize('tv',[False,True])
def test_cold_art_is_retried_before_notification_without_rewriting_files(drive,monkeypatch,tv):
    db.save_setting('automation',{'auto_import':True,'media_artwork':True})
    db.save_setting('gateway_secret',seal({'token':uuid.uuid4().hex}))
    if os.name=='nt':monkeypatch.setattr(media,'_organize_guard',lambda job:nullcontext())
    start(drive,'proxy')
    jid=job(drive,state='importing')
    identity=IDENT.copy()
    meta={'id':123,'_title':'Fixture','poster_path':'/poster.jpg','backdrop_path':'/wide.jpg'}
    if tv:
        identity.update(media_type='tv',season=1,episode=2)
        meta['_season']={'season_number':1,'poster_path':'/season.jpg',
                         'episodes':[{'episode_number':2,'name':'Episode','still_path':'/still.jpg'}]}
        with db.tx() as c:
            c.execute('UPDATE resources SET identity=%s',(Jsonb(identity),))
            c.execute("""UPDATE jobs SET identity=%s,context=jsonb_set(context,'{files,0,name}',
                '"Fixture.S01E02.mkv"'::jsonb) WHERE id=%s""",(Jsonb(identity),jid))
    notices=[]
    monkeypatch.setattr(workflow,'adapter',lambda _:SimpleNamespace(changed=notices.extend))
    monkeypatch.setattr(workflow,'OpenList',forbidden)
    monkeypatch.setattr(artwork,'fetch',forbidden)
    monkeypatch.setattr(artwork,'first_frame',forbidden)
    def metadata(*args):
        artwork.prepare(meta,identity)
        return meta
    monkeypatch.setattr(media,'metadata',metadata)
    assert workflow.work_once('relay')
    row=saved('jobs',jid)
    assert row['progress']==90 and row['context']['artwork_when_idle'] and not notices
    target=Path(row['context']['organized'][0])
    assert target.is_file() and target.with_suffix('.nfo').is_file()
    original=target.read_bytes()
    target.with_suffix('.nfo').write_bytes(b'manually edited')
    base=target.parent.parent if tv else target.parent
    (base/'poster.jpg').write_bytes(b'custom artwork')
    release()
    assert not workflow.claim('too-soon')
    release(idle=True)
    monkeypatch.setattr(media,'organize',forbidden)
    calls=[]
    def download(url,path,**kwargs):
        assert playback_intake.active.get()=='idle'
        calls.append(url)
        if len(calls)==1:raise Deferred('fixture retry',retry_after=20)
        aspect=(150,225) if url.endswith(('poster.jpg','season.jpg')) else (320,180)
        path.parent.mkdir(parents=True,exist_ok=True)
        Image.new('RGB',aspect,'navy').save(path,'JPEG')
        return True
    monkeypatch.setattr(artwork,'fetch',download)
    monkeypatch.setattr(media,'metadata',lambda *a:meta)
    assert workflow.work_once('first-idle')
    assert not notices and saved('jobs',jid)['context']['artwork_when_idle']
    release(idle=True)
    assert workflow.work_once('retry')
    result=saved('jobs',jid)
    assert result['state']=='importing' and result['progress']==90 and result['context']['paths_notified']
    assert 'artwork_when_idle' not in result['context'] and 'notify_when_idle' not in result['context']
    assert target.read_bytes()==original and target.with_suffix('.nfo').read_bytes()==b'manually edited'
    assert (base/'poster.jpg').read_bytes()==b'custom artwork'
    assert (base/'backdrop.jpg').is_file() and workflow.emby_paths([target])[0] in notices
    if tv:
        assert (base/'season01-poster.jpg').is_file() and (target.parent/'season.nfo').is_file()
        assert target.with_name(target.stem+'-thumb.jpg').is_file()
    else:
        assert target.with_name(target.stem+'-poster.jpg').is_file()
        assert target.with_name(target.stem+'-landscape.jpg').is_file()


@pytest.mark.parametrize('mode',['proxy','direct'])
def test_missing_directory_evidence_does_not_consume_later_items(drive,monkeypatch,mode):
    start(drive,mode)
    first,second=file(drive,301),file(drive,302)
    prior={'state':'manual','parsed':{'title':'old evidence'}}
    with db.tx() as c:
        c.execute("""UPDATE resources SET identity='{}',path='/drive/TV/某****/S01/S01E03.mkv',
            updated_at=now()-interval '2 days',labels=%s WHERE id=%s""",
            (Jsonb({'recognition':prior,'automation_snapshot':['old']}),first))
    monkeypatch.setattr(nfo_evidence,'OpenList',forbidden)
    monkeypatch.setattr(media,'metadata',lambda *args:{'_title':'Fixture'})
    bid=recognition.submit(recognition.AutoOrganize(ids=[first,second]),automatic=True)['id']
    assert recognition.one()
    batch=saved('resource_automation',bid)
    assert batch['cursor']==1 and batch['results'][0]['state']=='waiting' and not batch['lease_until']
    labels=saved('resources',first)['labels']
    assert labels['recognition']==prior and labels['automation_wait_idle'] and 'automation_snapshot' not in labels
    release()
    assert recognition.one()
    batch=saved('resource_automation',bid)
    assert batch['state']=='completed' and batch['results'][1]['state']=='queued'
    release()
    assert not automation.one(expedite=True)
    release(idle=True)
    retried=[]
    monkeypatch.setattr(nfo_evidence,'read',lambda row:retried.append(row['id']) or {})
    assert automation.one(expedite=True) and recognition.one()
    assert retried==[first]
    labels=saved('resources',first)['labels']
    assert 'automation_wait_idle' not in labels and labels['recognition']['state']=='manual'
    assert labels['automation_snapshot'][-1]==recognition.RECOGNITION_VERSION


def add_twin(drive,rid):
    original=file(drive,900)
    with db.tx() as c:
        c.execute("UPDATE resources SET provider_hash=repeat('a',40),asset_key='fixture' WHERE id=ANY(%s)",([rid,original],))
        c.execute("""UPDATE resources SET identity=%s,emby_item_id='existing',emby_source_id='source',
            verified_at=now() WHERE id=%s""",(Jsonb(IDENT),original))


def test_proxy_copy_keeps_merge_evidence_and_checks_both_files_on_idle(drive,monkeypatch):
    start(drive,'proxy')
    rid=file(drive)
    add_twin(drive,rid)
    with db.tx() as c:c.execute("UPDATE resources SET identity='{}',asset_key='unknown' WHERE id=%s",(rid,))
    monkeypatch.setattr(recognition,'OpenList',forbidden)
    bid=recognition.submit(recognition.AutoOrganize(ids=[rid]),automatic=True)['id']
    assert recognition.one()
    deferred=saved('resources',rid)
    assert deferred['labels']['recognition']['merge_only']
    assert deferred['labels']['automation_wait_idle'] and not deferred['emby_item_id']
    assert saved('resource_automation',bid)['results'][0]['state']=='waiting'
    release(idle=True)
    checks=[]
    def stat(path):
        checks.append(path)
        return {'size':100,'sha1':'a'*40}
    monkeypatch.setattr(recognition,'OpenList',lambda _:SimpleNamespace(stat=stat))
    assert automation.one(expedite=True) and recognition.one()
    assert checks==['/Movie 123.mkv','/Movie 900.mkv']
    merged=saved('resources',rid)
    assert merged['emby_item_id']=='existing' and 'automation_wait_idle' not in merged['labels']


def test_proxy_import_detects_new_copy_before_any_cloud_check(drive,monkeypatch):
    start(drive,'proxy')
    jid=job(drive,state='importing')
    rid=uuid.UUID(saved('jobs',jid)['context']['files'][0]['id'])
    add_twin(drive,rid)
    monkeypatch.setattr(workflow,'adapter',lambda _:None)
    monkeypatch.setattr(media,'metadata',lambda *args:{'_title':'Fixture'})
    monkeypatch.setattr(recognition,'OpenList',forbidden)
    monkeypatch.setattr(media,'organize',forbidden)
    assert workflow.work_once('relay')
    row=saved('jobs',jid)
    assert row['state']=='importing' and row['progress']==80 and row['context']['proxy_needs_replica_check']
    with db.tx() as c:c.execute("UPDATE jobs SET next_run=now()")
    release()
    assert not workflow.claim('relay-again')
    release(idle=True)
    assert workflow.claim('idle')['id']==jid


def test_replaced_stream_waits_for_review_without_writing_or_notifying(drive,monkeypatch):
    db.save_setting('automation',{'auto_import':True,'media_artwork':True})
    db.save_setting('gateway_secret',seal({'token':uuid.uuid4().hex}))
    if os.name=='nt':monkeypatch.setattr(media,'_organize_guard',lambda job:nullcontext())
    start(drive,'proxy')
    jid=job(drive,state='importing')
    monkeypatch.setattr(workflow,'adapter',lambda _:SimpleNamespace(changed=forbidden))
    monkeypatch.setattr(media,'metadata',lambda *args:{'_title':'Fixture','poster_path':'/test.jpg'})
    monkeypatch.setattr(artwork,'fetch',forbidden)
    assert workflow.work_once('relay')
    target=Path(saved('jobs',jid)['context']['organized'][0])
    target.write_bytes(b'replaced')
    release(idle=True)
    assert workflow.work_once('idle')
    assert saved('jobs',jid)['state']=='blocked'
    assert target.read_bytes()==b'replaced' and not (target.parent/'poster.jpg').exists()
