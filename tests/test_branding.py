"""Branding permissions, bounded images and native configuration round trips."""
import base64
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from orchestrator import api, branding, db
from orchestrator.security import seal
from test_lite import household, member_client
from test_sources_and_retention import source
from test_workflow import isolated

ROOT = '/api/lite/branding'
EMBY = ROOT + '/emby'


def png(width=96, color='blue'):
    out = io.BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text('Comment', 'private-camera-metadata')
    Image.new('RGBA', (width, 42), color).save(out, 'PNG', pnginfo=metadata)
    return base64.b64encode(out.getvalue()).decode('ascii')


def test_branding_is_public_and_admin_only_for_changes(household):
    guest = TestClient(api.app, headers={'X-JW-Intent': 'admin'})
    family, _ = member_client(household, 'test-viewer')
    original = guest.get(ROOT).json()
    assert original == {'name': branding.DEFAULT_NAME, 'icon_url': branding.DEFAULT_ICON, 'custom_icon': False}
    for viewer in (guest, family):
        assert viewer.put(ROOT, json={'name': 'unauthorized'}).status_code == 401
        assert viewer.get(EMBY).status_code == 401
        assert viewer.put(EMBY, json={'name': 'unauthorized', 'revision': '0'*64}).status_code == 401
        assert viewer.post(EMBY+'/css', json={'icon': png()}).status_code == 401
    assert household.put(ROOT, json={'name': 'blocked'}, headers={'Origin': 'https://outside.invalid'}).status_code == 403
    assert household.put(ROOT, json={'name': '  小院 & 影院  '}).json()['name'] == '小院 & 影院'
    identity = household.put(ROOT, json={'icon': png()}).json()
    assert guest.get(ROOT).json() == family.get(ROOT).json() == identity
    assert identity['custom_icon'] and identity['name'] == '小院 & 影院'
    response = guest.get(identity['icon_url'])
    assert response.headers['content-type'] == 'image/png' and response.headers['x-content-type-options'] == 'nosniff'
    assert b'private-camera-metadata' not in response.content
    with Image.open(io.BytesIO(response.content)) as icon:
        assert icon.size == (128, 128) and icon.getpixel((0, 0))[3] == 0 and icon.getpixel((64, 64))[2] == 255
    assert guest.get('/favicon.ico').content == response.content
    changed = household.put(ROOT, json={'icon': png(color='purple')}).json()
    assert changed['icon_url'] != identity['icon_url']
    assert household.put(ROOT, json={'icon': ''}).json() == original | {'name': '小院 & 影院'}
    assert guest.get(ROOT + '/icon').headers['content-type'] == 'image/svg+xml'
    assert guest.get(original['icon_url']).status_code == 200


def test_branding_rejects_executable_and_excessive_input(household):
    before = household.get(ROOT).json()
    for name in ('', '   ', '<svg onload=1>', 'a'*41, '换\n行', '\u202eabc'):
        assert household.put(ROOT, json={'name': name}).status_code == 422
    for icon in ('not-an-image', base64.b64encode(b'<svg onload="alert(1)"/>').decode(),
                 png(1025), png(color=(0, 0, 0, 0)), 'X'*(branding.MAX_B64 + 1)):
        response = household.put(ROOT, json={'icon': icon, 'name': 'also not saved'})
        assert response.status_code == 422 and len(response.content) < 512
    assert household.put(ROOT, json={'icon': 'X'*131072}).status_code == 413
    assert household.put(ROOT, json={'url': 'https://outside.invalid/logo.svg'}).status_code == 422
    assert household.get(ROOT).json() == before


@pytest.fixture
def native(monkeypatch):
    connector = source('emby', url='http://127.0.0.1:8096/emby', allow_private=True)
    with db.tx() as conn:
        conn.execute('UPDATE connectors SET secret=%s WHERE id=%s', (seal({'token': 'fixture-only'}), connector))
    state = {branding.CONFIG: {'ServerName': '原名称', 'Other': 'hidden-value'},
             branding.WEB: {'LoginDisclaimer': 'hidden-disclaimer', 'CustomCss': '.old{color:red}\r\n'},
             'writes': [], 'support': True, 'ignore': False}

    def handle(self, request):
        assert request.url.host == '127.0.0.1' and request.headers['X-Emby-Token'] == 'fixture-only'
        path = request.url.path.removeprefix('/emby')
        if path == '/Branding/Css':
            assert request.method == 'GET'
            return httpx.Response(200 if state['support'] else 403, headers={'content-type':'text/css'})
        assert path in (branding.CONFIG, branding.WEB)
        if request.method == 'POST':
            state['writes'].append(path)
            if not state['ignore']:
                state[path] = json.loads(request.content)
            return httpx.Response(204)
        return httpx.Response(200, json=state[path])

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', handle)
    return state


def test_native_name_preserves_settings_and_checks_readback(household, native):
    state = household.get(EMBY).json()
    assert set(state) == {'name', 'revision'} and state['name'] == '原名称'
    assert not native['writes']
    change = {'name': '客厅服务器', 'revision': state['revision']}
    assert household.put(EMBY, json=change).status_code == 200
    assert native[branding.CONFIG] == {'ServerName': '客厅服务器', 'Other': 'hidden-value'}
    assert native['writes'] == [branding.CONFIG]
    assert household.get(ROOT).json()['name'] == branding.DEFAULT_NAME
    assert household.put(EMBY, json=change).status_code == 409
    assert native['writes'] == [branding.CONFIG]
    native['ignore'] = True
    state = household.get(EMBY).json()
    assert household.put(EMBY, json=state | {'name':'未写入'}).status_code == 502
    assert household.get(EMBY).json()['name'] == '客厅服务器'


def test_native_web_icon_keeps_third_party_css_and_reverts(household, native):
    original = native[branding.WEB].copy()
    for icon in (png(), png(color='yellow'), ''):
        state = household.get(EMBY+'?target=icon').json()
        assert state['can_write'] and 'hidden' not in str(state) and state['has_other_css']
        assert household.put(EMBY, json={'revision':state['revision'], 'icon':icon}).status_code == 200
        css = native[branding.WEB]['CustomCss']
        assert css.startswith(original['CustomCss']) and css.count(branding.START) == int(bool(icon))
        if icon:
            assert '.pageTitleWithDefaultLogo' in css and '.navDrawerLogo' in css and branding.DATA in css
    assert native[branding.WEB] == original
    assert native['writes'] == [branding.WEB]*3
    assert not household.get(ROOT).json()['custom_icon']
    native[branding.WEB]['CustomCss'] += branding.START + 'hand-edited'
    assert household.get(EMBY+'?target=icon').status_code == 409


def test_unsupported_web_icon_blocks_writes_and_offers_local_css(household, native):
    native[branding.WEB] = {}
    native['support'] = False
    state = household.get(EMBY+'?target=icon').json()
    assert not state['can_write']
    change = {'icon':png(), 'revision':state['revision']}
    assert household.put(EMBY, json=change).status_code == 409
    assert household.post(EMBY+'/css', json={'icon':png()}).json()['css'].startswith(branding.START)
    assert native['writes'] == [] and db.connectors('emby')[0]['circuit_until'] is None
    native['support'] = True
    assert household.get(EMBY+'?target=icon').json()['can_write']
    assert household.put(EMBY, json=change).status_code == 200
    assert native['writes'] == [branding.WEB]
