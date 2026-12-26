from types import SimpleNamespace
import pytest
from orchestrator import replicas, cloud_mirrors, adapters


@pytest.mark.parametrize('status,span,kind,data',[
    (200,'','text/html',[b'x']),
    (206,'bytes 1-1/123','video/mp4',[b'x']),
    (206,'bytes 0-0/123','application/json',[b'x']),
    (206,'bytes 0-0/123','video/mp4',[b'x',b'y']),
    (206,'bytes 0-0/123','video/mp4',[]),
])
def test_bad_copy_probe_never_reaches_cleanup(status,span,kind,data):
    response=SimpleNamespace(status_code=status,headers={'content-range':span,'content-type':kind},
                             iter_bytes=lambda **kw:iter(data))
    with pytest.raises(adapters.UpstreamError):replicas._verify_byte(response,123)


def test_no_extra_remote_lookup_when_current_target_is_proven(monkeypatch):
    monkeypatch.setattr(cloud_mirrors,'file_info',lambda *a,**k:pytest.fail('already proven'))
    replicas._cloud_identity({},dict(size=100,provider_hash='b'*40),'/dir/file','77','77','b'*40)


def test_size_alone_cannot_replace_a_stale_receipt(monkeypatch):
    def confirm(expected,account,**kw):
        assert expected==dict(path='/dir/file',size=100,provider_hash='b'*40,provider_file_id='77')
        assert kw==dict(persist_file_id=False,verify_root_path=True)
        return None,'78'
    monkeypatch.setattr(cloud_mirrors,'file_info',confirm)
    with pytest.raises(adapters.UpstreamError):
        replicas._cloud_identity({},dict(size=100,provider_hash='b'*40),'/dir/file','77','','')


def test_deletion_proof_cannot_lose_known_fingerprint():
    row={'size':100,'provider_file_id':'11','provider_hash':'b'*40}
    info={'size':100,'id':'11','sha1':'b'*40}
    first=replicas._expiry_identity(row,info)
    for changed in ({'id':'12'},{'sha1':'c'*40},{'id':''},{'is_dir':True}):
        with pytest.raises(adapters.UpstreamError):replicas._expiry_identity({'size':100},info|changed,first)
