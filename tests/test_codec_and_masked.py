from orchestrator import db,workflow,queue_service,queue_capacity,nfo_evidence as nf
from test_workflow import isolated,IDENT
import uuid

def test_one_available_probe_and_independent_jobs():
    jobs=[workflow.create_job(str(i),IDENT|{'media_id':7300+i}) for i in range(5)]
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing',progress=96,next_run=now()-interval '2 minutes'")
    assert queue_service.ready_lanes(False)['workflow_concurrency']==1
    with db.tx() as c:
        c.execute("UPDATE jobs SET lease_until=now()+interval '2 minutes' WHERE id=%s",(jobs[0]['id'],))
    assert queue_service.ready_lanes(False)['workflow_concurrency']==0
    with db.tx() as c:
        c.execute("UPDATE jobs SET progress=80 WHERE id=%s",(jobs[1]['id'],))
        c.execute("UPDATE jobs SET cancel_requested=true WHERE id=%s",(jobs[2]['id'],))
    assert queue_service.ready_lanes(False)['workflow_concurrency']==2
    snapshot=queue_capacity.snapshot({})
    assert snapshot['waiting']['codec_ready']==2
    assert snapshot['stages']['codec']==snapshot['stages']['importing']==1

def test_only_exact_masked_series_and_episode():
    path='/drive/anime/某****/S01.国语/S01E1117.国语.mp4'
    row={'connector_id':uuid.uuid4(),'available':True,'path':path}
    assert nf.candidate(row)=='/drive/anime/某****/tvshow.nfo'
    for bad in ('S01E1117-1120','S02E1117','wrong.S01E1117','S01E0000','../S01E1117'):
        assert not nf.candidate(row|{'path':path.replace('S01E1117',bad)})
    for key in ('content_changed','invalid_media','library_detached'):
        assert not nf.candidate(row|{'labels':{key:True}})

def test_dual_identity_nfo_must_agree_with_provider():
    row={'connector_id':uuid.uuid4(),'available':True,'path':'/drive/anime/A***/S01/S01E1011.mp4'}
    xml=b'<tvshow><title>Name</title><year>2001</year><tmdbid>99</tmdbid><uniqueid type="tvdb">42</uniqueid></tvshow>'
    hint=nf.parse(xml)
    assert hint=={'title':'Name','tmdb':99,'year':2001,'tvdb':42}
    assert not nf.parse(xml.replace(b'</tvshow>',b'<tvdbid>13</tvdbid></tvshow>'))
    assert not nf.parse(b'<!DOCTYPE x>'+xml)
    assert not nf.parse(xml+b' '*65536)
    meta={'name':'Name','first_air_date':'2001-03-04','id':99,'external_ids':{'tvdb_id':42},
          '_season':{'season_number':1,'episodes':[{'episode_number':1011}]}}
    parsed={'season':1,'episode':1011}
    for changed in ({'name':'Other'},{'id':100},{'external_ids':{}},{'_season':{}},{'first_air_date':'2002-12-31'}):
        assert not nf.verify(row,parsed,hint,meta|changed)
    db.save_setting(nf.key(row),{'hint':hint,'until':4102444800})
    assert nf.verify(row,parsed,hint,meta)
    with db.tx() as c:
        assert nf.confirmed(c,row)
        assert not nf.confirmed(c,row|{'connector_id':uuid.uuid4()})


def test_long_season_episode_storage_does_not_corrupt_inventory():
    from orchestrator import media,request_inventory,config
    from orchestrator.security import digest
    import json
    episode={'media_type':'tv','source':'tmdb','media_id':71,'season':1,'episode':1117}
    parent={k:v for k,v in episode.items() if k!='episode'}
    data={'id':71,'status':'Ended','_identity':parent,'_season':{'season_number':1,'episodes':[
        {'episode_number':i,'season_number':1,'overview':'story '*60} for i in range(1,1226)]}}
    put=lambda identity,content: media.atomic_write(config.ROOT/'metadata'/digest(media.asset_key(identity))/'metadata.json',json.dumps(content).encode())
    put(parent,data)
    item=media.from_season(episode,False)
    assert item['_identity']==episode and item['_single_episode_snapshot']
    assert len(json.dumps(item))<len(json.dumps(data))//100
    assert item['_season']['episodes']==[data['_season']['episodes'][1116]]
    assert not media.from_season(episode|{'episode':1300},False)
    assert not media.from_season(episode,True)
    assert not media.from_season(episode|{'media_id':72},False)
    put(episode,item)
    assert request_inventory.cached_metadata(parent,[{'identity':episode}])==data
    assert not request_inventory.cached_metadata(episode,[])
