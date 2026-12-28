"""Drive replacements, reappearance and concurrent editions. No live cloud I/O."""
import uuid
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb
from orchestrator import (db, config, media, path_repair, recognition, reconcile, workflow,
                          background_budget, artwork, libraries, subtitles)
from orchestrator.security import seal,digest
from test_automation import resource,row
from test_sources_and_retention import source
from test_workflow import isolated,IDENT

A='a'*40
B='b'*40
PATH='/drive/Film [tmdbid=123].mkv'

def account():
    return source('openlist',root='/drive')

def scan(cid,sha=A,fid='12',size=100,path=PATH,fresh=True):
    caller={'id':cid,'_fresh':fresh}
    with db.tx() as c:
        reconcile.observed(c,caller,path,{'id':fid,'size':size,'sha1':sha})
        result=c.execute('SELECT * FROM resources WHERE connector_id=%s AND path=%s',(cid,path)).fetchone()
    return result,caller.get('_revisit',False)

def stream(cid,sha=A,path=PATH):
    rid=resource(path,IDENT,cid,sha,mapped=True)
    target=config.ROOT/'library'/'film'/'Film.strm'
    target.parent.mkdir(parents=True)
    target.write_text('http://lite:8080/media/internal/source/'+str(rid)+'/Film.mkv?sig=test')
    with db.tx() as c:
        labels={'library_path':str(target),'playback_tracks':{'source':'old'},'subtitles':[{'language':'zh'}]}
        c.execute("UPDATE resources SET provider_file_id='12',labels=%s WHERE id=%s",(Jsonb(labels),rid))
    return rid,target

@pytest.mark.parametrize('sha,fid,size',[(B,'12',100),(B,'13',150),('','13',100),('','12',180)])
def test_replacement_never_inherits_old_mapping_or_signed_id(monkeypatch,sha,fid,size):
    cid=account()
    old,target=stream(cid)
    arg=dict(sha=sha,fid=fid,size=size)
    cached,again=scan(cid,**arg,fresh=False)
    assert again and cached['id']==old and cached['available']
    current,_=scan(cid,**arg)
    assert current['id']!=old and current['provider_hash']==sha and current['provider_file_id']==fid
    assert not current['emby_item_id'] and not current['verified_at']
    assert not {'playback_tracks','subtitles','library_path','content_changed','mapping_quarantine'}.intersection(current['labels'])
    assert not row(old)['available'] and row(old)['retired_at']
    assert scan(cid,**arg)[0]['id']==current['id']
    calls=[]
    monkeypatch.setattr(path_repair,'notify',lambda p,t:calls.append((p,t)))
    monkeypatch.setattr(background_budget,'busy',lambda **k:False)
    assert path_repair.one()
    assert not target.exists() and calls==[(target,'Deleted')]
    assert Path(row(old)['labels']['mapping_quarantine']).exists()

def test_identical_reupload_with_new_object_id_and_emby_recreation(monkeypatch):
    cid=account()
    rid,target=stream(cid)
    old=target.read_bytes()
    job=workflow.create_job('Film',IDENT,resource_id=rid)
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE id=%s",(job['id'],))
        c.execute("UPDATE resources SET available=false,missing_since=now() WHERE id=%s",(rid,))
    monkeypatch.setattr(path_repair,'notify',lambda p,t:False if t=='Created' else None)
    path_repair.hide_mapping({},row(rid))
    assert not target.exists()
    assert not scan(cid,fid='13',fresh=False)[0]['available']
    assert scan(cid,fid='13')[0]['id']==rid
    monkeypatch.setattr(background_budget,'busy',lambda **kw:False)
    assert path_repair.one()
    saved=row(rid)
    assert target.read_bytes()==old and saved['available'] and saved['identity']==IDENT
    assert not saved['emby_item_id'] and not saved['verified_at'] and saved['labels']['reindex_return']
    monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'Film','id':123})
    monkeypatch.setattr(libraries,'binding',lambda *a:None)
    queued=recognition.queue_resource(rid,automatic=True)
    assert queued['id']!=str(job['id']) and not queued.get('skipped')
    with db.tx() as c:
        new=c.execute('SELECT generation,state,context FROM jobs WHERE id=%s',(queued['id'],)).fetchone()
    assert new['generation']==2 and new['state']=='verifying'
    assert new['context']['files'][0]['provider_hash']==A

def test_offline_low_edition_keeps_name_even_if_high_normalizes_identically(monkeypatch):
    cid=account()
    low,target=stream(cid)
    saved=target.read_bytes()
    with db.tx() as c:c.execute('UPDATE resources SET available=false,missing_since=now() WHERE id=%s',(low,))
    monkeypatch.setattr(path_repair,'notify',lambda *_:None)
    path_repair.hide_mapping({},row(low))
    high=resource('/drive/high/Film.mkv',IDENT,cid,B,size=200)
    db.save_setting('gateway_secret',seal({'token':'x'*40}))
    db.save_setting('automation',{'media_artwork':False})
    monkeypatch.setattr(libraries,'location',lambda *a:target.parent)
    monkeypatch.setattr(artwork,'prepare',lambda *a:config.ROOT/'metadata')
    monkeypatch.setattr(subtitles,'enqueue',lambda *_:None)
    from types import SimpleNamespace
    import shutil
    monkeypatch.setattr(shutil,'disk_usage',lambda _:SimpleNamespace(free=120*1024**3))
    entry=workflow.resource_entry(row(high))
    occupied=target.with_name('Film.'+str(high)[:8]+'.strm')
    occupied.write_text('not ours')
    new,=media._organize({'identity':IDENT,'context':{}},[entry],{'_title':'Film','id':123})
    assert new!=str(target) and str(high) in Path(new).read_text() and occupied.read_text()=='not ours'
    assert scan(cid)[0]['id']==low
    path_repair.restore_mapping(row(low))
    assert target.read_bytes()==saved and str(high) in Path(new).read_text()
    with db.tx() as c:c.execute('UPDATE resources SET available=false,missing_since=now() WHERE id=%s',(low,))
    path_repair.hide_mapping({},row(low))
    assert not target.exists() and Path(new).is_file() and row(high)['available']

def test_suppression_only_released_by_fresh_positive_after_deletion_finished():
    cid=account()
    key=digest(str(cid)+'\0'+PATH)
    with db.tx() as c:c.execute('INSERT INTO resource_suppressions(key) VALUES(%s)',(key,))
    assert not scan(cid)[0]
    with db.tx() as c:c.execute("UPDATE resource_suppressions SET removed_at=now() WHERE key=%s",(key,))
    assert scan(cid,fresh=False)==(None,True)
    assert scan(cid)[0]['available']


@pytest.mark.parametrize('status,probe,account_pause',[(503,True,False),(429,True,True),(403,True,True),(503,False,True)])
def test_single_bad_probe_does_not_disable_viewer_or_ignore_account_limits(monkeypatch,status,probe,account_pause):
    import httpx
    from fastapi import HTTPException
    from orchestrator import gateway,queue_service,stream_proxy
    from orchestrator.security import unseal
    from test_stream_proxy_and_login import setup_proxy
    cid,_=setup_proxy(monkeypatch)
    viewer='a'*64
    ref=gateway.choose('native','Player','ip',viewer,media_source_id='version',delivery=True)
    ticket=unseal(ref['ticket'])|{'system_probe':probe}
    real=httpx.Client
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **kw:real(transport=httpx.MockTransport(lambda req:httpx.Response(status))))
    with pytest.raises(HTTPException) as error:
        stream_proxy.response(stream_proxy.Request(ticket=seal(ticket),viewer=viewer,ua='Player',ip='ip'))
    assert error.value.status_code==503
    with db.tx() as c:
        assert c.execute("SELECT coalesce(circuit_until>now(),false) AS paused FROM connectors WHERE id=%s",(cid,)).fetchone()['paused']==account_pause
        assert not c.execute("SELECT 1 FROM proxy_transfers").fetchone()
        if not account_pause:
            assert not queue_service.stage_admission(c,{})[1]
            c.execute("UPDATE operation_leases SET expires_at=now()-interval '1 second' WHERE key=%s",('codec-backoff:'+str(cid),))
            assert queue_service.stage_admission(c,{})[1]==1
