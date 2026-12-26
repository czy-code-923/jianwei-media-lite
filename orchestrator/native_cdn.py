"""Passive, server-local selection among currently advertised 115 HTTPS peers.

The signed URL, HTTP Host and TLS server name remain the provider's original
values. No probes are sent to files in the background.
"""
from collections import OrderedDict
from dataclasses import dataclass
import ipaddress
import socket
import threading
import time

import httpx


MAX_NODES = 64
MAX_POOLS = 12
FRESH_SECONDS = 300
TARGET_BPS = 32_000_000
MIN_RETRY_SECONDS = .3


def _can_retry(request):
    if any(key in request.headers for key in ('Authorization', 'Proxy-Authorization', 'Cookie', 'Transfer-Encoding')):
        return False
    try:
        return not request.content and request.headers.get('Content-Length', '0') == '0'
    except httpx.RequestNotRead:
        # Never read or rewind a caller's stream to decide if it can be replayed.
        return False


def _limit_retry(timeouts, remaining):
    # httpcore uses the connect allowance twice (TCP and TLS). Share the
    # original window with the pool, request write and response headers.
    for phase, share in (('connect', .25), ('pool', .05), ('write', .05), ('read', .4)):
        limit = remaining * share
        current = timeouts.get(phase)
        timeouts[phase] = limit if current is None else min(current, limit)


def supported(url):
    return (url.scheme == 'https' and url.port in (None, 443)
            and url.host.endswith('.115cdn.net'))


def addresses(host):
    from .security import checked_cdn_peers
    if checked:=checked_cdn_peers(host):
        return list(checked)
    try:
        values = list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(
            host, 443, type=socket.SOCK_STREAM)))
    except OSError:
        raise httpx.ConnectError('115 CDN DNS resolution failed') from None
    if not values or any(not (ip:=ipaddress.ip_address(value)).is_global or ip.is_multicast for value in values):
        raise httpx.ConnectError('115 CDN DNS did not return public addresses')
    return values[:8]


@dataclass
class Peer:
    latency: float = 0
    rate: float = 0
    seen: float = 0
    rate_at: float = 0
    tried: float = 0
    failed_until: float = 0


@dataclass
class Pool:
    transport: httpx.BaseTransport
    users: int = 0


class MeasuredStream(httpx.SyncByteStream):
    def __init__(self, stream, finish):
        self.stream = stream
        self.finish = finish
        self.closed = False
        self.bytes = 0
        self.read_time = 0.0
        self.failed = False

    def __iter__(self):
        iterator = iter(self.stream)
        while True:
            begun = time.monotonic()
            try:
                data = next(iterator)
            except StopIteration:
                return
            except httpx.TransportError:
                self.failed = True
                raise
            self.read_time += time.monotonic() - begun
            self.bytes += len(data)
            yield data

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.stream.close()
        finally:
            self.finish(self.bytes, self.read_time, self.failed)


class Router:
    def __init__(self):
        self.lock = threading.Lock()
        self.peers = OrderedDict()
        self.pools = OrderedDict()

    def peer(self, key):
        value = self.peers.setdefault(key, Peer())
        self.peers.move_to_end(key)
        while len(self.peers) > MAX_NODES:
            self.peers.popitem(last=False)
        return value

    def rank(self, host, candidates, kind, now, explore=True):
        with self.lock:
            rows = [(address, self.peer((host, address))) for address in candidates]
            healthy = [(address, peer) for address, peer in rows if peer.failed_until <= now]
            if healthy:
                rows = healthy
            def rate(peer):
                return peer.rate if now - peer.rate_at < FRESH_SECONDS else 0
            def latency(peer):
                return peer.latency if peer.seen and now - peer.seen < FRESH_SECONDS else float('inf')
            if kind == 'relay':
                ranked = sorted(rows, key=lambda item: (-rate(item[1]), latency(item[1])))
                # Use the next real relay request for occasional exploration if
                # the best recent peer is slow. Never launch extra media reads.
                known_rate = rate(ranked[0][1])
                if explore and known_rate < TARGET_BPS and known_rate > 0:
                    untried = [item for item in ranked if not rate(item[1])
                               and (not item[1].tried or now - item[1].tried >= 45)]
                    if untried:
                        chosen = untried[0]
                        ranked = [chosen] + [item for item in ranked if item != chosen]
            else:
                ranked = sorted(rows, key=lambda item: (latency(item[1]), -rate(item[1])))
            return [address for address, _ in ranked]

    def acquire(self, key):
        with self.lock:
            entry = self.pools.get(key)
            if entry is None:
                if len(self.pools) >= MAX_POOLS:
                    idle = next((name for name, pool in self.pools.items() if not pool.users), None)
                    if idle is None:
                        return None
                    self.pools.pop(idle).transport.close()
                entry = Pool(httpx.HTTPTransport(trust_env=False, limits=httpx.Limits(
                    max_connections=8, max_keepalive_connections=2, keepalive_expiry=45)))
                self.pools[key] = entry
            self.pools.move_to_end(key)
            entry.users += 1
            return entry

    def release(self, key, entry):
        with self.lock:
            if self.pools.get(key) is entry:
                entry.users -= 1

    def observe(self, key, kind, latency, received=0, elapsed=0, failed=False):
        now = time.monotonic()
        with self.lock:
            peer = self.peer(key)
            if failed:
                peer.failed_until = now + 25
                return
            if latency:
                # Finishing an older stream cannot clear a newer failure.
                peer.failed_until = 0
                peer.latency = (peer.latency * .65 + latency * .35
                                if peer.seen and now - peer.seen < FRESH_SECONDS else latency)
                peer.seen = now
            # Count only time actively reading upstream, excluding time spent
            # waiting for a slow downstream client or enforcing its rate limit.
            if kind == 'relay' and received >= 2 * 1024**2 and elapsed >= .1:
                rate = min(200_000_000, received / elapsed)
                peer.rate = (peer.rate * .65 + rate * .35
                             if peer.rate_at and now - peer.rate_at < FRESH_SECONDS else rate)
                peer.rate_at = now

    def handle(self, request, kind, fallback, explore=True):
        if not supported(request.url) or request.method not in ('GET', 'HEAD'):
            return fallback.handle_request(request)
        host = request.url.host
        ranked = self.rank(host, addresses(host), kind, time.monotonic(), explore)
        timeouts = request.extensions.get('timeout', {})
        original_timeout = timeouts.copy()
        total = timeouts.get('connect')
        if total is None:
            total = 4
        deadline = time.monotonic() + total
        retryable = len(ranked) > 1 and _can_retry(request)
        previous = None
        for index, address in enumerate(ranked[:2]):
            key = (host, address)
            pool = self.acquire(key)
            if pool is None:
                if previous is not None:
                    raise previous
                return fallback.handle_request(request)
            remaining = max(0, deadline - time.monotonic())
            if previous is not None and remaining < MIN_RETRY_SECONDS:
                self.release(key, pool)
                raise previous
            with self.lock:
                if kind == 'relay':
                    self.peer(key).tried = time.monotonic()
            # Separate connection pools for each (host, IP) ensure a TLS
            # session cannot be accidentally reused for a different hostname.
            extensions = request.extensions | {'sni_hostname': host, 'timeout': timeouts}
            headers = request.headers.copy()
            headers['Host'] = host
            pinned = httpx.Request(request.method, request.url.copy_with(host=address),
                                   headers=headers, stream=request.stream, extensions=extensions)
            begun = time.monotonic()
            try:
                if index:
                    _limit_retry(timeouts, remaining)
                else:
                    timeouts['connect'] = min(remaining, total / 2) if retryable else remaining
                response = pool.transport.handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError,
                    httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                # No HTTP response has arrived. Never replay an HTTP status or
                # reopen a response once its body has been handed to the relay.
                self.release(key, pool)
                self.observe(key, kind, 0, failed=True)
                if index or not retryable or deadline - time.monotonic() < MIN_RETRY_SECONDS:
                    raise
                previous = exc
                continue
            except BaseException:
                self.release(key, pool)
                raise
            finally:
                # The relay extends its read timeout after successful headers.
                # Keep the original mutable timeout dict attached to the stream.
                timeouts.clear()
                timeouts.update(original_timeout)
            if response.status_code in (200, 206):
                self.observe(key, kind, time.monotonic() - begun)
            def finish(received, elapsed, failed, key=key, pool=pool, response=response):
                try:
                    if response.status_code in (200, 206):
                        self.observe(key, kind, 0, received, elapsed, failed)
                finally:
                    self.release(key, pool)
            response.stream = MeasuredStream(response.stream, finish)
            response.extensions['jw_cdn_peer'] = address
            return response
        raise httpx.ConnectError('115 CDN connection attempt exhausted')

    def snapshot(self):
        now = time.monotonic()
        with self.lock:
            return [{'host': host, 'address': address,
                     'header_ms': round(peer.latency * 1000) if peer.seen and now-peer.seen<FRESH_SECONDS else None,
                     'upstream_MB_s': round(peer.rate/1e6, 2) if peer.rate_at and now-peer.rate_at<FRESH_SECONDS else None,
                     'retry_in': max(0, round(peer.failed_until-now))}
                    for (host, address), peer in reversed(self.peers.items())
                    if (peer.seen and now-peer.seen<FRESH_SECONDS) or peer.failed_until>now]

    def close(self):
        with self.lock:
            for entry in self.pools.values():
                entry.transport.close()
            self.pools.clear()


router = Router()
