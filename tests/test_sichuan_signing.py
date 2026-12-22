from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from orchestrator import cloud_links, db, gateway, local_signing, playback_regions, playback_settings
from orchestrator.adapters import UpstreamError, VerifiedMediaURL, anonymous_media_link

NODE = 'http://10.8.0.2:17843'
IP = '8.8.4.4'
URL = 'https://file.115cdn.net/film'
LINE = {'mode': 'auto', 'regional': True, 'regional_direct_only': True, 'provinces': ['四川']}


def test_only_same_sichuan_egress_in_strict_regional_direct(monkeypatch):
    settings = {'sichuan_signing': True, 'sichuan_signing_proxy': NODE, 'sichuan_signing_ip': IP}
    monkeypatch.setattr(db, 'setting', lambda *_: settings)
    monkeypatch.setattr(playback_regions, 'identify', lambda address: '四川' if address == IP else '')
    for mode in ('auto', 'proxy'):
        assert not local_signing.route_for(LINE, mode, IP)
    assert not local_signing.route_for({'mode':'direct'}, 'direct', IP)
    assert not local_signing.route_for(LINE, 'direct', '2001:4860::1')
    assert not local_signing.route_for(LINE, 'direct', '8.8.4.5')
    assert local_signing.route_for(LINE, playback_regions.mode_for('auto', LINE, IP), IP) == NODE
    settings['sichuan_signing'] = False
    assert not local_signing.route_for(LINE, 'direct', IP)


def test_settings_require_admin_and_private_proxy_and_survive_old_clients(monkeypatch):
    settings = {}
    monkeypatch.setattr(db, 'setting', settings.get)
    monkeypatch.setattr(db, 'save_setting', settings.__setitem__)
    monkeypatch.setattr(playback_regions, 'identify', lambda address: '四川' if address == IP else '')
    def admin(x_fixture_admin: str = Header(default='')):
        if x_fixture_admin!='test':
            raise HTTPException(401)
    app = FastAPI()
    playback_settings.install(app, admin)
    client = TestClient(app)
    path = '/api/playback/startup'
    pair = {'sichuan_signing': True, 'sichuan_signing_proxy': NODE, 'sichuan_signing_ip': IP}
    assert client.put(path, json=pair).status_code == 401
    client.headers['X-Fixture-Admin'] = 'test'
    assert not client.get(path).json()['sichuan_signing']
    for proxy in ('http://example.com:80', 'http://8.8.8.8:80', 'http://169.254.169.254:80',
                  'http://admin:pw@10.8.0.2:80', 'http://10.8.0.2:80/private'):
        assert client.put(path, json=pair|{'sichuan_signing_proxy':proxy}).status_code == 400
    assert client.put(path, json=pair).status_code == 200
    assert client.put(path, json={'warm_seconds':5}).status_code == 200
    assert client.get(path).json()['sichuan_signing_proxy'] == NODE
    assert client.put(path, json={'sichuan_signing':False}).status_code == 200
    assert not client.get(path).json()['sichuan_signing']


def test_local_failure_keeps_rn_redirect_and_never_tunnels_relay(monkeypatch):
    monkeypatch.setattr(local_signing, '_status', ('', '', 0))
    monkeypatch.setattr(local_signing.socket, 'create_connection', lambda *args, **kwargs: nullcontext())
    dummy_client = object()
    monkeypatch.setattr(httpx, 'Client', lambda **kw: nullcontext(dummy_client))
    hint = {'file':'17','pickcode':'abc123defg'}
    monkeypatch.setattr(cloud_links, 'unseal', lambda _:hint)
    monkeypatch.setattr(db, 'tx', lambda: nullcontext(SimpleNamespace(execute=lambda *_:
        SimpleNamespace(fetchone=lambda:{'value':'fixture'}))))
    calls = []
    resource = {'id':3,'path':'/fixture/Film.mkv','size':90,'provider_hash':'fingerprint',
                'provider_file_id':'17','mapping_version':1}
    account = {'id':2,'config':{'driver':'115 Cloud'},'secret':''}
    def download(account, file_id, pickcode, name, size, ua, *, tunnel=None, relay=False, **kwargs):
        calls.append((tunnel,relay))
        assert (file_id,name,size,ua)==('17','Film.mkv',90,'Player')
        if tunnel is not None:
            raise httpx.ConnectError('offline')
        return VerifiedMediaURL(URL,size,ua)
    monkeypatch.setattr(cloud_links, 'download', download)
    assert cloud_links.prepared(resource,account,'Player',local_proxy=NODE)==URL
    assert calls==[(dummy_client,False),(None,False)]
    assert local_signing.snapshot(NODE)['outcome']=='fallback'
    assert cloud_links.prepared(resource,account,'Player',relay=True,local_proxy=NODE)==URL
    assert calls[-1]==(None,True)
    assert cloud_links.prepared(resource,account,'Player',local_proxy=NODE)==URL
    assert calls.count((dummy_client,False))==1


def test_local_success_can_be_identified_and_cdn_verification_is_allowlisted(monkeypatch):
    monkeypatch.setattr(local_signing, '_status', ('', '', 0))
    monkeypatch.setattr(local_signing.socket, 'create_connection', lambda *args, **kwargs: nullcontext())
    node = object()
    monkeypatch.setattr(httpx, 'Client', lambda **kw: nullcontext(node))
    link = local_signing.attempt(NODE, lambda transport: VerifiedMediaURL(URL,90,'Player') if transport is node else None)
    assert link.source=='115-sichuan'
    assert local_signing.snapshot(NODE)['outcome']=='ready'
    with pytest.raises(UpstreamError):
        anonymous_media_link('https://not-115.example/media','Player',tunnel=node)


def test_closed_proxy_falls_back_without_consuming_provider_admission(monkeypatch):
    monkeypatch.setattr(local_signing, '_status', ('', '', 0))
    def closed(*args, **kwargs):
        raise ConnectionRefusedError
    monkeypatch.setattr(local_signing.socket, 'create_connection', closed)
    assert local_signing.attempt(NODE, lambda _:pytest.fail('provider call must not start')) is None
    assert local_signing.snapshot(NODE)['outcome']=='fallback'


def test_gateway_never_gives_local_signer_to_proxy_route(monkeypatch):
    def choose(*_, route_mode, local_proxy, **kwargs):
        return route_mode, local_proxy
    monkeypatch.setattr(gateway, '_choose', choose)
    assert gateway.choose('7','Player',IP,route_mode='direct',local_proxy=NODE)==('direct',NODE)
    assert gateway.choose('7','Player',IP,route_mode='proxy',local_proxy=NODE)==('proxy','')
