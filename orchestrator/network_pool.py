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
            # 115's signing endpoint can keep its TLS socket alive longer
            # than a viewer's verified URL. The CDN uses a separate pool.
            idle_seconds={'provider':300,'range':75,'relay':30}[kind]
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
        client=_factory(timeout=12,follow_redirects=False,trust_env=False,transport=transport('range'))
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


class RelayTransport(httpx.BaseTransport):
    def handle_request(self,request):
        return transport('relay').handle_request(request)
