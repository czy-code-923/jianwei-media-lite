import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from psycopg.types.json import Jsonb

from orchestrator import db, subscription_windows as windows, workflow
from test_automation import resource
from test_workflow import isolated


def test_weekly_window_uses_local_calendar_and_stops_early():
    cfg=windows.normalize({'start_local':'2026-12-20T11:00','check_minutes':10,'duration_hours':24,'repeat_days':7},'Asia/Shanghai')
    start=datetime(2026,12,20,3,tzinfo=timezone.utc)
    assert windows.next_check(cfg,{},start-timedelta(seconds=1))==start.timestamp()
    current=windows.round_at(cfg,start+timedelta(minutes=1))
    assert current['open'] and current['starts_at']==start.timestamp()
    assert current['ends_at']==(start+timedelta(hours=24)).timestamp()
    assert windows.next_check(cfg,{},start+timedelta(minutes=1))==(start+timedelta(minutes=11)).timestamp()
    done={'starts_at':current['starts_at'],'finished':'imported'}
    assert windows.next_check(cfg,done,start+timedelta(minutes=2))==(start+timedelta(days=7)).timestamp()
    assert not windows.round_at(cfg,start+timedelta(hours=24))['open']
    assert windows.round_at(cfg,start+timedelta(days=7))['open']
    with pytest.raises(ValueError):windows.normalize(cfg|{'check_minutes':9},'Asia/Shanghai')
    with pytest.raises(ValueError):windows.normalize(cfg|{'duration_hours':25,'repeat_days':1},'Asia/Shanghai')


def test_round_queues_one_episode_and_next_round_advances():
    zone=ZoneInfo('Asia/Shanghai')
    start=datetime.now(zone).replace(second=0,microsecond=0)
    cfg=windows.normalize({'start_local':start.replace(tzinfo=None).isoformat(timespec='minutes'),
        'check_minutes':10,'duration_hours':24,'repeat_days':7},zone.key)
    sid=uuid.uuid4();identity={'source':'tmdb','media_type':'tv','media_id':236534,'season':1}
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',
                  (sid,'牧神记',Jsonb(identity),Jsonb({'start_episode':114,'window':cfg})))
        row=c.execute('SELECT * FROM subscriptions WHERE id=%s',(sid,)).fetchone()
    windows.tick(row,start-timedelta(seconds=1))
    with db.tx() as c:assert not c.execute('SELECT 1 FROM jobs').fetchone()
    windows.tick(row,start+timedelta(minutes=1))
    windows.tick(row,start+timedelta(minutes=11))
    with db.tx() as c:
        job,=c.execute('SELECT * FROM jobs').fetchall()
        assert job['identity']['episode']==114 and job['policy']['_follow_poll_seconds']==600
        assert job['policy']['_follow_window_until']==(start+timedelta(hours=24)).timestamp()
    resource('/drive/114.mkv',identity|{'episode':114},mapped=True)
    workflow.transition(job,'completed',100)
    with db.tx() as c:
        stored=c.execute('SELECT * FROM subscriptions WHERE id=%s',(sid,)).fetchone()
        assert stored['window_state']['finished']=='imported'
        assert stored['next_run'].timestamp()==(start+timedelta(days=7)).timestamp()
    windows.tick(row,start+timedelta(minutes=20))
    with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==1
    windows.tick(row,start+timedelta(days=7,minutes=1))
    with db.tx() as c:
        assert [x['identity']['episode'] for x in c.execute('SELECT identity FROM jobs ORDER BY created_at').fetchall()]==[114,115]


def test_expired_window_blocks_new_search_but_keeps_started_transfer():
    sid=uuid.uuid4();identity={'source':'tmdb','media_type':'tv','media_id':236534,'season':1,'episode':114}
    job=workflow.create_job('牧神记',identity,{'_subscription_id':str(sid),'_follow_window_until':1})
    assert workflow.claim('outside') is None
    with db.tx() as c:
        c.execute('UPDATE jobs SET context=context||%s WHERE id=%s',(Jsonb({'dian_feed_id':str(uuid.uuid4())}),job['id']))
    assert workflow.claim('continued')['id']==job['id']


@pytest.mark.parametrize('hours',[25,48,336,None])
def test_long_and_unbounded_windows_keep_the_selected_deadline(hours):
    start=datetime(2026,12,27,3,tzinfo=timezone.utc)
    cfg=windows.normalize({'start_local':'2026-12-27T11:00','check_minutes':10,
                           'duration_hours':hours,'repeat_days':14,'episode_count':3},'Asia/Shanghai')
    state={'starts_at':int(start.timestamp())}
    first=windows.round_at(cfg,start,state)
    assert first['open'] and cfg['episode_count']==3
    if hours is None:
        assert first['ends_at'] is None
        later=windows.round_at(cfg,start+timedelta(days=17),state)
        assert later['open'] and later['starts_at']==first['starts_at']
        assert later['next_start']==(start+timedelta(days=28)).timestamp()
    else:
        assert first['ends_at']==(start+timedelta(hours=hours)).timestamp()


def test_multi_episode_round_waits_for_every_mapping_even_across_anchor():
    sid=uuid.uuid4()
    start=datetime(2026,12,27,3,tzinfo=timezone.utc)
    ident={'source':'tmdb','media_type':'tv','media_id':236534,'season':1}
    cfg=windows.normalize({'start_local':'2026-12-27T11:00','check_minutes':10,
                           'duration_hours':None,'repeat_days':7,'episode_count':3},'Asia/Shanghai')
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true)',
                  (sid,'牧神记',Jsonb(ident),Jsonb({'start_episode':114,'window':cfg})))
        row=c.execute('SELECT * FROM subscriptions WHERE id=%s',(sid,)).fetchone()
    windows.tick(row,start)
    with db.tx() as c:
        jobs={j['identity']['episode']:j for j in c.execute('SELECT * FROM jobs').fetchall()}
        assert set(jobs)=={114,115,116} and all(j['policy']['_follow_window_until'] is None for j in jobs.values())
    # Even an Emby job reported as completed cannot stand in for a verified mapping.
    with db.tx() as c:c.execute("UPDATE jobs SET state='completed' WHERE id=%s",(jobs[115]['id'],))
    for episode in (116,114):
        resource(f'/drive/{episode}.mkv',ident|{'episode':episode},mapped=True)
        with db.tx() as c:windows.completed(c,jobs[episode],start+timedelta(hours=1))
    late=start+timedelta(days=8)
    windows.tick(row,late)
    with db.tx() as c:
        live=c.execute('SELECT window_state FROM subscriptions WHERE id=%s',(sid,)).fetchone()['window_state']
        assert 'finished' not in live and live['starts_at']==start.timestamp()
        assert [item['status'] for item in live['targets']]==['imported','pending','imported']
        assert c.execute('SELECT count(*) AS n FROM jobs').fetchone()['n']==3
    resource('/drive/115.mkv',ident|{'episode':115},mapped=True)
    with db.tx() as c:
        windows.completed(c,jobs[115],late)
        live=c.execute('SELECT window_state,next_run FROM subscriptions WHERE id=%s',(sid,)).fetchone()
        assert live['window_state']['finished']=='imported'
        assert live['next_run']==start+timedelta(days=14)
    windows.tick(row,start+timedelta(days=14))
    with db.tx() as c:
        assert {item['identity']['episode'] for item in c.execute('SELECT identity FROM jobs').fetchall()}==set(range(114,120))


def test_unbounded_search_still_respects_pause_and_archiving():
    sid=uuid.uuid4()
    identity={'source':'tmdb','media_type':'tv','media_id':236534,'season':1,'episode':114}
    job=workflow.create_job('牧神记',identity,{'_subscription_id':str(sid),'_follow_window_until':None})
    with db.tx() as c:
        c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,false)',
                  (sid,'牧神记',Jsonb(identity),Jsonb({})))
    assert workflow.claim('paused') is None
    with db.tx() as c:c.execute('UPDATE subscriptions SET enabled=true WHERE id=%s',(sid,))
    assert workflow.claim('running')['id']==job['id']
