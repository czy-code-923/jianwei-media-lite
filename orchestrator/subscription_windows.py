"""Opt-in calendar windows with durable, verified intake targets."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from . import db, media, subscription_plan


def normalize(value, zone):
    if value is None:
        return None
    if not isinstance(value,dict):
        raise ValueError('请填写有效的追新时间窗口')
    try:
        raw=value['start_local']
        if not isinstance(raw,str) or 'T' not in raw:
            raise ValueError()
        start=datetime.fromisoformat(raw)
        if start.tzinfo is not None or not 2000<=start.year<=2100:
            raise ValueError()
        local=ZoneInfo(zone)
        if start.replace(tzinfo=local).astimezone(timezone.utc).astimezone(local).replace(tzinfo=None)!=start:
            raise ValueError()
    except (KeyError,TypeError,ValueError,ZoneInfoNotFoundError):
        raise ValueError('请选择有效的首次追新日期和时间') from None
    minutes=value.get('check_minutes')
    hours=value.get('duration_hours')
    days=value.get('repeat_days')
    count=value.get('episode_count',1)
    if any(type(x) is not int for x in (minutes,days,count)) or not 10<=minutes<=1440 or not 1<=days<=365 or not 1<=count<=12:
        raise ValueError('检查间隔支持 10–1440 分钟，循环支持 1–365 天，每轮支持 1–12 集')
    if 'duration_hours' not in value or hours is not None and (type(hours) is not int or not 1<=hours<=8760):
        raise ValueError('窗口可不限时，也可设为 1–8760 小时')
    if hours is not None and (minutes>hours*60 or hours>days*24):
        raise ValueError('检查间隔须在窗口内，窗口不能超过两轮之间的间隔')
    return {'start_local':start.isoformat(timespec='minutes'),'timezone':zone,'check_minutes':minutes,
            'duration_hours':hours,'repeat_days':days,'episode_count':count}


def round_at(cfg, now, state=None):
    zone=ZoneInfo(cfg['timezone'])
    first=datetime.fromisoformat(cfg['start_local']).replace(tzinfo=zone)
    day=now.astimezone(zone).date()
    repeat=timedelta(days=cfg['repeat_days'])
    period=max(0,(day-first.date()).days//cfg['repeat_days'])
    start=first+period*repeat
    stamp=now.timestamp()
    if period and stamp<start.timestamp():
        start-=repeat
    following=int((start+repeat).timestamp())
    opened=int(start.timestamp())
    hours=cfg['duration_hours']
    state=state or {}
    # An unbounded round keeps its original targets across later calendar dates.
    if hours is None and state.get('starts_at') and not state.get('finished'):
        opened=state['starts_at']
    closes=min(following,opened+hours*3600) if hours is not None else None
    finished_until=state.get('next_start',0) if state.get('finished') else 0
    return {'starts_at':opened,'ends_at':closes,'next_start':following,
            'open':opened<=stamp and (closes is None or stamp<closes) and stamp>=finished_until}


def next_check(cfg,state,now):
    current=round_at(cfg,now,state)
    stamp=int(now.timestamp())
    if stamp<current['starts_at']:
        return current['starts_at']
    if state.get('finished') and state.get('next_start',0)>stamp:
        return state['next_start']
    if not current['open'] or (state.get('starts_at')==current['starts_at'] and state.get('finished')):
        return current['next_start']
    following=stamp+cfg['check_minutes']*60
    return min(current['ends_at'],following) if current['ends_at'] is not None else following


def save_state(c,sid,state,next_run):
    c.execute("""UPDATE subscriptions SET window_state=%s,last_checked=now(),last_error='',lease_until=NULL,
        next_run=CASE WHEN manual_requested THEN now() ELSE to_timestamp(%s) END WHERE id=%s""",
        (Jsonb(state),next_run,sid))


def targets_for(c,row,quality):
    identity=row['identity']
    policy=row['policy']
    display=dict(row,policy=dict(policy))
    subscription_plan.annotate_progress(c,[display],quality,target_count=policy['window'].get('episode_count',1))
    if policy.get('subscription_mode')=='collection':
        return [identity] if display['follow_target'] else []
    targets=display.get('follow_targets') or ([display['follow_target']] if display['follow_target'] else [])
    return [media.season_identity(identity,item['season'])|{'episode':item['episode']} for item in targets]


def entries_of(state):
    if 'targets' in state:
        return state['targets']
    if state.get('target'):
        return [{'identity':state['target'],'job_id':state.get('job_id')}]
    return []


def has_verified_media(c,identity,rules):
    if identity.get('episode_start') and identity.get('episode_end'):
        display={'identity':identity,'policy':rules|{'subscription_mode':'collection'}}
        subscription_plan.annotate_progress(c,[display],rules['quality'])
        return display['follow_collection']['remaining']==0
    return subscription_plan.sufficient(subscription_plan.mapped_versions(c,identity),rules)


def refresh_targets(c,row,entries,rules, *, schedule_jobs):
    from . import workflow
    for entry in entries:
        identity=entry['identity']
        if has_verified_media(c,identity,rules):
            entry['status']='imported'
            continue
        last=c.execute('SELECT * FROM jobs WHERE asset_key=%s ORDER BY generation DESC LIMIT 1',(media.asset_key(identity),)).fetchone()
        if last and (last['state']=='cancelled' or last['cancel_requested']) and subscription_plan.cancelled_is_current(last,row):
            entry.update(status='cancelled',job_id=str(last['id']))
            continue
        entry['status']='pending'
        if not schedule_jobs:
            continue
        if last and last['state']=='failed' and entry.get('job_id')==str(last['id']):
            continue
        if last and last['state']=='completed' and subscription_plan.completed_is_current(last,row):
            # A completed task alone cannot end a round when the mapped file is absent.
            entry['job_id']=str(last['id'])
            continue
        policy=dict(rules)
        if rules.get('upgrade_quality') and subscription_plan.mapped_versions(c,identity):
            policy['upgrade']=True
        job=workflow.create_job(row['title'],identity,policy,conn=c,recheck_completed=bool(last and last['state']=='completed'))
        entry['job_id']=str(job['id'])
        if job['policy'].get('_subscription_id')==str(row['id']):
            timing=Jsonb({key:policy[key] for key in ('_follow_window_until','_follow_poll_seconds')})
            c.execute("""UPDATE jobs SET policy=policy||%s,
                next_run=CASE WHEN state='searching' THEN least(next_run,now()) ELSE next_run END
                WHERE id=%s AND state IN ('searching','blocked') AND NOT (policy @> %s)
                AND (lease_until IS NULL OR lease_until<now())""",(timing,job['id'],timing))


def finish_round(state,entries,following):
    if all(entry['status'] in ('imported','cancelled') for entry in entries):
        state['finished']='imported' if all(entry['status']=='imported' for entry in entries) else 'cancelled'
        state['next_start']=following


def tick(claimed,now=None):
    from . import subscription_dispatch
    now=now or datetime.now(timezone.utc)
    with db.tx() as c:
        row=c.execute('SELECT * FROM subscriptions WHERE id=%s FOR UPDATE',(claimed['id'],)).fetchone()
        if not row or row['revision']!=claimed['revision'] or not row['enabled'] or row['archived_at']:
            c.execute('UPDATE subscriptions SET lease_until=NULL WHERE id=%s',(claimed['id'],))
            return
        cfg=row['policy']['window']
        state=row['window_state']
        current=round_at(cfg,now,state)
        if not current['open'] or (state.get('starts_at')==current['starts_at'] and state.get('finished')):
            save_state(c,row['id'],state,next_check(cfg,state,now))
            return
        default=subscription_dispatch.policy(c)
        rules={k:v for k,v in row['policy'].items() if k not in ('window','_follow_plan')}
        rules.update(_subscription_id=str(row['id']),execution_mode=rules.get('execution_mode') or default['mode'],
                     quality=rules.get('quality') or default['quality'],_prefer_large_release=True,
                     _follow_window_until=current['ends_at'],_follow_poll_seconds=cfg['check_minutes']*60)
        entries=entries_of(state) if state.get('starts_at')==current['starts_at'] else []
        if not entries:
            entries=[{'identity':target} for target in targets_for(c,row,default['quality'])]
        state={'starts_at':current['starts_at'],'next_start':current['next_start'],'targets':entries}
        refresh_targets(c,row,entries,rules,schedule_jobs=True)
        finish_round(state,entries,current['next_start'])
        save_state(c,row['id'],state,next_check(cfg,state,now))


def completed(c,job,now=None):
    from . import subscription_dispatch
    sub=job['policy'].get('_subscription_id')
    if not sub:
        return
    row=c.execute("SELECT * FROM subscriptions WHERE id::text=%s AND archived_at IS NULL AND policy ? 'window' FOR UPDATE",(sub,)).fetchone()
    if not row:
        return
    state=row['window_state']
    entries=entries_of(state)
    if state.get('finished') or not any(entry.get('job_id')==str(job['id']) for entry in entries):
        return
    now=now or datetime.now(timezone.utc)
    rules=row['policy']|{'quality':row['policy'].get('quality') or subscription_dispatch.policy(c)['quality']}
    refresh_targets(c,row,entries,rules,schedule_jobs=False)
    state['targets']=entries
    following=round_at(row['policy']['window'],now)['next_start']
    finish_round(state,entries,following)
    c.execute("""UPDATE subscriptions SET window_state=%s,
        next_run=CASE WHEN %s AND NOT manual_requested THEN to_timestamp(%s) ELSE next_run END WHERE id=%s""",
        (Jsonb(state),bool(state.get('finished')),following,row['id']))


def check_dispatch(c,job):
    """Recheck persisted window settings before irreversible intake."""
    from .adapters import Deferred
    current=c.execute("""SELECT j.policy ? '_follow_window_until' AS scheduled,j.policy->>'_follow_window_until' AS ends,
        s.enabled,s.archived_at,extract(epoch FROM now()) AS now
        FROM jobs j LEFT JOIN subscriptions s ON s.id::text=j.policy->>'_subscription_id' WHERE j.id=%s""",(job['id'],)).fetchone()
    if current and current['scheduled'] and (not current['enabled'] or current['archived_at']
            or current['ends'] is not None and int(current['ends'])<=current['now']):
        raise Deferred('已到追新窗口结束时间，下一轮继续检索',retry_after=60)
