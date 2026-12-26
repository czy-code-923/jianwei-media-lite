"""Per-host IP family admission, based solely on the trusted ASGI peer."""
import asyncio
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders

from . import config, db

KEY = 'playback_address_policies'
LABELS = {'dual': '双栈自动', 'ipv4_only': '仅 IPv4', 'ipv6_only': '仅 IPv6',
          'prefer_ipv4': '双栈优先 IPv4', 'prefer_ipv6': '双栈优先 IPv6'}
STRICT = {'ipv4_only': 'IPv4', 'ipv6_only': 'IPv6'}
PREFERRED = {'prefer_ipv4': 'IPv4', 'prefer_ipv6': 'IPv6'}


class AddressPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['dual', 'ipv4_only', 'ipv6_only', 'prefer_ipv4', 'prefer_ipv6']


def policies(settings):
    domain = settings.get('domain', {})
    if not domain.get('enabled'):
        return {}
    hosts = [domain.get('playback'), *(row['host'] for row in domain.get('playback_aliases', []))]
    rules = settings.get(KEY, {})
    return {host: rules.get(host, 'dual') for host in hosts if host}


def read_policies(conn):
    rows = conn.execute('SELECT key,value FROM settings WHERE key=ANY(%s)', (['domain', KEY],))
    return policies({row['key']: row['value'] for row in rows})


def load():
    with db.tx() as conn:
        return read_policies(conn)


def family(peer):
    # Uvicorn accepts X-Forwarded-For only from the configured proxy. Do not
    # interpret any raw forwarding or Cloudflare header a second time here.
    if not peer or not peer[0] or '%' in peer[0]:
        return ''
    try:
        ip = ipaddress.ip_address(peer[0])
    except ValueError:
        return ''
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    if ip.is_unspecified or ip.is_multicast:
        return ''
    # A connection from the proxy itself with no usable forwarded address
    # cannot establish which address family the viewer used.
    trusted = os.environ.get('FORWARDED_ALLOW_IPS', '').split(',')
    if '*' in trusted or str(ip) in trusted:
        return ''
    return f'IPv{ip.version}'


def diagnostic(mode, peer):
    actual = family(peer)
    return {'address_family': actual, 'address_policy': mode,
            'preferred_family': PREFERRED.get(mode, ''),
            'address_allowed': mode in LABELS and (mode not in STRICT or actual == STRICT[mode])}


def probe_headers(origin):
    headers = {'Cache-Control': 'private, no-store', 'Vary': 'Origin'}
    if origin and origin in os.getenv('JW_ORIGINS', '').split(','):
        headers['Access-Control-Allow-Origin'] = origin
    return headers


class AddressCache:
    """One bounded snapshot shared by all playback requests in this worker."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.expires = 0.
        self.generation = 0
        self.values = {}

    def invalidate(self):
        self.generation += 1
        self.expires = 0.

    async def get(self):
        if time.monotonic() >= self.expires:
            async with self.lock:
                while time.monotonic() >= self.expires:
                    generation = self.generation
                    data = await run_in_threadpool(load)
                    if generation == self.generation:
                        self.values = data
                        self.expires = time.monotonic() + 5
        return self.values


class AddressAdmission:
    def __init__(self, app, cache):
        self.app = app
        self.cache = cache

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        hosts = headers.getlist('host')
        path = scope['path'].lower()

        async def refuse(status, body):
            if scope['type'] == 'websocket':
                return await send({'type': 'websocket.close', 'code': 1008})
            extra = probe_headers(headers.get('origin', '')) if path.endswith('/route-status') else {}
            extra.update({'Cache-Control': 'private, no-store', 'Cloudflare-CDN-Cache-Control': 'no-store',
                          'CDN-Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
            await JSONResponse(body, status, headers=extra)(scope, receive, send)

        if len(hosts) != 1 or not re.fullmatch(r'(?:[a-zA-Z0-9_.-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?', hosts[0]):
            return await refuse(400, {'detail': '请求域名不正确'})
        host = hosts[0].partition(':')[0].lower().rstrip('.')
        if ('.' not in host or host[-1:].isdigit() or path.startswith(('/api/', '/static/'))
                or path == '/health'):
            return await self.app(scope, receive, send)
        try:
            mode = (await self.cache.get()).get(host)
        except Exception:
            # A DB failure cannot silently open a restricted playback host.
            return await refuse(503, {'detail': '播放域名设置暂不可用，请稍后重试'})
        if mode is None:
            return await self.app(scope, receive, send)
        if hosts[0].partition(':')[0].endswith('.'):
            # Keep pinned line matching consistent with family admission.
            _, sep, port = hosts[0].partition(':')
            MutableHeaders(scope=scope)['host'] = host + sep + port
        decision = diagnostic(mode, scope.get('client'))
        scope.setdefault('state', {})['playback_address'] = decision
        if not decision['address_allowed']:
            detail = '此播放域名仅允许 ' + STRICT[mode] + '，请切换网络或入口' if mode in STRICT else '播放地址策略无效'
            if not decision['address_family']:
                detail = '无法识别客户端地址类型，请检查反向代理的真实地址设置'
            return await refuse(403, decision | {'detail': detail})

        async def hint(message):
            if message['type'] in ('http.response.start', 'websocket.accept'):
                message.setdefault('headers', [])
                response = MutableHeaders(scope=message)
                response['X-JW-Address-Policy'] = mode
                if decision['preferred_family']:
                    response['X-JW-Preferred-Family'] = decision['preferred_family']
            await send(message)

        await self.app(scope, receive, hint)


def install(app, admin):
    cache = AddressCache()
    app.state.playback_address_cache = cache
    app.add_middleware(AddressAdmission, cache=cache)

    @app.put('/api/playback/address-policy/{host}', dependencies=[Depends(admin)])
    async def save(host: str, body: AddressPolicy):
        host = host.lower()

        def persist():
            with db.tx() as conn:
                conn.execute('SELECT pg_advisory_xact_lock(67922128)')
                rules = read_policies(conn)
                if host not in rules:
                    raise HTTPException(404, '请选择受管的主播放域名或独立播放域名')
                rules[host] = body.mode
                conn.execute("""INSERT INTO settings(key,value) VALUES(%s,%s)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""",
                             (KEY, Jsonb({k: v for k, v in rules.items() if v != 'dual'})))
                db.audit('playback_address', '播放地址策略已改为' + LABELS[body.mode], host, conn=conn)

        await run_in_threadpool(persist)
        cache.invalidate()
        return {'ok': True, 'mode': body.mode, 'message': '已保存，新连接将使用' + LABELS[body.mode]}


def candidates(host, mode):
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(row[4][0]) for row in answers]
    if not addresses or any(not ip.is_global or ip.is_multicast or getattr(ip, 'ipv4_mapped', None)
                            for ip in addresses):
        raise ValueError('需要公网地址')
    # Do not multiply probe load by the size of a CDN answer set.
    first = {}
    for ip in addresses:
        first.setdefault(f'IPv{ip.version}', ip)
    order = ('IPv6', 'IPv4') if mode == 'prefer_ipv6' else ('IPv4', 'IPv6')
    if mode in STRICT:
        order = (STRICT[mode],)
    return [first[family] for family in order if family in first]


def verify_endpoint(role, host, ip, ctx):
    def fetch(path, peek=False):
        # Pin the checked answer, keeping the original host for SNI and HTTP.
        with socket.create_connection((str(ip), 443), timeout=4) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                tls.sendall(('GET ' + path + ' HTTP/1.1\r\nHost: ' + host
                             + '\r\nConnection: close\r\nAccept: application/json\r\n\r\n').encode('ascii'))
                with http.client.HTTPResponse(tls) as reply:
                    reply.begin()
                    return (reply.status, reply.read(4096) if peek else b'', tls.getpeercert(),
                            reply.getheader('CF-Ray'), reply.getheader('Alt-Svc', ''))

    status, first, cert, edge, alt_svc = fetch('/health', True)
    healthy = status == 200 and json.loads(first) == {'ok': True, 'version': config.VERSION}
    root_status, root, _, _, _ = fetch('/', role == 'playback')
    if role == 'playback':
        probe_status, body, _, _, _ = fetch('/emby/System/Info/Public', True)
        public_info = json.loads(body) if probe_status == 200 else {}
        root_info = json.loads(root) if root_status == 200 else {}
        if not isinstance(public_info, dict) or not isinstance(root_info, dict):
            raise ValueError('入口响应格式不符')
        healthy = healthy and bool(public_info.get('Id')) and (
            root_status == 404 or root_info.get('Id') == public_info['Id'])
    else:
        healthy = healthy and root_status == 200
    return {'ok': healthy, 'connection': 'cloudflare' if edge else 'origin',
            'edge_location': edge.rpartition('-')[-1] if edge else '',
            'http3_advertised': 'h3=' in alt_svc, 'address_family': f'IPv{ip.version}',
            'expires_epoch': int(ssl.cert_time_to_seconds(cert['notAfter']))}


def check_domains(settings):
    if not settings.get('enabled'):
        return {'items': []}
    rules = policies({'domain': settings, KEY: db.setting(KEY, {})})

    def verify(item):
        role, host = item
        mode = rules.get(host, 'dual')
        row = {'role': role, 'domain': host, 'ok': False, 'address_policy': mode}
        try:
            addresses = candidates(host, mode)
            if not addresses:
                return row | {'message': '域名未解析出可用的 ' + STRICT[mode] + ' 地址'}
            ctx = ssl.create_default_context()
            for ip in addresses:
                try:
                    result = verify_endpoint(role, host, ip, ctx)
                except (OSError, ValueError, http.client.HTTPException):
                    continue
                row.update(result)
                if result['ok']:
                    fallback = mode in PREFERRED and result['address_family'] != PREFERRED[mode]
                    row['message'] = '证书受信任，入口响应通过' + ('，已回退到 ' if fallback else ' · ') + result['address_family']
                    return row
        except (OSError, ValueError):
            pass
        msg = '证书可用，入口路由响应不符' if 'connection' in row else '未验证通过，请检查 DNS、证书和反代路由'
        if mode in STRICT:
            msg += '，检测端需可用 ' + STRICT[mode]
        return row | {'message': msg}

    hosts = [('admin', settings['domain'])] if settings.get('domain') else []
    hosts.extend(('playback', host) for host in rules)
    with ThreadPoolExecutor(max_workers=3) as pool:
        return {'items': list(pool.map(verify, hosts))}
