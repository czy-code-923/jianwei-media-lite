from types import SimpleNamespace

import httpx
import pytest

from orchestrator import native_cdn, playback_ranges


def test_cdn_prefers_fast_recent_peer_and_explores_only_real_relay_request(monkeypatch):
    router = native_cdn.Router()
    monkeypatch.setattr(native_cdn.time, 'monotonic', lambda: 1000)
    host = 'file.115cdn.net'
    peers = ['1.1.1.1', '8.8.8.8']
    router.observe((host, peers[0]), 'relay', .3, 8_000_000, .8)
    assert router.rank(host, peers, 'range', 1000)[0] == peers[0]
    assert router.rank(host, peers, 'relay', 1000)[0] == peers[1]
    assert router.rank(host, peers, 'relay', 1000, explore=False)[0] == peers[0]
    router.observe((host, peers[1]), 'relay', .1, 40_000_000, 1)
    assert router.rank(host, peers, 'relay', 1000)[0] == peers[1]
    router.observe((host, peers[1]), 'relay', 0, failed=True)
    assert router.rank(host, peers, 'relay', 1000) == [peers[0]]
    assert router.rank(host, peers, 'relay', 1400) == peers


def test_cdn_transport_keeps_provider_host_tls_name_path_and_read_timeout(monkeypatch):
    router = native_cdn.Router()
    monkeypatch.setattr(native_cdn, 'addresses', lambda host: ['1.1.1.1', '8.8.8.8'])
    seen = []
    def handle(request):
        seen.append(request)
        if request.url.host == '1.1.1.1':
            raise httpx.ConnectError('fixture failure')
        return httpx.Response(206, headers={'Content-Range':'bytes 0-1/4'},
                              stream=httpx.ByteStream(b'ab'))
    monkeypatch.setattr(native_cdn.httpx, 'HTTPTransport', lambda **kw:httpx.MockTransport(handle))
    original = httpx.Request('GET', 'https://file.115cdn.net/x%2Fy?sign=a%2Bb',
                             headers={'Range':'bytes=0-1'}, extensions={'timeout':{'connect':4,'read':5}})
    fallback = httpx.MockTransport(lambda _:pytest.fail('unexpected fallback'))
    reply = router.handle(original, 'relay', fallback)
    assert reply.status_code == 206 and reply.extensions['jw_cdn_peer'] == '8.8.8.8'
    assert [request.url.host for request in seen] == ['1.1.1.1','8.8.8.8']
    assert all(request.headers['host']=='file.115cdn.net' and request.extensions['sni_hostname']=='file.115cdn.net'
               and request.url.raw_path==b'/x%2Fy?sign=a%2Bb' for request in seen)
    original.extensions['timeout']['read'] = 45
    assert seen[-1].extensions['timeout']['read'] == 45
    assert original.url.host == 'file.115cdn.net'
    assert reply.read() == b'ab'
    reply.close()
    assert all(entry.users == 0 for entry in router.pools.values())
    router.close()


def test_cdn_keeps_403_and_429_source_responses_and_never_retries_them(monkeypatch):
    router = native_cdn.Router()
    monkeypatch.setattr(native_cdn, 'addresses', lambda host:['1.1.1.1','8.8.8.8'])
    seen = []
    def handle(request):
        seen.append(request.url.host)
        return httpx.Response(403 if len(seen)==1 else 429)
    monkeypatch.setattr(native_cdn.httpx,'HTTPTransport',lambda **kw:httpx.MockTransport(handle))
    request=httpx.Request('GET','https://file.115cdn.net/asset')
    for status in (403,429):
        response=router.handle(request,'relay',None)
        assert response.status_code==status
        response.close()
    assert seen==['1.1.1.1','1.1.1.1']
    router.close()


def test_cdn_rejects_private_dns_and_leaves_other_hosts_untouched(monkeypatch):
    monkeypatch.setattr(native_cdn.socket,'getaddrinfo',lambda *a,**kw:[
        (2,1,6,'',('1.1.1.1',443)),(2,1,6,'',('127.0.0.1',443))])
    with pytest.raises(httpx.ConnectError):
        native_cdn.addresses('file.115cdn.net')
    router=native_cdn.Router()
    fallback=httpx.MockTransport(lambda request:httpx.Response(200,content=request.url.host.encode()))
    assert router.handle(httpx.Request('GET','https://115cdn.net.example.com/a'),'relay',fallback).read()==b'115cdn.net.example.com'


def test_cdn_pool_does_not_evict_inflight_connections(monkeypatch):
    monkeypatch.setattr(native_cdn, 'MAX_POOLS', 1)
    monkeypatch.setattr(native_cdn.httpx, 'HTTPTransport', lambda **kw:httpx.MockTransport(lambda r:httpx.Response(200)))
    router=native_cdn.Router()
    key=('file.115cdn.net','1.1.1.1')
    first=router.acquire(key)
    assert router.acquire(('other.115cdn.net','1.1.1.1')) is None
    router.release(key,first)
    assert router.acquire(('other.115cdn.net','1.1.1.1')) is not None
    assert key not in router.pools
    router.close()


def test_large_relay_prefix_is_cached_for_repeated_short_seek_and_capacity_is_bounded(monkeypatch):
    monkeypatch.setattr(playback_ranges, '_entries', playback_ranges.OrderedDict())
    monkeypatch.setattr(playback_ranges, '_used', 0)
    monkeypatch.setattr(playback_ranges, '_pending', 0)
    row={'verified_at':True,'provider_hash':'proof','size':50*2**30}
    ticket={'resource':'resource','mapping_version':1}
    start=4*2**30
    body=SimpleNamespace(if_range='',method='GET',range=f'bytes={start}-')
    heads={'content-range':f'bytes {start}-{row["size"]-1}/{row["size"]}',
           'content-length':str(row['size']-start),'content-type':'video/x-matroska'}
    key=playback_ranges.capture_scope(row,ticket,body,heads)
    assert key[-2:]==(start,start+playback_ranges.MAX_RANGE-1)
    capacity=playback_ranges.MAX_RANGE
    capture=playback_ranges.start_capture(key,heads,capacity,30)
    assert playback_ranges.start_capture(key,heads,capacity,30) is None
    capture.append(b'x'*capacity)
    assert capture.closed and playback_ranges._pending==0
    body.range=f'bytes={start+1}-{start+2}'
    small=playback_ranges.scope(row,ticket,body)
    payload,headers=playback_ranges.get(small,capacity)
    assert payload==b'xx' and headers['content-length']=='2'
    assert headers['content-range']==f'bytes {start+1}-{start+2}/{row["size"]}'
    assert playback_ranges.capture_scope(row,ticket,body,heads) is None
    assert playback_ranges.get(small,0) is None
    cancelled=playback_ranges.start_capture(key,heads,capacity,30)
    cancelled.append(b'y')
    cancelled.close()
    assert playback_ranges._pending==0 and playback_ranges.get(small,capacity) is None
