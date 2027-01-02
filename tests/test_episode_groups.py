"""Regression coverage for range requests using the real standalone endpoints."""
from datetime import datetime
import uuid

from psycopg.types.json import Jsonb

from orchestrator import db, discovery, workflow
from test_lite import body, household, member_client
from test_workflow import isolated


SHOW = dict(title='完美世界', media_type='tv', media_id=124003, season=1)


def group(client, first=289, last=290, chosen=()):
    result = client.post('/api/lite/requests', json=body(**SHOW, episode_start=first, episode_end=last))
    assert result.status_code == 200, result.text
    request = result.json()
    with db.tx() as c:
        parent = c.execute('SELECT * FROM jobs WHERE id=%s', (request['job_id'],)).fetchone()
    parent['context']['expected'] = list(range(first, last+1))
    workflow.advance_episode_range(parent, chosen)
    refs = parent['context']['range_children']
    return request, {n % 100000: uuid.UUID(key) for key,n in refs.items()}


def test_range_reads_live_source_and_retry_times_without_exposing_shared_jobs(household, monkeypatch):
    monkeypatch.setattr(discovery, 'native_lookup', lambda viewer: (None, None))
    member, _ = member_client(household, 'episode-viewer')
    request, ids = group(member)
    assert set(ids) == {289, 290}
    with db.tx() as c:
        c.execute("""UPDATE jobs SET title='private-release-name', last_error='来源检索未完成，页面读取未完成 private-error',
            context=context||%s, updated_at=now(), next_run=now()+interval '1 hour' WHERE id=%s""",
            (Jsonb({'source_wait': True}), ids[289]))
        earlier = c.execute("""UPDATE jobs SET context=context||%s, updated_at=now(),
            next_run=now()+interval '20 minutes' WHERE id=%s RETURNING next_run""",
            (Jsonb({'_waiting_sources': True}), ids[290])).fetchone()['next_run']
    for endpoint, key in (('/api/lite/requests','items'), ('/api/lite/household','requests')):
        reply = member.get(endpoint)
        assert reply.status_code == 200, reply.text
        for private in ('private-release-name', 'private-error', '_children', *(str(v) for v in ids.values())):
            assert private not in reply.text
        item = reply.json()[key][0]
        assert not item['can_retry']
        assert item['range_status']['verified'] == 0
        assert item['range_status']['page'] == item['range_status']['waiting_source'] == 1
        assert datetime.fromisoformat(item['next_review_at'].replace('Z', '+00:00')) == earlier
        assert item['episodes'] == [
            {'season':1, 'episode':289, 'stage':'page'},
            {'season':1, 'episode':290, 'stage':'waiting_source'},
        ]
    assert member.post('/api/jobs/'+request['job_id']+'/retry', json={}).status_code == 401
    with db.tx() as c:
        c.execute("UPDATE jobs SET state='importing', progress=90 WHERE id=%s", (ids[289],))
    refreshed = member.get('/api/lite/requests').json()['items'][0]
    assert refreshed['range_status']['intake'] == 1 and not refreshed['range_status'].get('page')
    assert refreshed['range_status']['verified'] == 0


def test_manual_range_retry_wakes_only_waiting_reads_once(household):
    request, ids = group(household, last=295)
    with db.tx() as c:
        c.execute("""UPDATE jobs SET next_run=now()+interval '1 hour',context=context||%s
            WHERE id=ANY(%s)""", (Jsonb({'source_wait': True}), list(ids.values())))
        c.execute("UPDATE jobs SET context=(context-'source_wait')||%s WHERE id=%s",
                  (Jsonb({'_waiting_sources':True}), ids[290]))
        c.execute('UPDATE jobs SET context=context||%s WHERE id=%s',
                  (Jsonb({'retry_schedule':{'kind':'daily_rollover'}}), ids[291]))
        c.execute("UPDATE jobs SET lease_until=now()+interval '1 minute' WHERE id=%s", (ids[292],))
        c.execute('UPDATE jobs SET policy=policy||%s WHERE id=%s',
                  (Jsonb({'_subscription_id':str(uuid.uuid4())}), ids[293]))
        c.execute('UPDATE jobs SET context=context||%s WHERE id=%s',
                  (Jsonb({'dian_feed_id':str(uuid.uuid4())}), ids[294]))
        c.execute('UPDATE jobs SET cancel_requested=true WHERE id=%s', (ids[295],))
    endpoint = '/api/jobs/'+request['job_id']+'/retry'
    assert household.post(endpoint, json={}).status_code == 200
    assert '刚刚' in household.post(endpoint, json={}).json()['message']
    with db.tx() as c:
        due = c.execute("SELECT id FROM jobs WHERE next_run<=now() AND identity ? 'episode'").fetchall()
        assert {x['id'] for x in due} == {ids[289], ids[290]}
        assert c.execute('SELECT count(*) n FROM jobs').fetchone()['n'] == 8


def test_cancel_range_keeps_shared_and_committed_episodes(household):
    owner, _ = member_client(household, 'range-owner')
    request, ids = group(owner, last=292)
    separate = household.post('/api/lite/requests', json=body(**SHOW, episode=290)).json()
    assert separate['job_id'] == str(ids[290])
    other, overlap = group(household, 292, 293)
    assert overlap[292] == ids[292]
    with db.tx() as c:
        c.execute('UPDATE jobs SET context=context||%s WHERE id=%s',
                  (Jsonb({'dian_feed_id':str(uuid.uuid4())}), ids[291]))
    assert owner.post('/api/lite/requests/'+request['key']+'/cancel').status_code == 200
    with db.tx() as c:
        stopped = c.execute('SELECT id FROM jobs WHERE cancel_requested').fetchall()
    assert {x['id'] for x in stopped} == {uuid.UUID(request['job_id']), ids[289]}
    assert household.post('/api/lite/requests/'+other['key']+'/cancel').status_code == 200
    with db.tx() as c:
        assert c.execute('SELECT cancel_requested FROM jobs WHERE id=%s',(ids[292],)).fetchone()['cancel_requested']


def test_cancelling_single_keeps_live_range(household):
    single=household.post('/api/lite/requests',json=body(**SHOW,episode=290)).json()
    _, ids=group(household)
    assert str(ids[290])==single['job_id']
    assert household.post('/api/lite/requests/'+single['key']+'/cancel').status_code==200
    with db.tx() as c:
        assert not c.execute('SELECT cancel_requested FROM jobs WHERE id=%s',(ids[290],)).fetchone()['cancel_requested']


def test_completed_child_wakes_inventory_without_claiming_unverified_coverage(household):
    request, ids = group(household, chosen=[{'name':'完美世界.S01E289.mkv'}, {'name':'完美世界.S02E290.mkv'}])
    assert set(ids) == {290}
    with db.tx() as c:
        child = c.execute('SELECT * FROM jobs WHERE id=%s', (ids[290],)).fetchone()
    workflow.transition(child, 'completed', 100)
    with db.tx() as c:
        parent = c.execute("""SELECT state, next_run<=now()+interval '6 seconds' AS due
            FROM jobs WHERE id=%s""", (request['job_id'],)).fetchone()
    assert parent['state'] == 'searching' and parent['due']
    item = household.get('/api/lite/requests').json()['items'][0]
    assert item['status'] == 'accepted'
    assert item['range_status']['verified'] == 1 and item['range_status']['checking'] == 1
