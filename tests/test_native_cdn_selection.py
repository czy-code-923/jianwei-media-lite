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


@pytest.mark.parametrize('method,kind,failure', [
    ('GET', 'relay', httpx.ReadError),
    ('GET', 'range', httpx.ReadTimeout),
    ('HEAD', 'relay', httpx.RemoteProtocolError),
])
def test_cdn_pre_header_failure_switches_once_with_remaining_budget(monkeypatch, method, kind, failure):
    router = native_cdn.Router()
    clock = [1000.]
    peers = ['1.1.1.1', '8.8.8.8', '9.9.9.9']
    monkeypatch.setattr(native_cdn.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(native_cdn, 'addresses', lambda host: peers)
    seen = []

    def handle(request):
        seen.append((request, dict(request.extensions['timeout'])))
        if len(seen) == 1:
            clock[0] += 1
            raise failure('before headers')
        return httpx.Response(206, stream=httpx.ByteStream(b''))

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(handle))
    timeout = {'connect': 3, 'read': 5, 'pool': .05, 'write': 20}
    original = httpx.Request(method, 'https://file.115cdn.net/x%2Fy?sign=x%2By',
                             headers={'Range':'bytes=24-27'}, extensions={'timeout':timeout.copy()})
    response = router.handle(original, kind, None)
    assert [req.url.host for req, _ in seen] == peers[:2]
    assert all(req.url.raw_path == original.url.raw_path and req.headers['range'] == 'bytes=24-27'
               and req.headers['host'] == req.extensions['sni_hostname'] == original.url.host
               for req, _ in seen)
    second, limits = seen[1]
    assert seen[0][1]['read'] == timeout['read']
    assert all(0 < value <= timeout[key] for key, value in limits.items())
    # httpcore applies connect independently to TCP and TLS.
    assert sum(limits.values()) + limits['connect'] <= 2.00001
    assert original.extensions['timeout'] == timeout
    original.extensions['timeout']['read'] = 45
    assert second.extensions['timeout']['read'] == 45
    assert peers[0] not in router.rank(original.url.host, peers, kind, clock[0])
    assert peers[0] in router.rank(original.url.host, peers, kind, clock[0]+26)
    response.close()
    assert all(pool.users == 0 for pool in router.pools.values())
    router.close()


@pytest.mark.parametrize('elapsed,attempts', [(0, 2), (2.95, 1), (3.5, 1)])
def test_cdn_pre_header_failure_stops_after_two_ips_or_budget_exhaustion(monkeypatch, elapsed, attempts):
    router = native_cdn.Router()
    clock = [1000.]
    peers = ['1.1.1.1', '8.8.8.8', '9.9.9.9']
    monkeypatch.setattr(native_cdn.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(native_cdn, 'addresses', lambda host: peers)
    seen = []

    def handle(request):
        seen.append(request.url.host)
        clock[0] += elapsed
        raise httpx.ReadTimeout('before headers')

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(handle))
    request = httpx.Request('GET', 'https://file.115cdn.net/a', extensions={'timeout':{'connect':3}})
    with pytest.raises(httpx.ReadTimeout):
        router.handle(request, 'relay', None)
    assert seen == peers[:attempts]
    assert request.extensions['timeout'] == {'connect':3}
    assert router.rank(request.url.host, peers, 'relay', clock[0]) == peers[attempts:]
    assert all(pool.users == 0 for pool in router.pools.values())
    router.close()


@pytest.mark.parametrize('blocked', ['busy', 'slow'])
def test_cdn_retry_does_not_escape_budget_via_pool_or_fallback(monkeypatch, blocked):
    router = native_cdn.Router()
    clock = [1000.]
    monkeypatch.setattr(native_cdn.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(native_cdn, 'addresses', lambda host: ['1.1.1.1', '8.8.8.8'])
    acquire = router.acquire

    def acquire_pool(key):
        if key[1] == '8.8.8.8':
            if blocked == 'busy':
                return None
            clock[0] += 4
        return acquire(key)

    def handle(request):
        assert request.url.host == '1.1.1.1'
        raise httpx.ReadError('first attempt')

    monkeypatch.setattr(router, 'acquire', acquire_pool)
    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(handle))
    fallback = httpx.MockTransport(lambda _: pytest.fail('unbounded fallback'))
    with pytest.raises(httpx.ReadError, match='first attempt'):
        router.handle(httpx.Request('GET', 'https://file.115cdn.net/a'), 'relay', fallback)
    assert all(pool.users == 0 for pool in router.pools.values())
    router.close()


def test_cdn_older_transfer_finishing_does_not_erase_new_peer_failure(monkeypatch):
    router = native_cdn.Router()
    host = 'file.115cdn.net'
    peers = ['1.1.1.1', '8.8.8.8']
    monkeypatch.setattr(native_cdn.time, 'monotonic', lambda: 1000.)
    router.observe((host, peers[0]), 'relay', .1)
    router.observe((host, peers[0]), 'relay', 0, failed=True)
    router.observe((host, peers[0]), 'relay', 0, 40_000_000, 1)
    assert router.rank(host, peers, 'relay', 1001) == peers[1:]
    assert router.rank(host, peers, 'relay', 1026) == peers


@pytest.mark.parametrize('options', [
    {'headers':{'Authorization':'fixture'}},
    {'headers':{'Cookie':'fixture'}},
    {'content':b'body'},
    {'stream':httpx.ByteStream(b'body')},
])
def test_cdn_does_not_replay_authenticated_or_body_requests(monkeypatch, options):
    router = native_cdn.Router()
    monkeypatch.setattr(native_cdn, 'addresses', lambda host: ['1.1.1.1', '8.8.8.8'])
    seen = []

    def handle(request):
        seen.append(request.url.host)
        raise httpx.ConnectError('unreachable')

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(handle))
    with pytest.raises(httpx.ConnectError):
        router.handle(httpx.Request('GET', 'https://file.115cdn.net/a', **options), 'relay', None)
    assert seen == ['1.1.1.1']
    assert all(pool.users == 0 for pool in router.pools.values())
    router.close()


def test_cdn_does_not_replay_failure_after_headers(monkeypatch):
    router = native_cdn.Router()
    peers = ['1.1.1.1', '8.8.8.8']
    monkeypatch.setattr(native_cdn, 'addresses', lambda host: peers)
    seen = []

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield b'a'
            raise httpx.ReadError('interrupted body')

    def handle(request):
        seen.append(request.url.host)
        return httpx.Response(206, stream=Interrupted())

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(handle))
    request = httpx.Request('GET', 'https://file.115cdn.net/a')
    response = router.handle(request, 'relay', None)
    blocks = response.iter_raw()
    assert next(blocks) == b'a'
    with pytest.raises(httpx.ReadError):
        next(blocks)
    response.close()
    assert seen == peers[:1]
    assert router.rank(request.url.host, peers, 'relay', native_cdn.time.monotonic()) == peers[1:]
    assert all(pool.users == 0 for pool in router.pools.values())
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
