import io
import os

from PIL import Image

from orchestrator import artwork,artwork_space,config,lite_storage


def test_large_shared_image_remains_readable_and_counted_once(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    canonical=tmp_path/'metadata'/'work'/'poster.jpg'
    canonical.parent.mkdir(parents=True)
    photo=Image.effect_noise((900,1350),90).convert('RGB')
    photo.save(canonical,'JPEG',quality=97)
    alias=tmp_path/'library'/'film'/'poster.jpg'
    alias.parent.mkdir(parents=True)
    os.link(canonical,alias)
    before=canonical.stat()
    assert before.st_size>112*1024
    original=lite_storage.inventory()
    assert original['logical']==before.st_size*2 and original['unique_files']==1
    artwork_space.replace(before,[canonical,alias])
    assert canonical.samefile(alias)
    assert canonical.stat().st_size<before.st_size*0.85
    with Image.open(canonical) as current:
        assert current.width<=720 and current.height<=1080 and current.height>current.width
        current.verify()
    lite_storage._usage['at']=0
    assert lite_storage.inventory()['allocated']<original['allocated']


def test_new_landscape_has_full_aspect_and_reduced_transfer_size():
    photo=Image.effect_noise((1920,1080),60).convert('RGB')
    stream=io.BytesIO();photo.save(stream,'JPEG',quality=95)
    result=artwork.jpeg(stream.getvalue())
    assert len(result)<len(stream.getvalue())/3
    with Image.open(io.BytesIO(result)) as image:
        assert image.size==(960,540)
        image.verify()


def test_display_measurement_does_not_extend_budget_cache(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(lite_storage,'_usage',dict(at=0,size=0,root='',report={}))
    files=tmp_path/'metadata'
    files.mkdir()
    assert lite_storage.inventory(display=True)['files']==0
    (files/'a.nfo').write_text('data')
    lite_storage._usage['at']-=80
    assert lite_storage.inventory(display=True)['files']==0
    assert lite_storage.sizes()==4
    assert lite_storage.inventory(display=True)['files']==1
    (files/'b.nfo').write_text('more')
    lite_storage._usage['at']-=301
    assert lite_storage.inventory(display=True)['files']==2
