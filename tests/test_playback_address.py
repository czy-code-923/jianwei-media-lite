import ipaddress

import pytest
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from orchestrator import db, playback_address as address, playback_entrances, playback_lines, playback_regions


MAIN = 'media.example'
ALIAS = 'alternate.example'
DOMAIN = {'enabled': True, 'playback': MAIN, 'playback_aliases': [{'host': ALIAS, 'line': ''}]}


def application():
    app = FastAPI()

    def admin(request: Request):
        if request.headers.get('x-role') != 'admin':
            raise HTTPException(401)

    address.install(app, admin)
    playback_lines.install(app, admin)
    playback_entrances.install(app, admin)
    playback_regions.install(app, admin)

    @app.websocket('/emby/line/home/socket')
    async def connect(ws: WebSocket):
        await ws.accept()
        await ws.close()

    @app.api_route('/{path:path}', methods=['GET', 'POST', 'HEAD'])
    async def echo(request: Request):
        return {'host': request.url.hostname}

    return app


@pytest.mark.parametrize('mode,peer,allowed', [
    ('ipv4_only', '::ffff:8.8.8.8', True), ('ipv4_only', '2001:db8::1', False),
    ('ipv6_only', '8.8.8.8', False), ('ipv6_only', '2001:db8::1', True),
    ('ipv6_only', '::ffff:8.8.8.8', False), ('ipv4_only', 'testclient', False),
    ('ipv4_only', '0.0.0.0', False), ('ipv6_only', '::', False),
    ('prefer_ipv4', '2001:db8::1', True), ('prefer_ipv6', '8.8.8.8', True),
    ('dual', '2001:db8::1', True), ('dual', 'testclient', True),
])
def test_ip_admission_covers_every_route_before_selecting_media(monkeypatch, mode, peer, allowed):
    loads = []
    monkeypatch.setattr(address, 'load', lambda: loads.append(1) or {MAIN: mode, ALIAS: 'dual'})
    monkeypatch.setattr(playback_regions, 'identify', lambda ip: '')
    monkeypatch.setattr(playback_lines, 'match', lambda *args: ({'mode': 'direct', 'key': 'home'}, '', ''))
    monkeypatch.setenv('JW_ORIGINS', 'https://admin.example')
    forged = {'X-Forwarded-For': '8.8.8.8', 'X-Real-IP': '8.8.8.8', 'CF-Connecting-IP': '8.8.8.8',
              'Origin': 'https://admin.example', 'Host': 'MEDIA.example.:443'}
    app = application()
    with TestClient(app, client=(peer, 8899), base_url='https://'+MAIN) as client:
        for method, path in [
                ('GET', '/'), ('GET', '/emby/System/Info/Public'),
                ('POST', '/emby/Users/AuthenticateByName'), ('GET', '/emby/Items/1/Images/Primary'),
                ('GET', '/emby/line/direct/Videos/1/stream'), ('HEAD', '/emby/line/relay/Videos/1/stream'),
                ('GET', '/emby/line/home/route-status')]:
            response = client.request(method, path, headers=forged)
            assert response.status_code == (200 if allowed else 403)
            if allowed and path == '/':
                assert response.json()['host'] == MAIN
        assert response.headers['access-control-allow-origin'] == 'https://admin.example'
        assert 'no-store' in response.headers['cache-control']
        body = response.json()
        assert body['address_allowed'] is allowed and body['address_policy'] == mode
        assert body['preferred_family'] == address.PREFERRED.get(mode, '')
        assert '8.8.8.8' not in response.text and '2001:db8' not in response.text
        if mode in address.PREFERRED:
            assert response.headers['x-jw-preferred-family'] == address.PREFERRED[mode]
        if not allowed:
            assert 'detail' in body and 'regional_mode' not in body
            with pytest.raises(WebSocketDisconnect) as closed:
                with client.websocket_connect('wss://media.example/emby/line/home/socket'):
                    pytest.fail('unexpected websocket admission')
            assert closed.value.code == 1008
        else:
            with client.websocket_connect('wss://media.example/emby/line/home/socket'):
                pass
        assert client.get('https://'+ALIAS+'/emby').is_success
        assert len(loads) == 1


def test_proxy_peer_must_have_a_verified_address_and_does_not_trust_extra_headers(monkeypatch):
    monkeypatch.setattr(address, 'load', lambda: {MAIN: 'ipv4_only'})
    bridge = '172.30.62.10'
    monkeypatch.setenv('FORWARDED_ALLOW_IPS', bridge)
    app = ProxyHeadersMiddleware(application(), trusted_hosts=bridge)
    with TestClient(app, client=(bridge, 443), base_url='https://'+MAIN) as client:
        assert client.get('/', headers={'CF-Connecting-IP': '8.8.8.8'}).status_code == 403
        assert client.get('/', headers={'X-Forwarded-For': '8.8.8.8, 2001:db8::1'}).status_code == 403
        assert client.get('/', headers={'X-Forwarded-For': '2001:db8::1, 8.8.8.8'}).is_success
    with TestClient(app, client=('2001:db8::1', 443), base_url='https://'+MAIN) as client:
        assert client.get('/', headers={'X-Forwarded-For': '8.8.8.8'}).status_code == 403


def test_database_error_does_not_disable_strict_policy(monkeypatch):
    def unavailable():
        raise RuntimeError('test')
    monkeypatch.setattr(address, 'load', unavailable)
    with TestClient(application(), base_url='https://'+MAIN) as client:
        assert client.get('/emby/Videos/1/stream').status_code == 503
        assert client.get('/health').is_success


def test_domain_probe_observes_order_fallback_and_strict_dns(monkeypatch):
    def answers(*args, **kwargs):
        return [(None, None, None, None, (ip, 443)) for ip in ('8.8.8.8', '2606:4700:4700::1111')]
    seen = []
    def probe(role, host, ip, ctx):
        seen.append((host, ip.version))
        if ip.version == 6:
            raise TimeoutError()
        return {'ok': True, 'address_family': 'IPv4'}
    monkeypatch.setattr(address.socket, 'getaddrinfo', answers)
    monkeypatch.setattr(address, 'verify_endpoint', probe)
    monkeypatch.setattr(db, 'setting', lambda *_: {MAIN: 'prefer_ipv6', ALIAS: 'ipv6_only'})
    rows = address.check_domains(DOMAIN)['items']
    assert rows[0]['ok'] and '回退到 IPv4' in rows[0]['message']
    assert not rows[1]['ok'] and 'IPv6' in rows[1]['message']
    assert [v for h, v in seen if h == MAIN] == [6, 4]
    assert [v for h, v in seen if h == ALIAS] == [6]
    assert [x.version for x in address.candidates(MAIN, 'prefer_ipv4')] == [4, 6]
    monkeypatch.setattr(address.socket, 'getaddrinfo', lambda *_, **kw: answers()[:1])
    assert address.candidates(MAIN, 'ipv6_only') == []
    assert address.candidates(MAIN, 'ipv4_only') == [ipaddress.ip_address('8.8.8.8')]
    monkeypatch.setattr(address.socket, 'getaddrinfo', lambda *_, **kw: answers()+[(0,0,0,0,('127.0.0.1',443))])
    with pytest.raises(ValueError):
        address.candidates(MAIN, 'prefer_ipv6')
