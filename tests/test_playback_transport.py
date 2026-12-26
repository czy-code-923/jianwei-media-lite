"""Bounded cold start and precise tail probes without live accounts."""
from collections import OrderedDict
from types import SimpleNamespace
import socket
import httpx
import pytest

from orchestrator import cloud_links, native_cdn, playback_ranges, security


def test_verified_dns_is_local_to_one_play_and_host(monkeypatch):
    calls=[]
    def resolve(host,port,**kwargs):
        calls.append(host)
        assert kwargs['type']==socket.SOCK_STREAM
        return [(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443)) for ip in ('1.1.1.1','8.8.8.8','1.1.1.1')]
    monkeypatch.setattr(socket,'getaddrinfo',resolve)
    url='https://stream.115cdn.net/file'
    with security.playback_dns():
        security.endpoint(url)
        security.endpoint(url,False,{'stream.115cdn.net'})
        assert native_cdn.addresses('stream.115cdn.net')==['1.1.1.1','8.8.8.8']
        assert security.checked_cdn_peers('other.115cdn.net') is None
        with pytest.raises(security.GuardError):security.endpoint(url,False,{'other.115cdn.net'})
        assert calls==['stream.115cdn.net']
    assert security.checked_cdn_peers('stream.115cdn.net') is None
    with security.playback_dns():security.endpoint(url)
    assert len(calls)==2


@pytest.mark.parametrize('extra',['127.0.0.1','ff02::1','192.168.2.2','169.254.169.254'])
def test_mixed_answers_cannot_be_reused(monkeypatch,extra):
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**kw:[(0,0,0,'',(ip,443)) for ip in ('1.1.1.1',extra)])
    with security.playback_dns():
        with pytest.raises(security.GuardError):security.endpoint('https://stream.115cdn.net/file')
        assert not security.checked_cdn_peers('stream.115cdn.net')


def test_slow_signer_does_not_consume_full_outer_timeout():
    original=httpx.Timeout(6,connect=4,write=4,pool=1)
    actual=cloud_links.signing_timeout(original)
    assert actual.connect<=1.5 and actual.read<=2.4 and original.read==6
    assert max(cloud_links.signing_timeout(httpx.Timeout(.2)).as_dict().values())<=.2


def test_tail_probe_hits_exact_equivalent_range_with_version_isolation(monkeypatch):
    store=playback_ranges
    monkeypatch.setattr(store,'_entries',OrderedDict())
    monkeypatch.setattr(store,'_used',0)
    monkeypatch.setattr(store,'_pending',0)
    ticket={'resource':'item','mapping_version':9}
    row={'verified_at':True,'provider_hash':'a'*40,'size':1000}
    body=SimpleNamespace(if_range='',method='GET',range='bytes=-16')
    headers={'content-range':'bytes 984-999/1000'}
    key=store.capture_scope(row,ticket,body,headers)
    assert key==store.scope(row,ticket,body)
    assert not store.capture_scope(row,ticket,body,{'content-range':'bytes 984-999/1001'})
    capture=store.start_capture(key,headers,1024,60)
    capture.append(b'abcdefghijklmnop')
    for value in ('bytes=-8','bytes=992-999','bytes=992-'):
        body.range=value
        got,meta=store.get(store.scope(row,ticket,body),1024)
        assert got==b'ijklmnop' and meta['content-range']=='bytes 992-999/1000'
        assert not store.get(store.scope(row,ticket|{'mapping_version':10},body),1024)
    body.if_range='"old"'
    assert not store.scope(row,ticket,body)
    assert store.byte_span('bytes=-1500',1000)==(0,999)
    for value in ('bytes=-','bytes=-0','bytes=-8,0-1','bytes=1000-','bytes=10-9'):
        assert not store.byte_span(value,1000)


def test_probe_cache_has_a_count_limit_for_tiny_reads(monkeypatch):
    monkeypatch.setattr(playback_ranges,'_entries',OrderedDict())
    monkeypatch.setattr(playback_ranges,'_used',0)
    for offset in range(300):
        playback_ranges.store(('item',9,'hash',1000,offset,offset),b'x',{},4096,60)
    assert len(playback_ranges._entries)==playback_ranges._used==256
