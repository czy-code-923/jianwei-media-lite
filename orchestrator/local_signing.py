"""Opt-in 115 control traffic through a private Sichuan HTTPS tunnel."""
import ipaddress
import socket
import threading
import time
from urllib.parse import urlsplit

import httpx

from . import db, playback_regions
from .adapters import Deferred, UpstreamError
from .play_deadline import budget, record, remaining
from .security import GuardError


_private = tuple(ipaddress.ip_network(value) for value in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8', 'fd00::/8', '::1/128',
))
_lock = threading.Lock()
_probe = threading.Lock()
_status = ('', '', 0)
LAN_BUDGET = 4.2
RN_BUDGET = 6


def private_proxy(value):
    try:
        target = urlsplit(value)
        address = ipaddress.ip_address(target.hostname)
        if (target.scheme != 'http' or not target.port or target.username is not None
                or target.password is not None or target.path not in ('', '/')
                or target.query or target.fragment or any(c.isspace() for c in value)
                or not any(address in network for network in _private)):
            return ''
        return f'http://{target.netloc}'
    except ValueError:
        return ''


def route_for(line, mode, ip):
    if mode != 'direct' or not line or not line.get('regional') or line.get('mode') != 'auto':
        return ''
    settings = db.setting('playback_startup', {})
    if not settings.get('sichuan_signing'):
        return ''
    url = private_proxy(settings.get('sichuan_signing_proxy', ''))
    address = playback_regions.public_address(ip)
    # The administrator pins the real shared IPv4 egress. A handset using a
    # different carrier or address family keeps the established RN signer.
    if not url or not address or address.version != 4 or str(address) != settings.get('sichuan_signing_ip'):
        return ''
    return url if playback_regions.identify(str(address)) == '四川' else ''


def snapshot(proxy):
    with _lock:
        previous, outcome, until = _status
    if not proxy or proxy != previous:
        return {'outcome': '', 'backoff_seconds': 0}
    return {'outcome': outcome, 'backoff_seconds': max(0, round(until-time.monotonic()))}


def attempt(proxy, fetch):
    """At most one in-flight local attempt. Leave the RN signer a full budget."""
    global _status
    if not proxy:
        return None
    left = remaining()
    seconds = min(LAN_BUDGET, left-RN_BUDGET) if left is not None else LAN_BUDGET
    if seconds < .6 or not _probe.acquire(blocking=False):
        return None
    try:
        with _lock:
            previous, _, until = _status
        if previous == proxy and until > time.monotonic():
            return None
        started = time.monotonic()
        try:
            with budget(seconds):
                # An offline node should not consume the account's one API
                # slot or force the RN fallback to wait for another slot.
                target=urlsplit(proxy)
                with socket.create_connection((target.hostname,target.port),timeout=.35):
                    pass
                with httpx.Client(proxy=proxy,trust_env=False,
                        follow_redirects=False,timeout=httpx.Timeout(3,connect=.6)) as client:
                    result=fetch(client)
            if time.monotonic()-started > seconds:
                raise TimeoutError()
        except (httpx.TransportError, httpx.InvalidURL, Deferred, UpstreamError, GuardError, OSError) as error:
            with _lock:
                _status = (proxy, 'fallback', time.monotonic()+60)
            if isinstance(error, UpstreamError) and error.status in (401, 429):
                raise
            return None
        finally:
            record('115-sichuan', started)
        with _lock:
            _status = (proxy, 'ready', 0)
        result.source = '115-sichuan'
        return result
    finally:
        _probe.release()
