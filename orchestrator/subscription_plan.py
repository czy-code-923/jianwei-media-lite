"""Explicit subscription edits may refill old gaps; polling never cancels intent."""
from datetime import datetime, timezone

from psycopg.types.json import Jsonb
from . import media

SELECTION_KEYS=('start_episode','subscription_mode','collection_only','quality','upgrade_quality','source_mode','site_ids')
RESUMABLE_CANCELLED="""state='cancelled' AND policy ? '_subscription_id' AND identity ? 'episode'
    AND NOT (policy ? '_request_origin') AND NOT (context ?| array['dian_feed_id','torrent_hash','downloader_seen','files','manual_files'])"""


def can_resume_cancelled(c,job_id):
    return c.execute(f"""SELECT 1 FROM jobs WHERE id=%s AND ({RESUMABLE_CANCELLED})
        AND NOT EXISTS(SELECT 1 FROM jobs newer WHERE newer.asset_key=jobs.asset_key AND newer.generation>jobs.generation)""",
        (job_id,)).fetchone() is not None

def edit_policy(old,identity,policy):
    value=dict(policy);refill=bool(value.pop('refill_cancelled',False))
    before=(old or {}).get('policy',{})
    changed=not old or old.get('archived_at') or old['identity']!=identity or any(before.get(k)!=value.get(k) for k in SELECTION_KEYS)
    value.pop('_follow_plan',None)
    if not changed and '_follow_plan' in before:value['_follow_plan']=before['_follow_plan']
    value['_selection_revision']=int(before.get('_selection_revision',0))+(1 if changed or refill else 0)
    return value

def save(c,sid,title,identity,policy,enabled,interval=None):
    """Reuse the exact active or archived scope across both subscription forms."""
    season=int(identity.get('season') or 0)
    collection=policy.get('subscription_mode')=='collection'
    low=int(identity.get('episode_start') or 0) if collection else 0
    high=int(identity.get('episode_end') or 0) if collection else 0
    key='subscription:'+':'.join(map(str,(identity['source'],identity['media_id'],season,low,high)))
    c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(key,))
    old=c.execute('SELECT * FROM subscriptions WHERE id=%s FOR UPDATE',(sid,)).fetchone()
    matching=c.execute("""SELECT * FROM subscriptions WHERE id<>%s AND identity->>'source'=%s
      AND identity->>'media_id'=%s AND identity->>'media_type' IN ('tv','series') AND coalesce(identity->>'season','0')=%s
      AND coalesce(policy->>'subscription_mode','episodes')=%s
      AND (NOT %s OR (identity->>'episode_start'=%s AND identity->>'episode_end'=%s))
      ORDER BY archived_at DESC NULLS FIRST,created_at DESC LIMIT 1 FOR UPDATE""",
      (sid,identity['source'],str(identity['media_id']),str(season),'collection' if collection else 'episodes',collection,str(low),str(high))).fetchone()
    if matching and not matching['archived_at']:
        if old and not old['archived_at']:raise ValueError('已有同一范围的追新，请从现有订阅修改')
        if interval is None and not matching['enabled']:
            c.execute('UPDATE subscriptions SET enabled=true,manual_requested=true,next_run=now(),revision=revision+1 WHERE id=%s',(matching['id'],))
        return matching['id'],'existing'
    if not old and matching:
        old=matching;sid=old['id']
    elif old and not old['archived_at'] and interval is None:
        c.execute('UPDATE subscriptions SET enabled=true,manual_requested=true,next_run=now(),revision=revision+1 WHERE id=%s',(old['id'],))
        return sid,'existing'
    state='restored' if old and old['archived_at'] else 'updated' if old else 'created'
    policy=edit_policy(old,identity,policy)
    when=interval or (old or {}).get('interval_seconds') or 21600
    cfg=policy.get('window');prior=(old or {}).get('policy',{}).get('window')
    reset=cfg!=prior or bool(cfg and old and (old['archived_at'] or policy['_selection_revision']!=old['policy'].get('_selection_revision')))
    now=datetime.now(timezone.utc);at=now.timestamp()
    if cfg:
        from .subscription_windows import round_at,next_check
        current=round_at(cfg,now)
        if not current['open'] or ((old or {}).get('window_state',{}).get('finished') and not reset):
            at=next_check(cfg,{} if reset else old['window_state'],now)
    c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled,interval_seconds,manual_requested,next_run)
       VALUES(%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s))
       ON CONFLICT(id) DO UPDATE SET title=excluded.title,identity=excluded.identity,policy=excluded.policy,enabled=excluded.enabled,
       interval_seconds=excluded.interval_seconds,manual_requested=excluded.manual_requested,next_run=excluded.next_run,archived_at=NULL,last_error='',
       window_state=CASE WHEN %s THEN '{}'::jsonb ELSE subscriptions.window_state END,
       last_checked=CASE WHEN subscriptions.archived_at IS NULL THEN subscriptions.last_checked ELSE NULL END,
       revision=subscriptions.revision+1""",(sid,title,Jsonb(identity),Jsonb(policy),enabled,when,enabled and not cfg,at,reset))
    if old and reset:
        patch={'_follow_window_until':int(now.timestamp())} if cfg else {}
        c.execute("""UPDATE jobs SET policy=(policy-'_follow_window_until'-'_follow_poll_seconds')||%s
            WHERE policy->>'_subscription_id'=%s AND state='searching' AND NOT cancel_requested""",
            (Jsonb(patch),str(sid)))
    return sid,state

def cancelled_is_current(last,subscription):
    revision=int(subscription['policy'].get('_selection_revision',0))
    if not revision:return True  # Unedited legacy cancellations remain respected.
    previous=last['policy']
    return previous.get('_subscription_id')==str(subscription['id']) and int(previous.get('_selection_revision',0))>=revision

def completed_is_current(last,subscription):
    revision=int(subscription['policy'].get('_selection_revision',0))
    if not revision:return True
    previous=last['policy']
    return previous.get('_subscription_id')==str(subscription['id']) and int(previous.get('_selection_revision',0))>=revision

def mapped_versions(c,identity):
    return c.execute("SELECT r.* FROM resources r LEFT JOIN connectors a ON a.id=r.connector_id WHERE r.asset_key=%s AND r.available AND r.retired_at IS NULL AND (r.expires_at IS NULL OR r.expires_at>now()) AND r.verified_at IS NOT NULL AND r.emby_item_id<>'' AND (r.connector_id IS NULL OR a.enabled)", (media.asset_key(identity),)).fetchall()

def sufficient(rows,policy):
    return bool(rows) and (not policy.get('upgrade_quality') or max(media.resolution_rank(r['labels'].get('resolution','unknown')) for r in rows)>=media.resolution_rank(policy.get('quality','2160p')))


def annotate_progress(c,subscriptions,default_quality):
    """Read the live library once per page and find the first unresolved episode."""
    if not subscriptions:return
    keys={(x['identity']['source'],str(x['identity']['media_id'])) for x in subscriptions}
    rows=c.execute("""SELECT r.identity,r.labels FROM resources r
        JOIN jsonb_to_recordset(%s) AS w(provider text,media_id text)
          ON r.identity->>'source'=w.provider AND r.identity->>'media_id'=w.media_id
        LEFT JOIN connectors a ON a.id=r.connector_id
        WHERE r.identity->>'media_type' IN ('tv','series') AND r.available AND r.retired_at IS NULL
          AND (r.expires_at IS NULL OR r.expires_at>now()) AND r.verified_at IS NOT NULL
          AND r.emby_item_id<>'' AND (r.connector_id IS NULL OR a.enabled)""",
        (Jsonb([{'provider':provider,'media_id':number} for provider,number in keys]),)).fetchall()
    mapped={}
    for row in rows:
        identity=row['identity']
        season,episode=(str(identity.get(key,'')) for key in ('season','episode'))
        if not (season.isdecimal() and episode.isdecimal()):continue
        series=(identity['source'],str(identity['media_id']))
        mapped.setdefault(series,{}).setdefault((int(season),int(episode)),[]).append(row)
    for subscription in subscriptions:
        identity=subscription['identity'];policy=subscription['policy']
        season=int(identity.get('season') or 0);start=int(policy.get('start_episode',1))
        collection=policy.get('subscription_mode')=='collection'
        low=int(identity.get('episode_start') or start);high=int(identity.get('episode_end') or low)
        versions=mapped.get((identity['source'],str(identity['media_id'])),{})
        scoped={pair for pair in versions if media.season_in_scope(identity,pair[0])
                and (low<=pair[1]<=high if collection else pair[1]>=start)}
        wanted=policy|{'quality':policy.get('quality') or default_quality}
        done={pair for pair in scoped if sufficient(versions[pair],wanted)}
        if collection:
            plan=[(season,n) for n in range(low,high+1)]
        else:
            plan=sorted({(s,n) for s,n in policy.get('_follow_plan',[])
                         if media.season_in_scope(identity,s) and n>=start})
            if not plan:
                current=season or min((s for s,_ in scoped),default=int(identity.get('season_start') or 1))
                last=max((n for s,n in scoped if s==current),default=start-1)
                plan=[(current,n) for n in range(start,last+1)]
        target=next((pair for pair in plan if pair not in done),None)
        if target is None and not collection:
            current,episode=plan[-1] if plan else (season or int(identity.get('season_start') or 1),start-1)
            number=episode+1
            while (current,number) in done:number+=1
            target=(current,number)
        subscription['follow_target']={'season':target[0],'episode':target[1]} if target else None
        if collection:subscription['follow_collection']={'season':season,'start':low,'end':high,'remaining':len(set(plan)-done)}
        if '_follow_plan' in policy:subscription['policy']={k:v for k,v in policy.items() if k!='_follow_plan'}
