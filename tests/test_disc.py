import io
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pycdlib
import pytest

from orchestrator import disc


def fixture_image(kind='m2ts', ambiguous=False, protected=False):
    image=pycdlib.PyCdlib();image.new(interchange_level=3,udf='2.60')
    if kind=='m2ts':
        image.add_directory('/BDMV',udf_path='/BDMV')
        directory='/BDMV/STREAM';names=['00001.M2TS','00002.M2TS']
        video=(b'\0'*4+b'\x47'+b'\0'*187)*600
    else:
        directory='/VIDEO_TS';names=['VTS_01_1.VOB','VTS_01_2.VOB']
        video=(b'\0\0\x01\xba'+b'\0'*2044)*60
    image.add_directory(directory,udf_path=directory)
    if protected:image.add_directory('/AACS',udf_path='/AACS')
    count=2 if kind=='vob' or ambiguous else 1
    for name in names[:count]:
        path=directory+'/'+name
        image.add_fp(io.BytesIO(video),len(video),path+';1',udf_path=path)
    dest=io.BytesIO();image.write_fp(dest);image.close()
    return dest.getvalue(),video*count


@pytest.mark.parametrize('kind',['m2ts','vob'])
def test_disc_uses_verified_ranges_and_exact_media_bytes(kind,monkeypatch):
    from orchestrator import background_budget
    original,selected=fixture_image(kind);requests=[]
    def upstream(request):
        header=request.headers['range'];requests.append(header)
        start,stop=map(int,header.removeprefix('bytes=').split('-'))
        return httpx.Response(206,headers={'Content-Range':f'bytes {start}-{stop}/{len(original)}'},stream=httpx.ByteStream(original[start:stop+1]))
    monkeypatch.setattr(disc,'endpoint',lambda *a:None)
    monkeypatch.setattr(background_budget,'playback_active',lambda:False)
    reference={'url':'http://openlist/p/fixture.iso','headers':{},'host':'openlist','allow_private':True}
    with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        image=disc.RemoteImage(client,reference,len(original))
        view=disc.inspect(image,len(original))
    assert view['extension']==kind and view['length']==len(selected) and len(requests)<16
    spans=disc.ranges(view,23,len(selected)-34)
    assert b''.join(original[start:end+1] for start,end in spans)==selected[23:-33]
    row={'path':'/disc.iso','size':len(original),'provider_hash':'fixture','labels':{'disc_stream':view|{'hash':'fixture'}}}
    assert disc.projection(row)==row['labels']['disc_stream']
    assert disc.projection(row|{'provider_hash':'changed'}) is None


@pytest.mark.parametrize('ambiguous,protected',[(True,False),(False,True)])
def test_disc_leaves_uncertain_or_protected_image_in_review(ambiguous,protected):
    image,_=fixture_image(ambiguous=ambiguous,protected=protected)
    with pytest.raises(disc.Review):disc.inspect(io.BytesIO(image),len(image))


def test_udf_only_volume_has_no_iso9660_catalog(monkeypatch):
    from orchestrator import background_budget,udf_image
    try:udf_image.library()
    except disc.Review:pytest.skip('system libudfread is unavailable off the deployment platform')
    monkeypatch.setattr(background_budget,'playback_active',lambda:False)
    hybrid,selected=fixture_image()
    volume=bytearray(hybrid)
    sectors=[hybrid[i*2048:(i+1)*2048] for i in range(16,24)]
    udf=[sector for sector in sectors if sector[1:6] in (b'BEA01',b'NSR02',b'NSR03',b'TEA01')]
    assert len(udf)==3
    volume[16*2048:24*2048]=b''.join(udf).ljust(8*2048,b'\0')
    view=disc.inspect(io.BytesIO(volume),len(volume))
    assert view['length']==len(selected)
    assert b''.join(volume[start:start+length] for start,length in view['extents'])==selected


def test_rejects_whole_iso_and_wrong_origin_span():
    assert not disc.exact_range(httpx.Response(200),1,2,100)
    assert not disc.exact_range(httpx.Response(206,headers={'Content-Range':'bytes 2-3/100'}),1,2,100)


def test_proxy_translates_a_seek_across_two_original_extents(monkeypatch):
    from orchestrator import db,stream_proxy
    original=b'----ABCD------EFGHIJKL----'
    view={'extents':[[4,4],[14,8]],'length':12,'extension':'m2ts','original_size':len(original),'hash':'fixture'}
    row={'path':'/fixture.iso','size':len(original),'provider_hash':'fixture','config':{},'emby_source_id':'disc-source',
         'labels':{'disc_image':True,'disc_stream':view}}
    ticket={'mode':'proxy','expires':2**40,'viewer':'viewer','ua':'fixture','ip':'127.0.0.1','url':'http://openlist/p/fixture.iso',
            'host':'openlist','allow_private':True,'headers':{},'resource':'r','connector':'c','mapping_version':1}
    seen=[]
    def upstream(request):
        header=request.headers['range'];seen.append(header)
        start,end=map(int,header.removeprefix('bytes=').split('-'))
        return httpx.Response(206,headers={'Content-Range':f'bytes {start}-{end}/{len(original)}'},
                              stream=httpx.ByteStream(original[start:end+1]))
    monkeypatch.setattr(stream_proxy,'unseal',lambda _:ticket)
    monkeypatch.setattr(stream_proxy,'try_transfer',lambda *a:(row,False))
    monkeypatch.setattr(stream_proxy,'settings',lambda :{'seek_wait_seconds':1,'max_transfers':1,'range_cache_mib':0,'limit_kib':1048576,'native_cdn_auto':False})
    monkeypatch.setattr(stream_proxy,'endpoint',lambda *a:None)
    monkeypatch.setattr(db,'tx',lambda :nullcontext(SimpleNamespace(execute=lambda *a:None)))
    monkeypatch.setattr(db,'audit',lambda *a:None)
    client=httpx.Client
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **kw:client(transport=httpx.MockTransport(upstream)))
    request=stream_proxy.Request(ticket='0'*40,viewer='viewer',ua='fixture',ip='127.0.0.1',range='bytes=1-8')
    admitted=[]
    def admit(*,drive):
        admitted.append(drive)
        return 1,None
    response=stream_proxy.response(request,admit=admit)
    assert admitted==[('c','disc-source','proxy')]
    async def consume():return b''.join([chunk async for chunk in response.body_iterator])
    try:assert asyncio.run(consume())==b'BCDEFGHI'
    finally:response.finish()
    assert response.status_code==206 and response.headers['Content-Range']=='bytes 1-8/12'
    assert seen==['bytes=5-7','bytes=14-18']


def test_rescraping_disc_keeps_the_playable_filename_and_original_size():
    from orchestrator import workflow
    row={'id':'capture','connector_id':'cloud','path':'/movies/Test.iso','size':30,'provider_hash':'x',
         'labels':{'disc_image':True,'disc_stream':{'length':20,'extension':'m2ts','extents':[[4,20]],'original_size':30,'hash':'x'}}}
    entry=workflow.resource_entry(row)
    assert (entry['name'],entry['path'],entry['size'])==('Test.m2ts','/movies/Test.iso',30)


def test_artwork_links_are_counted_once_and_replace_without_mutating_original(tmp_path,monkeypatch):
    from orchestrator import artwork,config,lite_storage,media,db
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(db,'setting',lambda _,default=None:default)
    original=tmp_path/'metadata'/'one.jpg';original.parent.mkdir();original.write_bytes(b'first artwork')
    alias=tmp_path/'library'/'series'/'thumb.jpg'
    artwork.link_image(original,alias)
    assert original.samefile(alias) and lite_storage.sizes()==len(original.read_bytes())
    media.atomic_write(alias,b'new artwork')
    assert original.read_bytes()==b'first artwork' and alias.read_bytes()==b'new artwork'
