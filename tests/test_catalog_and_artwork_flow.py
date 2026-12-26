import io
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image

from orchestrator import artwork, artwork_refresh, config, emby_images, libraries, replicas
from orchestrator.adapters import Deferred
from orchestrator.poster_repair import fingerprint


def test_native_order_is_scoped_and_verified(monkeypatch):
    catalog=[{'Name':name,'ItemId':str(i)} for i,(_,name,_) in enumerate(libraries.CATALOG)]
    catalog.insert(0,{'Name':'自建','ItemId':'100'})
    sorted_rows=libraries.ordered(catalog[::-1])
    assert [r['Name'] for r in sorted_rows[:3]]==['华语电影','国产剧','国漫']
    assert [r['Name'] for r in sorted_rows[-5:]]==['自建','综艺','纪录片','演唱会','音乐']
    writes=[]
    options={'OrderedViews':[],'SubtitleLanguagePreference':'chi','ExcludedSubFolders':['keep']}
    def api(method,path,**kwargs):
        if method=='POST':
            assert path=='/Users/u/Configuration'
            writes.append(kwargs['json'])
            options.update(kwargs['json'])
            return
        data={'/Library/VirtualFolders':catalog,'/Users':[{'Id':'u'}],
              '/Users/u':{'Configuration':options,'Policy':{'EnableAllFolders':False,'EnabledFolders':['guid']}},
              '/Users/u/Views':{'Items':[{'Id':k} for k in options['OrderedViews'] or ['15','1','0']]}}
        return SimpleNamespace(json=lambda:data[path])
    monkeypatch.setattr(libraries,'record_catalog',lambda *_:None)
    monkeypatch.setattr(libraries.db,'audit',lambda *_:None)
    for _ in range(2):assert libraries.apply_order(SimpleNamespace(api=api))['ok']
    assert writes==[{'OrderedViews':['0','1','15'],'SubtitleLanguagePreference':'chi','ExcludedSubFolders':['keep']}]


@pytest.mark.parametrize('kind,role,native,prefix',[('Series','Backdrop','wide','jw-wide-'),
    ('Movie','Backdrop','wide','jw-wide-'),('Episode','Primary','scene','jw-still-')])
def test_signed_wide_roles_are_confined_to_current_item(kind,role,native,prefix):
    before={'Type':kind,'Id':'33','ImageTags':{'Primary':'scene'}}
    if role=='Backdrop':before['BackdropImageTags']=[native]
    row=emby_images.image_tags(before,'secret','account','c'*64)
    tag=row['ImageTags']['Thumb']
    original,expiry,session,proof=emby_images.TAG.fullmatch(tag).groups()
    assert original==prefix+native
    def signature(item,role):
        return emby_images.signature('secret','account',item,role,0,original,expiry,session)
    assert proof==signature('33','Thumb')
    assert proof!=signature('34','Thumb') and proof!=signature('33','Primary')
    assert 'Thumb' not in emby_images.image_tags({'Id':'1','Type':'Movie','ImageTags':{'Primary':'poster'}},'k','c','a'*64)['ImageTags']


def test_refresh_client_retries_slot_only_and_expires_reads_on_mutation(monkeypatch):
    calls=[]
    monkeypatch.setattr(artwork_refresh,'confirm_idle',lambda:None)
    monkeypatch.setattr(artwork_refresh.time,'sleep',lambda _:None)
    def request(method,path):
        calls.append(method)
        if len(calls)==1:raise Deferred('账号并发已满')
        if path=='busy':raise Deferred('播放优先')
        return len(calls)
    client=artwork_refresh.RefreshClient(SimpleNamespace(api=request))
    assert client.api('GET','x')==client.api('GET','x')==2
    client.api('POST','update')
    assert client.api('GET','x')==4
    with pytest.raises(Deferred):client.api('GET','busy')
    assert len(calls)==5


def test_managed_replacement_does_not_change_custom_poster(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    source=tmp_path/'metadata'/'poster.jpg'
    target=tmp_path/'library'/'poster.jpg'
    for path,content in ((source,b'new'),(target,b'old')):
        path.parent.mkdir()
        path.write_bytes(content)
    source.with_name('artwork.json').write_text(json.dumps({'poster':{'sha':fingerprint(source),'replaced_sha':fingerprint(target)}}))
    assert artwork.replaced_sidecar(source,target)
    target.write_bytes(b'custom')
    assert not artwork.replaced_sidecar(source,target)


def test_reject_uniform_black_or_white_video_opening():
    def raw(color,pattern=False):
        out=io.BytesIO()
        image=Image.new('RGB',(80,45),color)
        if pattern:image.paste('navy',(10,10,60,40))
        image.save(out,'JPEG')
        return out.getvalue()
    assert not artwork.usable_frame(raw('black'))
    assert not artwork.usable_frame(raw('white'))
    assert artwork.usable_frame(raw('orange',True))


def test_secondary_identity_and_unavailable_target_do_not_block_next(monkeypatch):
    src,primary,off,live=[uuid.uuid4() for _ in range(4)]
    attempts=[];events=[]
    def enqueue(source,target,days):
        attempts.append(target)
        if target==off:raise HTTPException(409,'目标账号已关闭播放或接收副本')
    monkeypatch.setattr(replicas,'enqueue',enqueue)
    monkeypatch.setattr(replicas.db,'audit',lambda *args:events.append(args))
    file={'id':src,'connector_id':primary,'path':'/known.mkv'}
    def plan():
        replicas.plan_job({'context':{'files':[file,file]},
            'policy':{'secondary_accounts':[{'account_id':str(k)} for k in (primary,off,live)]}})
    plan()
    assert attempts==[off,live] and len(events)==1
