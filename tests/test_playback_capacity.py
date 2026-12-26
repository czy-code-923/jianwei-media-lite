import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from orchestrator import db, gateway, playback_capacity
from test_lite import household, member_client
from test_sources_and_retention import source
from test_workflow import isolated

URL = '/api/playback/capacity'


def test_live_panel_and_limit_are_admin_only(household):
    from orchestrator.api import app
    disk = source('openlist', redirect_compatible=True, play_max_concurrent=5, play_reserved_slots=1,
                  stream_proxy_enabled=True, private_value='must-be-redacted')
    member, _ = member_client(household, 'viewer')
    for client in (TestClient(app), member):
        assert client.get(URL).status_code in (401, 403)
        assert client.put(URL+'/'+disk, json={'limit': 1}, headers={'X-JW-Intent': 'admin'}).status_code in (401, 403)
    reply = household.get(URL)
    assert reply.status_code == 200 and reply.headers['Cache-Control'] == 'no-store'
    assert 'must-be-redacted' not in reply.text
    row = reply.json()['accounts'][0]
    assert row['total'] == row['available'] == row['limit'] == 4 and row['delivery_mode'] == 'auto'
    for body, expected in (({'limit': 0}, 422), ({'limit': True}, 422), ({'limit': 5}, 400),
                           ({'limit': 1, 'delivery_mode': 'proxy'}, 422)):
        assert household.put(URL+'/'+disk, json=body).status_code == expected
    for other in (source(), source('openlist', playback_helper_for=disk), source('openlist', deleted=True)):
        assert household.put(URL+'/'+other, json={'limit': 1}).status_code == 404
    assert len(household.get(URL).json()['accounts']) == 1


def test_unconfirmed_and_expired_leases_background_traffic_and_range_counts(household):
    assert household.get(URL).json()['accounts'] == []
    db.save_setting('stream_proxy', {'max_transfers': 4})
    disk = source('openlist', redirect_compatible=True, stream_proxy_enabled=True,
                  play_max_concurrent=7, relay_max_transfers=3)
    with db.tx() as conn:
        for i, (mode, state, ttl) in enumerate([('direct','playing',60), ('proxy','reserved',60),
                                                ('','reserved',60), ('direct','playing',-1)]):
            conn.execute("""INSERT INTO playback_leases(viewer,item_id,connector_id,state,delivery,expires_at)
                VALUES(%s,'same',%s,%s,%s,now()+%s*interval '1 second')""", (str(i), disk, state, mode, ttl))
        for ttl in (60, 60, -1):
            conn.execute("""INSERT INTO proxy_transfers(id,connector_id,viewer,expires_at)
                VALUES(%s,%s,'1',now()+%s*interval '1 second')""", (uuid.uuid4(), disk, ttl))
        for scope in ('probe:1', 'download', 'api'):
            conn.execute("INSERT INTO account_leases(id,connector_id,scope) VALUES(%s,%s,%s)",
                         (uuid.uuid4(), disk, scope))
    data = household.get(URL).json()
    assert data['groups'] == 1 and data['active_transfers'] == 2 and data['max_transfers'] == 4
    row = data['accounts'][0]
    assert row['active'] == 3 and row['reserved'] == 2 and row['playing'] == 1
    assert row['direct'] == row['proxy'] == row['unknown'] == 1
    assert row['background'] == 2 and row['available'] == 2 and row['downloads'] == row['probes'] == 1
    assert row['transfers'] == 2 and row['transfer_limit'] == 3
    with db.tx() as conn:
        conn.execute("UPDATE connectors SET circuit_until=now()+interval '1 minute' WHERE id=%s", (disk,))
    blocked = household.get(URL).json()['accounts'][0]
    assert blocked['backoff_seconds'] > 0 and not blocked['available']


def test_concurrent_admission_and_live_reduction_preserve_playback(household):
    disk = source('openlist', play_max_concurrent=6, playback_limit=3, stream_proxy_enabled=True)
    barrier = Barrier(8)

    def start(i):
        barrier.wait(10)
        return gateway.reserve(disk, 'movie', str(i))

    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = [str(i) for i, ok in enumerate(pool.map(start, range(8))) if ok]
    assert len(admitted) == 3
    assert household.put(URL+'/'+disk, json={'limit': 1}).json() == {'ok': True, 'limit': 1}
    assert gateway.reserve(disk, 'movie', admitted[0])
    assert not gateway.reserve(disk, 'movie', 'new')
    row = playback_capacity.snapshot()['accounts'][0]
    assert (row['active'], row['limit'], row['available'], row['starts']) == (3, 1, 0, 3)
    assert household.put(URL+'/'+disk, json={'limit': 4}).status_code == 200
    assert gateway.reserve(disk, 'movie', 'new')
    assert not gateway.reserve(disk, 'movie', 'other')
    assert db.connectors('openlist')[0]['config']['stream_proxy_enabled']
    gateway.release(disk, 'movie', 'new')
    assert household.get(URL).json()['accounts'][0]['available'] == 1


def test_direct_backoff_and_relay_budget_do_not_double_capacity(household):
    source('openlist', delivery_mode='auto', redirect_compatible=True, stream_proxy_enabled=True,
           play_max_concurrent=3, relay_max_transfers=2)
    def counts():
        row = household.get(URL).json()['accounts'][0]
        return row['direct_available'], row['proxy_available'], row['available']
    assert counts() == (3, 1, 3)
    with db.tx() as c:
        c.execute("UPDATE connectors SET health=jsonb_build_object('direct_backoff_until',extract(epoch FROM now())+30)")
    assert counts() == (0, 1, 1)
    db.save_setting('gateway_policy', {'redirect_only': True})
    assert counts() == (0, 0, 0)
