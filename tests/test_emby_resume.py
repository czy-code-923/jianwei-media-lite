import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator import emby_streams, gateway, lite_emby, people, playback_lines


@pytest.fixture
def viewer(monkeypatch):
    calls = []
    policy = {'IsAdministrator': False, 'EnableAllFolders': False, 'EnabledFolders': ['series']}
    episode = {'Id': '77', 'UserData': {'PlaybackPositionTicks': 2400000000}, 'Chapters': [{}]}

    def native(request):
        assert request.headers['X-Emby-Token'] == 'session-token'
        path = request.url.path
        if path == '/Users/viewer':
            return httpx.Response(200, json={'Id': 'viewer', 'Policy': policy})
        calls.append(request.url)
        if path == '/Users/viewer/Items':
            allowed = request.url.params['Ids'] == '77'
            return httpx.Response(200, json={'Items': [episode] if allowed else []})
        if path == '/Users/viewer/Items/77':
            return httpx.Response(200, json=episode)
        return httpx.Response(200, json={'Items': [episode]})

    monkeypatch.setattr(lite_emby, 'connection', lambda: {'id': 'fixture', 'config': {'url': 'http://emby'}})
    monkeypatch.setattr(lite_emby, 'playback_session', lambda *_: {'user_id': 'viewer', 'device_key': 'phone'})
    monkeypatch.setattr(playback_lines, 'routing_settings', lambda: {})
    monkeypatch.setattr(people, 'enabled', lambda: False)
    monkeypatch.setattr(gateway, 'shared_secret', lambda: None)
    monkeypatch.setattr(emby_streams, 'remove_unavailable', lambda data: data)
    app = FastAPI()
    lite_emby.install(app, lambda: None)
    app.state.emby_transport = httpx.MockTransport(native)
    with TestClient(app, headers={'X-Emby-Token': 'session-token'}) as client:
        yield client, calls, policy


@pytest.mark.parametrize('path', ['Items/Resume', 'Users/viewer/Items/Resume', 'items/resume/'])
def test_restricted_resume_uses_native_user_list_without_item_lookup(viewer, path):
    client, calls, _ = viewer
    result = client.get('/emby/' + path, params={'UserId': 'viewer', 'Limit': 8})
    assert result.status_code == 200
    assert result.json()['Items'][0]['UserData']['PlaybackPositionTicks'] == 2400000000
    assert 'Chapters' not in result.json()['Items'][0]
    assert result.headers['cache-control'] == 'private, no-store'
    assert len(calls) == 1 and calls[0].path == '/Users/viewer/Items/Resume'
    assert dict(calls[0].params) == {'Recursive': 'true', 'EnableUserData': 'true',
                                     'MediaTypes': 'Video,Audio', 'Limit': '8'}
    overrides = {'recursive': 'false', 'enableUserData': 'false', 'MEDIATYPES': 'Audio'}
    assert client.head('/emby/' + path, params=overrides).status_code == 200
    assert len(calls) == 2 and dict(calls[1].params) == overrides


@pytest.mark.parametrize('all_folders', [False, True])
@pytest.mark.parametrize('path', [
    'Items/Resume?userId=other',
    'Users/viewer/Items/Resume?UserId=viewer&userid=other',
    'Users/other/Items/Resume',
    'Users/other/Items/Resume?UserId=other',
    'Users/other/items/resume/?userid=viewer',
])
def test_resume_rejects_foreign_user_before_reading_progress(viewer, path, all_folders):
    client, calls, policy = viewer
    policy['EnableAllFolders'] = all_folders
    assert client.get('/emby/' + path).status_code == 403
    assert not calls


def test_resume_requires_authenticated_read(viewer):
    client, calls, _ = viewer
    assert client.get('/emby/Items/Resume', headers={'X-Emby-Token': ''}).status_code == 401
    assert client.post('/emby/Items/Resume').status_code == 405
    assert client.delete('/emby/Users/other/Items/Resume/').status_code == 405
    assert not calls


@pytest.mark.parametrize('prefix', ['Items/', 'Users/viewer/Items/'])
def test_restricted_details_still_check_library_permissions(viewer, prefix):
    client, calls, _ = viewer
    assert client.get('/emby/' + prefix + '77').json()['Id'] == '77'
    assert calls[0].params['Ids'] == '77' and calls[1].path == '/Users/viewer/Items/77'
    assert client.get('/emby/' + prefix + 'Resume-2').status_code == 403
    assert len(calls) == 3 and calls[2].params['Ids'] == 'Resume-2'
