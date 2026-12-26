"""Reuse CDN TCP/TLS connections without carrying cookies between viewers."""
import atexit,threading
from contextlib import contextmanager
import httpx

_factory=httpx.Client
_local=threading.local()
_clients=[]
_lock=threading.Lock()
_transports={}

def transport(kind):
    # The transport is thread-safe; cookie jars and headers stay on each
    # thread's separate Client. Reuse TCP/TLS across changing request workers
    # without sharing any account or viewer session state.
    with _lock:
        if kind not in _transports:
            # Reuse active TLS sessions without leaving a long-idle socket
            # on the critical path for the next viewer's signing request.
            idle_seconds={'provider':45,'range':75,'relay':30}[kind]
            _transports[kind]=httpx.HTTPTransport(trust_env=False,limits=httpx.Limits(
                max_connections=64 if kind=='relay' else 16,max_keepalive_connections=8,
                keepalive_expiry=idle_seconds))
        return _transports[kind]

@contextmanager
def range_client():
    if httpx.Client is not _factory:
        with httpx.Client(timeout=12,follow_redirects=False,trust_env=False) as client:yield client
        return
    client=getattr(_local,'client',None)
    if client is None:
        client=_factory(timeout=12,follow_redirects=False,trust_env=False,transport=RangeTransport())
        _local.client=client
        with _lock:_clients.append(client)
    client.cookies.clear()
    try:yield client
    finally:client.cookies.clear()

@contextmanager
def provider_client():
    """Thread-local control-plane keepalive, with no retained cookie jar."""
    if httpx.Client is not _factory:
        with httpx.Client(timeout=40,follow_redirects=False,trust_env=False) as client:yield client
        return
    client=getattr(_local,'provider_client',None)
    if client is None:
        client=_factory(timeout=40,follow_redirects=False,trust_env=False,transport=transport('provider'))
        _local.provider_client=client
        with _lock:_clients.append(client)
    client.cookies.clear()
    try:yield client
    finally:client.cookies.clear()

@atexit.register
def close():
    for client in _clients:client.close()
    for value in _transports.values():value.close()
    from .native_cdn import router
    router.close()


class RangeTransport(httpx.BaseTransport):
    def handle_request(self,request):
        from . import db, native_cdn
        fallback=transport('range')
        if native_cdn.supported(request.url) and db.setting('stream_proxy',{}).get('native_cdn_auto',True):
            return native_cdn.router.handle(request,'range',fallback)
        return fallback.handle_request(request)


class RelayTransport(httpx.BaseTransport):
    def __init__(self, native=False, explore=False):
        self.native=native
        self.explore=explore

    def handle_request(self,request):
        fallback=transport('relay')
        if self.native:
            from .native_cdn import router
            return router.handle(request,'relay',fallback,self.explore)
        return fallback.handle_request(request)
