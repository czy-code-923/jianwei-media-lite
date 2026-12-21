"""Opt-in calendar windows for one verified intake per subscription round."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from . import db, media, subscription_plan


def normalize(value, zone):
    if value is None:return None
    if not isinstance(value,dict):raise ValueError('请填写有效的追新时间窗口')
    try:
        raw=value['start_local']
        if not isinstance(raw,str) or 'T' not in raw:raise ValueError()
        start=datetime.fromisoformat(raw)
        if start.tzinfo is not None or not 2000<=start.year<=2100:raise ValueError()
        local=ZoneInfo(zone)
        if start.replace(tzinfo=local).astimezone(timezone.utc).astimezone(local).replace(tzinfo=None)!=start:
            raise ValueError()
    except (KeyError,TypeError,ValueError,ZoneInfoNotFoundError):
        raise ValueError('请选择有效的首次追新日期和时间') from None
    minutes=value.get('check_minutes');hours=value.get('duration_hours');days=value.get('repeat_days')
    if any(type(x) is not int for x in (minutes,hours,days)) or not 10<=minutes<=1440 or not 1<=hours<=168 or not 1<=days<=365:
        raise ValueError('检查间隔支持 10–1440 分钟，窗口支持 1–168 小时，循环支持 1–365 天')
    if minutes>hours*60 or hours>days*24:raise ValueError('检查间隔须在窗口内，窗口不能超过两轮之间的间隔')
    return {'start_local':start.isoformat(timespec='minutes'),'timezone':zone,'check_minutes':minutes,
            'duration_hours':hours,'repeat_days':days}


def round_at(cfg, now):
    zone=ZoneInfo(cfg['timezone'])
    first=datetime.fromisoformat(cfg['start_local']).replace(tzinfo=zone)
    day=now.astimezone(zone).date()
    period=max(0,(day-first.date()).days//cfg['repeat_days'])
    start=first+timedelta(days=period*cfg['repeat_days'])
    if period and now.timestamp()<start.timestamp():start-=timedelta(days=cfg['repeat_days'])
    next_start=start+timedelta(days=cfg['repeat_days'])
    opened=start.timestamp();following=next_start.timestamp()
    closes=min(following,opened+cfg['duration_hours']*3600)
    return {'starts_at':int(opened),'ends_at':int(closes),'next_start':int(following),
            'open':opened<=now.timestamp()<closes}


def next_check(cfg,state,now):
    current=round_at(cfg,now);stamp=int(now.timestamp())
    if stamp<current['starts_at']:return current['starts_at']
    if not current['open'] or (state.get('starts_at')==current['starts_at'] and state.get('finished')):
        return current['next_start']
    return min(current['ends_at'],stamp+cfg['check_minutes']*60)


def save_state(c,sid,state,next_run):
    c.execute("""UPDATE subscriptions SET window_state=%s,last_checked=now(),last_error='',lease_until=NULL,
        next_run=CASE WHEN manual_requested THEN now() ELSE to_timestamp(%s) END WHERE id=%s""",
        (Jsonb(state),next_run,sid))


def tick(claimed,now=None):
    from . import subscription_dispatch,workflow
    now=now or datetime.now(timezone.utc)
    with db.tx() as c:
        row=c.execute('SELECT * FROM subscriptions WHERE id=%s FOR UPDATE',(claimed['id'],)).fetchone()
        if not row or row['revision']!=claimed['revision'] or not row['enabled'] or row['archived_at']:
            c.execute('UPDATE subscriptions SET lease_until=NULL WHERE id=%s',(claimed['id'],))
            return
        cfg=row['policy']['window'];state=row['window_state'];current=round_at(cfg,now)
        if not current['open'] or (state.get('starts_at')==current['starts_at'] and state.get('finished')):
            save_state(c,row['id'],state,next_check(cfg,state,now));return
        default=subscription_dispatch.policy(c)
        rules={k:v for k,v in row['policy'].items() if k not in ('window','_follow_plan')}
        rules.update(_subscription_id=str(row['id']),execution_mode=rules.get('execution_mode') or default['mode'],
                     quality=rules.get('quality') or default['quality'],_prefer_large_release=True,
                     _follow_window_until=current['ends_at'],_follow_poll_seconds=cfg['check_minutes']*60)
        if state.get('starts_at')!=current['starts_at'] or not state.get('target'):
            display=dict(row,policy=dict(row['policy']))
            subscription_plan.annotate_progress(c,[display],default['quality'])
            target=display['follow_target']
            identity=row['identity']
            if rules.get('subscription_mode')=='collection':ident=identity if target else None
            else:ident=media.season_identity(identity,target['season'])|{'episode':target['episode']} if target else None
            state={'starts_at':current['starts_at'],'next_start':current['next_start'],'target':ident}
        else:ident=state['target']
        if ident is None or subscription_plan.sufficient(subscription_plan.mapped_versions(c,ident),rules):
            state['finished']='imported';save_state(c,row['id'],state,current['next_start']);return
        if state.get('job_id'):
            job=c.execute('SELECT state FROM jobs WHERE id=%s',(state['job_id'],)).fetchone()
            if job and job['state'] in ('completed','cancelled'):
                state['finished']='imported' if job['state']=='completed' else 'cancelled'
                save_state(c,row['id'],state,current['next_start']);return
            save_state(c,row['id'],state,next_check(cfg,state,now));return
        old=c.execute('SELECT * FROM jobs WHERE asset_key=%s ORDER BY generation DESC LIMIT 1',(media.asset_key(ident),)).fetchone()
        if old and old['state']=='cancelled' and subscription_plan.cancelled_is_current(old,row):
            state['finished']='cancelled';save_state(c,row['id'],state,current['next_start']);return
        if old and old['state']=='completed' and subscription_plan.completed_is_current(old,row):
            state['finished']='imported';save_state(c,row['id'],state,current['next_start']);return
        job=workflow.create_job(row['title'],ident,rules,conn=c,recheck_completed=bool(old and old['state']=='completed'))
        if job['policy'].get('_subscription_id')==str(row['id']):
            c.execute("""UPDATE jobs SET policy=policy||%s,next_run=CASE WHEN state='searching' THEN least(next_run,now()) ELSE next_run END
                WHERE id=%s AND state IN ('searching','blocked') AND policy->>'_follow_window_until' IS DISTINCT FROM %s
                AND (lease_until IS NULL OR lease_until<now())""",
                (Jsonb({k:rules[k] for k in ('_follow_window_until','_follow_poll_seconds')}),job['id'],str(current['ends_at'])))
        state['job_id']=str(job['id'])
        save_state(c,row['id'],state,next_check(cfg,state,now))


def completed(c,job):
    sub=job['policy'].get('_subscription_id')
    if not sub:return
    c.execute("""UPDATE subscriptions SET window_state=window_state||'{"finished":"imported"}',
        next_run=CASE WHEN manual_requested THEN now() ELSE to_timestamp((window_state->>'next_start')::double precision) END
        WHERE id::text=%s AND archived_at IS NULL AND policy ? 'window' AND window_state->>'job_id'=%s""",
        (sub,str(job['id'])))


def check_dispatch(c,job):
    """Recheck against the persisted rules before starting irreversible intake."""
    from .adapters import Deferred
    current=c.execute("""SELECT j.policy->>'_follow_window_until' AS ends,s.enabled,s.archived_at,
        extract(epoch FROM now()) AS now FROM jobs j LEFT JOIN subscriptions s ON s.id::text=j.policy->>'_subscription_id'
        WHERE j.id=%s""",(job['id'],)).fetchone()
    if current and current['ends'] and (not current['enabled'] or current['archived_at'] or int(current['ends'])<=current['now']):
        raise Deferred('已到追新窗口结束时间，下一轮继续检索',retry_after=60)
