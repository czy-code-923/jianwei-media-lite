from types import SimpleNamespace

import httpx

from orchestrator import lite_storage,media_file_check


def test_auto_metadata_budget_can_admit_30k_projection_then_preserves_floor(monkeypatch):
    gib=1024**3
    settings={'lite_storage':{'metadata_budget_mib':8192},'policy':{'min_free_gb':5}}
    monkeypatch.setattr(lite_storage.db,'setting',lambda key,default=None:settings.get(key,default))
    monkeypatch.setattr(lite_storage,'sizes',lambda:8*gib)
    # 30 GiB total, 11 GiB base use, 8 GiB of existing metadata.
    monkeypatch.setattr(lite_storage.shutil,'disk_usage',lambda _:SimpleNamespace(free=11*gib))
    assert not lite_storage.admit(gib)
    settings['lite_storage']['metadata_budget_mib']=0
    assert lite_storage.admit(2*gib)
    assert not lite_storage.admit(7*gib)


def test_bad_media_range_requires_exact_total_and_body(monkeypatch):
    size=12345
    reference={'url':'https://openlist.invalid/file','headers':{'Authorization':'local-only'}}
    monkeypatch.setattr(media_file_check,'endpoint',lambda *_:None)

    def send(request):
        if request.url.host=='openlist.invalid':
            assert 'authorization' in request.headers
            return httpx.Response(302,headers={'Location':'https://file.invalid/stream'})
        assert 'authorization' not in request.headers and request.headers['Range']=='bytes=0-4095'
        return httpx.Response(206,headers={'Content-Range':f'bytes 0-4095/{size}'},stream=httpx.ByteStream(bytes(4096)))

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        assert media_file_check.range_bytes(client,reference,0,size)==bytes(4096)
        assert media_file_check.range_bytes(client,reference,0,size+1) is None
