import io
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from orchestrator import artwork, artwork_quality, artwork_refresh, config


def encoded(width,height,color='navy'):
    result=io.BytesIO()
    Image.new('RGB',(width,height),color).save(result,'JPEG',quality=95)
    return result.getvalue()


def test_tv_profile_uses_larger_source_and_never_upscales():
    target=artwork_quality.PROFILES['tv']['backdrop']
    result=artwork.jpeg(encoded(2672,1503),target)
    with Image.open(io.BytesIO(result)) as image:
        assert image.size==(1600,900)
    with Image.open(io.BytesIO(artwork.jpeg(encoded(780,439),target))) as image:
        assert image.size==(780,439)
    assert len(result)<=target.kib*1024
    urls=artwork.provider_images({'backdrop_path':'/test.jpg'},'backdrop','tv')
    assert [url.split('/')[-2] for url in urls]==['original','w1280','w780']


def test_forecast_accounts_for_sharing_episode_backgrounds():
    sizes=artwork_quality.estimate
    assert sizes('tv',30000,.64)<sizes('large',30000,.64)
    assert sizes('tv',30000,.0)<sizes('tv',30000,1)
    assert sizes('tv',30000,.64)>sizes('compact',30000,.64)


def test_measured_forecast_counts_regenerable_cache_once_and_keeps_tiers_distinct():
    measured={'allocated':730*2**20,'reclaimable_cache_bytes':80*2**20,
              'artwork_bytes':{'poster':250*2**20,'backdrop':160*2**20,'episode':80*2**20}}
    forecasts={profile:artwork_quality.measured_estimate(profile,'tv',1700,30000,measured,128*2**20)
               for profile in artwork_quality.PROFILES}
    assert forecasts['tv']==round(650*2**20*30000/1700+128*2**20)
    assert forecasts['compact']<forecasts['tv']<forecasts['large']


def test_movie_backdrop_uses_one_file_and_checks_folder_identity(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    identity={'source':'tmdb','media_id':71,'media_type':'movie'}
    directory=tmp_path/'library'/'fixture'
    directory.mkdir(parents=True)
    file=directory/'fixture.strm'
    file.touch()
    assert artwork.movie_backdrop_path(file,identity) is None
    nfo=directory/'movie.nfo'
    nfo.write_text('<movie><uniqueid type="tmdb">71</uniqueid></movie>')
    assert artwork.movie_backdrop_path(file,identity)==directory/'backdrop.jpg'
    assert artwork.movie_backdrop_path(file,identity|{'media_id':72}) is None
    (directory/'artwork.json').write_text('{"backdrop":{"source":"placeholder"}}')
    assert 'Backdrop' not in artwork.presentation_roles(directory,identity)
    (directory/'artwork.json').write_text('{"backdrop":{"source":"first_frame"}}')
    roles=artwork.presentation_roles(directory,identity)
    assert roles['Backdrop']==roles['Thumb'] and roles['Primary']!=roles['Backdrop']


def test_movie_image_list_is_bound_to_verified_provider_id(monkeypatch):
    identity={'source':'tmdb','media_id':71,'media_type':'movie'}
    metadata={'id':71}
    calls=[]
    def get(path,**query):
        calls.append(path)
        return {'id':71,'backdrops':[{'file_path':'/portrait.jpg','width':640,'height':800},
                                     {'file_path':'/scene.jpg','width':1920,'height':1080}]}
    monkeypatch.setattr('orchestrator.db.connectors',lambda _: [{}])
    monkeypatch.setattr('orchestrator.media.TMDB',lambda _:SimpleNamespace(get=get))
    assert artwork.movie_image_metadata(identity,metadata)['_backdrop_paths']==['/scene.jpg']
    assert artwork.movie_image_metadata(identity|{'media_id':72},metadata)==metadata
    assert calls==['movie/71/images']


def test_quality_replaces_only_a_matching_sidecar(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(artwork_refresh,'confirm_idle',lambda:None)
    monkeypatch.setattr('orchestrator.lite_storage.admit',lambda *_:True)
    monkeypatch.setattr(artwork_refresh,'native_role',lambda *_:True)
    monkeypatch.setattr(artwork_refresh,'trim_managed_backgrounds',lambda *_:False)
    canonical=tmp_path/'metadata'/'fixture'/'backdrop.jpg'
    canonical.parent.mkdir(parents=True)
    canonical.write_bytes(encoded(780,439))
    canonical.with_name('artwork.json').write_text(
        '{"backdrop":{"source":"tmdb","url":"https://image.tmdb.org/t/p/w780/test.jpg"}}',encoding='utf-8')
    cache=artwork.cache_path('https://image.tmdb.org/t/p/w780/test.jpg')
    artwork.link_image(canonical,cache)
    owned=tmp_path/'library'/'a-landscape.jpg'
    custom=tmp_path/'library'/'custom-landscape.jpg'
    artwork.link_image(canonical,owned)
    custom.write_bytes(encoded(800,450,'orange'))
    previous=custom.read_bytes()
    seen=[]
    def fetch(url,path,*,replace,variant):
        seen.append(url)
        Path(path).write_bytes(artwork.jpeg(encoded(1920,1080,'green'),variant))
        return True
    monkeypatch.setattr(artwork,'fetch',fetch)
    assert artwork_refresh.lift(None,'tv',canonical,'backdrop','backdrop',{'backdrop_path':'/test.jpg'},
                               [('7','Thumb',[owned,custom])],'Fixture')
    assert 'original' in seen[0] and canonical.samefile(owned)
    assert not cache.exists()
    with Image.open(canonical) as image:assert image.size==(1600,900)
    assert custom.read_bytes()==previous


def test_downgrade_only_recompresses_owned_artwork_with_permission(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(artwork_refresh,'confirm_idle',lambda:None)
    monkeypatch.setattr('orchestrator.lite_storage.admit',lambda *_:True)
    monkeypatch.setattr(artwork_refresh,'native_role',lambda *_:True)
    monkeypatch.setattr(artwork_refresh,'trim_managed_backgrounds',lambda *_:False)
    original=tmp_path/'metadata'/'fixture'/'poster.jpg'
    original.parent.mkdir(parents=True)
    original.write_bytes(encoded(1280,1920))
    url='https://image.tmdb.org/t/p/original/test.jpg'
    original.with_name('artwork.json').write_text(
        '{"poster":{"source":"tmdb","profile":"large","url":"'+url+'"}}',encoding='utf-8')
    history=original.parent/'history'/'retained.jpg'
    cache=artwork.cache_path(url,artwork_quality.PROFILES['large']['poster'])
    for alias in (cache,history):artwork.link_image(original,alias)
    sidecar=tmp_path/'library'/'fixture-poster.jpg'
    artwork.link_image(original,sidecar)
    monkeypatch.setattr(artwork,'provider_image',lambda *_,**__: {})
    rows=[('cast','Primary',[sidecar])]
    assert not artwork_refresh.lift(None,'compact',original,'poster','poster',{},rows,'Fixture')
    assert artwork_refresh.lift(None,'compact',original,'poster','poster',{},rows,'Fixture',compress_existing=True)
    assert sidecar.samefile(original) and history.samefile(cache) and not original.samefile(history)
    with Image.open(original) as image:assert image.size==(720,1080)
    with Image.open(history) as image:assert image.size==(1280,1920)


def test_cleanup_keeps_only_one_preferred_native_background(monkeypatch):
    monkeypatch.setattr(artwork_refresh,'confirm_idle',lambda:None)
    calls=[]
    images=[{'ImageType':'Thumb','Width':1600,'Height':900,'Path':'/media/jianwei/main.jpg'},
            {'ImageType':'Backdrop','ImageIndex':0,'Path':'/config/metadata/one.jpg'},
            {'ImageType':'Backdrop','ImageIndex':1,'Path':'/config/metadata/two.jpg'},
            {'ImageType':'Backdrop','ImageIndex':2,'Path':'/external/hand-made.jpg'}]
    def api(method,path,**kwargs):
        calls.append((method,path))
        return SimpleNamespace(json=lambda:images)
    assert artwork_refresh.trim_managed_backgrounds(SimpleNamespace(api=api),'9','Thumb')
    assert calls[1:]==[('DELETE','/Items/9/Images/Backdrop/1'),('DELETE','/Items/9/Images/Backdrop/0')]


def test_refresh_recognizes_real_series_and_season_directories(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(artwork_refresh.media,'metadata_guard',lambda identity:nullcontext())
    monkeypatch.setattr('orchestrator.lite_storage.admit',lambda amount:True)
    show=tmp_path/'library'/'Series'
    season=show/'Season 01'
    season.mkdir(parents=True)
    file=season/'Episode.strm'
    file.touch()
    native=[{'Id':'71','Type':'Series','Path':'/media/jianwei/Series','ProviderIds':{'Tmdb':'12'}},
            {'Id':'72','Type':'Season','Path':'/media/jianwei/Series/Season 01','IndexNumber':1}]
    emby=SimpleNamespace(api=lambda *_,**__:SimpleNamespace(json=lambda:{'Items':native}))
    touched=[]
    monkeypatch.setattr(artwork_refresh,'lift',lambda *args,**kwargs:touched.extend(args[6]) or True)
    identity={'media_type':'tv','source':'tmdb','media_id':12,'season':1,'episode':2}
    assert artwork_refresh.refresh_series(emby,'tv',identity,{'SeriesId':'71','SeasonId':'72'},file,{}, {},'Series')
    assert touched==[('71','Primary',[show/'poster.jpg']),('71','Backdrop',[show/'backdrop.jpg']),
                     ('72','Primary',[season/'poster.jpg',show/'season01-poster.jpg'])]
    touched.clear()
    assert not artwork_refresh.refresh_series(emby,'tv',identity,{'SeriesId':'71','SeasonId':'72'},file,{}, {},'Series')
    assert not touched




def test_ultra_roundtrip_reclaims_old_cache_even_when_emby_yields(tmp_path,monkeypatch):
    import pytest
    from orchestrator.adapters import Deferred
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(artwork_refresh,'confirm_idle',lambda:None)
    monkeypatch.setattr('orchestrator.lite_storage.admit',lambda *_:True)
    monkeypatch.setattr(artwork_refresh,'trim_managed_backgrounds',lambda *_:False)
    original=encoded(3840,2160)
    def fetch(url,dest,replace=False,variant=None):
        data=artwork.jpeg(original,variant)
        dest.parent.mkdir(parents=True,exist_ok=True)
        dest.write_bytes(data)
        artwork.link_image(dest,artwork.cache_path(url,variant))
        return True
    monkeypatch.setattr(artwork,'fetch',fetch)
    source=tmp_path/'metadata'/'fixture'/'backdrop.jpg'
    alias=tmp_path/'library'/'backdrop.jpg'
    source.parent.mkdir(parents=True)
    args=(source,'backdrop','backdrop',{'backdrop_path':'/art.jpg'},[('9','Backdrop',[alias])],'test')
    monkeypatch.setattr(artwork_refresh,'native_role',lambda *_:False)
    assert artwork_refresh.lift(None,'ultra',*args)
    artwork.link_image(source,alias)
    with Image.open(source) as pic:assert pic.size==(3840,2160)
    cache=artwork.cache_path('https://image.tmdb.org/t/p/original/art.jpg',artwork_quality.PROFILES['ultra']['backdrop'])
    assert cache.samefile(source)
    def defer(*args):raise Deferred('busy',retry_after=10)
    monkeypatch.setattr(artwork_refresh,'native_role',defer)
    with pytest.raises(Deferred):artwork_refresh.lift(None,'compact',*args,compress_existing=True)
    assert not cache.exists() and alias.samefile(source)
    with Image.open(alias) as pic:assert pic.size==(960,540)
    monkeypatch.setattr(artwork_refresh,'native_role',lambda *_:False)
    assert artwork_refresh.lift(None,'ultra',*args)
    assert cache.samefile(source) and alias.samefile(source)
    with Image.open(alias) as pic:assert pic.size==(3840,2160)
    source.write_bytes(encoded(900,500))
    assert not artwork_refresh.lift(None,'compact',*args,compress_existing=True)
    with Image.open(source) as pic:assert pic.size==(900,500)


def test_profile_forecast_interpolates_during_a_refresh():
    start=artwork_quality.effective_sizes('tv',{})
    state={'profile':'large','checked':0,'total':100,'baseline':start}
    assert artwork_quality.effective_sizes('large',state)==start
    assert artwork_quality.effective_sizes('large',dict(state,checked=50))['backdrop']==252
    assert artwork_quality.effective_sizes('large',dict(state,checked=100))['backdrop']==320
