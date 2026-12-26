"""No provider, network or live database is needed for filesystem accounting."""
from contextlib import closing
import shutil
import threading

import pytest

from orchestrator import config, media, artwork, lite_storage, storage_meter as sm


@pytest.fixture
def meter(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(lite_storage,'admit',lambda amount:True)
    monkeypatch.setattr(lite_storage,'_usage',dict(at=0,size=0,report={},root=''))
    worker=sm.Meter(tmp_path)
    monkeypatch.setattr(sm,'_current',worker)
    return worker


def compare(meter):
    lite_storage._usage['at']=0
    expected=lite_storage.inventory()
    for k,v in expected.items():
        if k!='measured_at':assert meter.snapshot()[k]==v,k
    assert meter.snapshot()['size']==lite_storage.sizes()


def flush(worker):
    with closing(sm._open(worker.file)) as c:
        for _ in range(20):
            if not worker.dirty:break
            worker.apply(c)
        assert not worker.dirty
        assert sm._read(c)==worker.report
    compare(worker)


def test_add_replace_hardlink_retire_and_tree_delete(meter):
    root=meter.root
    folder=root/'metadata'/'work'
    poster=folder/'poster.jpg'
    alias=root/'library'/'剧'/'show-poster.jpg'
    spare=root/'metadata'/'_images'/'copy.jpg'
    media.atomic_write(poster,b'a'*100)
    artwork.link_image(poster,alias)
    artwork.link_image(poster,spare)
    assert lite_storage.inventory(display=True)['pending_initial']
    meter.build(lambda:None)
    compare(meter)
    assert meter.report['unique_files']==1 and meter.report['files']==3
    assert not meter.report['reclaimable_cache_bytes']
    media.atomic_write(poster,b'new'*9000)
    media.atomic_write(folder/'metadata.json',b'{}')
    media.atomic_write(alias.with_suffix('.strm'),b'address')
    media.atomic_write(alias.with_suffix('.nfo'),b'text')
    media.atomic_write(alias.with_suffix('.mkv'),b'video')
    flush(meter)
    artwork.link_image(poster,alias)
    flush(meter)
    assert meter.report['reclaimable_cache_bytes']==getattr(spare.stat(),'st_blocks',1)*512
    sm.unlink(spare)
    sm.unlink(alias.with_suffix('.nfo'))
    shutil.rmtree(folder)
    sm.removed_tree(folder)
    flush(meter)
    assert meter.report['unique_files']==2
    sm.unlink(alias)
    sm.unlink(alias.with_suffix('.strm'))
    flush(meter)
    assert meter.report['files']==0


def test_no_scan_on_ui_read_and_recover_interrupted_check(meter,monkeypatch):
    path=meter.root/'library'/'abc.nfo'
    media.atomic_write(path,b'first')
    meter.build(lambda:None)
    saved=dict(meter.report)
    media.atomic_write(path,b'changed')
    with pytest.raises(InterruptedError):
        meter.build(lambda: (_ for _ in ()).throw(InterruptedError()))
    assert lite_storage.inventory(display=True)['size']==saved['size']
    with closing(sm._open(meter.file)) as c:assert sm._read(c)==saved
    meter.build(lambda:None)
    def forbidden(*a,**k):raise AssertionError('dashboard walked the library')
    monkeypatch.setattr(lite_storage,'measured_files',forbidden)
    for _ in range(20):assert lite_storage.inventory(display=True)['size']==7


def test_change_during_seed_overflow_and_rename(meter,monkeypatch):
    file=meter.root/'library'/'x.strm'
    media.atomic_write(file,b'old')
    def after_batch():
        if not meter.dirty:media.atomic_write(file,b'newer')
    meter.build(after_batch)
    flush(meter)
    target=file.with_name('moved.strm')
    file.replace(target)
    sm.changed(file)
    sm.changed(target)
    flush(meter)
    monkeypatch.setattr(sm,'MAX_DIRTY',2)
    for i in range(3):media.atomic_write(file.with_suffix('.nfo'+str(i)),b'loop')
    assert meter.overflow and len(meter.dirty)==2
    meter.build(lambda:None)
    compare(meter)
    assert not meter.overflow


def test_meter_ignores_outside_paths_and_pauses_for_playback(meter,monkeypatch):
    from orchestrator import background_budget
    monkeypatch.setattr(sm.os,'nice',lambda n:0,raising=False)
    sm.changed(meter.root/'downloads'/'outside.jpg')
    sm.changed(meter.root/'metadata'/'..'/'unexpected')
    assert not meter.dirty
    stop=threading.Event()
    class Stop:
        def wait(self,t):
            if t==5 and stop.is_set():return True
            return False
        def is_set(self):return stop.is_set()
    def active():
        stop.set()
        return True
    monkeypatch.setattr(background_budget,'playback_active',active)
    monkeypatch.setattr(meter,'build',lambda pause:pytest.fail('background scan during playback'))
    meter.run(Stop())
    assert stop.is_set()
