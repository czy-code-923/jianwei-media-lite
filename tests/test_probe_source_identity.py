"""Offline PlaybackInfo and incremental notification checks, no external services."""
import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from orchestrator import background_budget,config,db,emby_streams,libraries,library_routes,probe_guard,workflow
from orchestrator.adapters import Deferred,Emby,NoMediaTracks


RID='a6eb962e-47a5-4f0a-9b13-e9bf7c6bd518'
OTHER='ce90be8e-6e7f-4066-9fae-1fb622098828'
URL='http://lite:8080/media/internal/source/'+RID+'/Film.mkv?sig=fixture'
TRACK={'Type':'Video','Codec':'hevc','Index':0}
RESOURCE={'id':uuid.UUID(RID),'path':'/drive/Film.mkv','size':123456,'provider_hash':'a'*40,
          'emby_item_id':'movie','emby_source_id':'pending','labels':{},'connector_id':uuid.UUID(OTHER)}
SOURCE={'Id':'final','Path':URL,'Size':123456,'MediaStreams':[TRACK]}


def native(monkeypatch,sources):
    monkeypatch.setattr(background_budget,'busy',lambda **kw:False)
    monkeypatch.setattr(background_budget,'playback_active',lambda:False)
    monkeypatch.setattr(probe_guard,'permission',nullcontext)
    server=object.__new__(Emby)
    def api(method,path,**kw):
        if path=='/Users':
            return SimpleNamespace(json=lambda:[{'Id':'admin','Policy':{'IsAdministrator':True}}])
        assert method=='POST' and path=='/Items/movie/PlaybackInfo'
        assert kw['json']['MediaSourceId']=='pending' and not kw['json']['EnableTranscoding']
        return SimpleNamespace(json=lambda:{'MediaSources':sources})
    monkeypatch.setattr(server,'api',api)
    return server


def test_changed_native_id_persists_only_after_exact_probe(monkeypatch):
    from orchestrator import replicas
    server=native(monkeypatch,[SOURCE])
    writes=[]
    def execute(sql,args):
        if sql.lstrip().startswith('SELECT'):
            return SimpleNamespace(fetchone=lambda:RESOURCE)
        writes.append(args)
        return SimpleNamespace(fetchone=lambda:{'id':RESOURCE['id']})
    monkeypatch.setattr(db,'tx',lambda:nullcontext(SimpleNamespace(execute=execute)))
    monkeypatch.setattr(workflow,'cleanup_uploaded',lambda job:None)
    monkeypatch.setattr(replicas,'plan_job',lambda job:None)
    done=[]
    monkeypatch.setattr(workflow,'transition',lambda job,state,progress,ctx:done.append((state,progress)))
    ctx={'artwork_synced':True,'files':[{'id':RID,'size':RESOURCE['size']}]}
    workflow.finish_import({'identity':{'media_type':'movie'},'context':ctx},server,{})
    assert writes[0][0].obj['playback_tracks']=={
        'source':'final','bytes':123456,'hash':'a'*40,'streams':[TRACK]}
    assert writes[0][1]=='final' and writes[0][-3]=='pending'
    assert writes[1]==('final',RID,'movie','pending')
    assert done==[('completed',100)] and ctx['native_probed']==[RID]


@pytest.mark.parametrize('sources',[
    [SOURCE|{'Path':URL.replace(RID,OTHER)}],
    [SOURCE|{'Id':'pending','Path':URL.replace(RID,OTHER)}],
    [SOURCE|{'Path':URL.replace('lite:8080','lite:8080@foreign.invalid')}],
    [SOURCE|{'Path':URL.replace(RID,OTHER)+'&file='+RID}],
    [SOURCE|{'Path':'/somewhere/'+RID+'/Film.mkv'}],
    [SOURCE|{'Path':URL.replace(RID,RID+'0')}],
    [SOURCE|{'Path':URL.replace('Film.mkv','%2e%2e%2f'+OTHER+'%2fFilm.mkv')}],
    [SOURCE,SOURCE|{'Path':URL.replace(RID,OTHER)}],
    [SOURCE|{'Size':0}], [SOURCE|{'Size':123455}],
    [SOURCE,SOURCE|{'Id':'another'}], [SOURCE,SOURCE|{'Id':'pending'}],
    [SOURCE|{'Id':'pending','Path':URL.replace(RID,OTHER)},SOURCE],
    [SOURCE|{'Id':'pending'},SOURCE|{'Id':'pending'}],
])
def test_untrusted_ambiguous_or_wrong_size_source_rejected(monkeypatch,sources):
    with pytest.raises(Deferred):
        native(monkeypatch,sources).probe('movie','pending',resource=RESOURCE)


def test_missing_track_and_missing_identity_never_authorize_id_change(monkeypatch):
    with pytest.raises(NoMediaTracks):
        native(monkeypatch,[SOURCE|{'MediaStreams':[]}]).probe('movie','pending',resource=RESOURCE)
    with pytest.raises(NoMediaTracks):
        native(monkeypatch,[SOURCE]).probe('movie','pending')
    assert not emby_streams.verified_probe(SOURCE|{'Path':URL.replace(RID,OTHER)},RESOURCE)
    assert not emby_streams.verified_probe(SOURCE|{'Size':200},RESOURCE)
    assert not emby_streams.verified_probe(SOURCE|{'MediaStreams':[TRACK|{'Index':None}]},RESOURCE)


def test_native_mapping_accepts_exact_replica_and_rejects_stale_or_ambiguous_anchor():
    path='/media/jianwei/movies/Film.strm'
    local=SOURCE|{'Path':path}
    assert emby_streams.mapped_source([local],path,RESOURCE)==local
    assert not emby_streams.mapped_source([SOURCE|{'Path':URL.replace(RID,OTHER)}],path,RESOURCE)
    assert not emby_streams.mapped_source([local,SOURCE],path,RESOURCE)
    replica=RESOURCE|{'id':uuid.UUID(OTHER),'labels':{'strm_anchor':RID}}
    assert emby_streams.mapped_source([SOURCE],path,replica)==SOURCE
    assert not emby_streams.mapped_source([SOURCE|{'Path':URL.replace(RID,OTHER)}],path,replica)


def test_dsf_requires_an_audio_track():
    resource=RESOURCE|{'path':'/drive/Album.Track01.DSF'}
    track={'Type':'Audio','Codec':'dsd_lsbf','Index':0}
    assert emby_streams.verified_probe(SOURCE|{'MediaStreams':[track]},resource)['streams']==[track]
    assert not emby_streams.verified_probe(SOURCE,resource)
    assert not emby_streams.verified_probe(SOURCE|{'MediaStreams':[track]},RESOURCE)


@pytest.mark.parametrize('url',['http://local/'+RID,'http://jianwei-scheduler/internal/source/'+RID])
def test_legacy_anchor_is_accepted_only_for_exact_path_repair(url):
    path='/media/jianwei/movie/Film.strm'
    source=SOURCE|{'Path':url}
    assert emby_streams.mapped_source([source],path,RESOURCE,repair=True)==source
    assert not emby_streams.probe_source([source],RESOURCE)
    for bad in (url+'0',url.replace(RID,OTHER)+'?original='+RID,url.replace('http://','http://user@')):
        assert not emby_streams.mapped_source([source|{'Path':bad}],path,RESOURCE,repair=True)


def test_repair_rejects_similar_filename_ambiguous_version_and_stale_uuid(monkeypatch):
    from orchestrator import mappings
    row=RESOURCE|{'available':True,'retired_at':None,'identity':{'media_id':10},
                  'labels':{'library_path':'/data/library/Film.strm'}}
    path='/media/jianwei/Film.strm'
    item={'Id':'other','Path':path,'MediaSources':[SOURCE]}
    monkeypatch.setattr(db,'tx',lambda:pytest.fail('uncertain native binding must leave rows untouched'))
    assert not mappings.native_path('/data/library-copy/Film.strm')
    assert not mappings.native_path('/data/library/../private/Film.strm')
    for found in ([item|{'Path':'/media/jianwei/Other/Film.strm'}],[item,item|{'Id':'duplicate'}],
                  [item|{'MediaSources':[SOURCE|{'Path':URL.replace(RID,OTHER)}]}],
                  [item|{'MediaSources':[SOURCE|{'Size':999}]}],
                  [item|{'MediaSources':[SOURCE,SOURCE|{'Id':'duplicate'}]}],
                  [item|{'MediaSources':[{'Id':'missing'}]}]):
        emby=SimpleNamespace(api=lambda *a,**kw:SimpleNamespace(json=lambda:{'Items':[]}),
                             find=lambda identity:found)
        assert not mappings.repair(row,emby)


@pytest.mark.parametrize('kind',['movie','tv'])
def test_other_edition_does_not_suppress_exact_path_renotification(monkeypatch,tmp_path,kind):
    from orchestrator import duplicates,media
    monkeypatch.setattr(config,'ROOT',tmp_path)
    folder=tmp_path/'library'/'catalogue'
    path=folder/'Edition'/'Film.strm'
    path.parent.mkdir(parents=True)
    path.write_text(URL)
    native_path,root=workflow.emby_paths([path,folder])
    library={'paths':[root]}
    events=[]
    server=SimpleNamespace(find=lambda identity:[{'Id':'old','Path':root+'/Old/Film.strm'}],
                           changed=events.append)
    clock=[1000]
    monkeypatch.setattr(workflow,'time',SimpleNamespace(time=lambda:clock[0]))
    monkeypatch.setattr(db,'tx',lambda:nullcontext(SimpleNamespace(
        execute=lambda *args:SimpleNamespace(fetchone=lambda:None))))
    monkeypatch.setattr(db,'connectors',lambda kind:[{}])
    monkeypatch.setattr(workflow,'adapter',lambda row:server)
    monkeypatch.setattr(background_budget,'playback_active',lambda:False)
    monkeypatch.setattr(library_routes,'apply_job',lambda job:{})
    monkeypatch.setattr(media,'metadata',lambda *args:{})
    monkeypatch.setattr(libraries,'refresh_for_import',lambda emby:None)
    monkeypatch.setattr(libraries,'binding',lambda *args:library)
    monkeypatch.setattr(duplicates,'before_import',lambda job:False)
    ctx={'organized':[str(path)],'files':[{'id':RID}],'paths_notified_at':1000,'paths_notified':True}
    job={'id':RID,'identity':{'media_type':kind},'title':'Fixture','context':ctx,
         'state':'importing','progress':90,'policy':{},'cancel_requested':False}
    for clock[0],expected in [(1089,0),(1090,1),(1389,1),(1390,2),(5000,2)]:
        with pytest.raises(Deferred):workflow.step(job)
        assert len(events)==expected
    assert events==[[native_path,root+'/Edition']]*2
    assert not workflow.notify_missing_paths(server,library,{'organized':[str(path)]},{root+'/Old/Film.strm'})


def test_path_notifications_are_bounded_and_stay_inside_the_selected_library(monkeypatch,tmp_path):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    root=tmp_path/'library'/'Films'
    root.mkdir(parents=True)
    paths=[root/(str(i)+'.strm') for i in range(56)]
    for path in paths[1:]:path.write_text(URL)
    native=workflow.emby_paths(paths)
    server=SimpleNamespace(changed=lambda batch:events.append(batch))
    events=[]
    assert not workflow.notify_missing_paths(server,None,{'organized':paths},set(native))
    with pytest.raises(Deferred):
        workflow.notify_missing_paths(server,{'paths':['/media/jianwei/Other']},{'organized':paths},set(native))
    library={'paths':workflow.emby_paths([root])}
    assert workflow.notify_missing_paths(server,library,{'organized':paths},set(native)-{native[2]})
    assert events==[[native[1],*native[3:52]]]
