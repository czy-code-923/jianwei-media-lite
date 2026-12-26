from fastapi.testclient import TestClient
from test_lite import household, isolated

from orchestrator import db, playback_address


def test_policy_updates_restrict_new_requests_and_keep_admin_access(household):
    from orchestrator.api import app

    host = 'media.example'
    alias = 'secondary.example'
    db.save_setting('domain', {'enabled': True, 'playback': host,
                                'playback_aliases': [{'host': alias, 'line': ''}]})
    db.save_setting('playback_lines', [{'key': 'home', 'name': '家庭', 'enabled': True, 'mode': 'direct'}])
    app.state.playback_address_cache.invalidate()
    save = '/api/playback/address-policy/'
    path = '/emby/line/home/route-status'
    ipv4 = TestClient(app, client=('8.8.8.8', 123), base_url='https://' + host)
    ipv6 = TestClient(app, client=('2001:db8::1', 123), base_url='https://' + host)
    assert ipv4.put(save + host, json={'mode': 'dual'}, headers={'X-JW-Intent': 'admin'}).status_code == 401
    assert ipv4.get(path).json()['address_policy'] == 'dual'
    assert household.put(save + 'invalid.example', json={'mode': 'dual'}).status_code == 404
    assert household.put(save + host, json={'mode': 'ipv4'}).status_code == 422
    assert household.put(save + host, json={'mode': 'ipv6_only'}).is_success
    assert ipv4.get(path).status_code == 403 and ipv6.get(path).is_success
    assert ipv4.get('https://' + alias + path).json()['address_policy'] == 'dual'
    assert household.put(save + alias, json={'mode': 'prefer_ipv4'}).is_success
    expected = {host: 'ipv6_only', alias: 'prefer_ipv4'}
    assert household.get('/api/playback/lines').json()['address_policies'] == expected
    rows = household.get('/api/lite/playback-entrances').json()['items']
    assert len(rows) == 4
    for row in rows:
        assert row['address_policy'] == expected[row['id'].split(':')[1]]
    assert household.put(save + host, json={'mode': 'ipv4_only'}).is_success
    assert ipv4.get(path).is_success and ipv6.get(path).status_code == 403
    assert household.put(save + host, json={'mode': 'dual'}).is_success
    assert ipv6.get(path).is_success
    assert db.setting(playback_address.KEY) == {alias: 'prefer_ipv4'}
    app.state.playback_address_cache.invalidate()
