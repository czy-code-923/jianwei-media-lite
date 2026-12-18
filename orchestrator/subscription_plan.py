"""Explicit subscription edits may refill old gaps; polling never cancels intent."""
from psycopg.types.json import Jsonb
from . import media

SELECTION_KEYS=('start_episode','subscription_mode','collection_only','quality','upgrade_quality','source_mode','site_ids')

def edit_policy(old,identity,policy):
    value=dict(policy);refill=bool(value.pop('refill_cancelled',False))
    before=(old or {}).get('policy',{})
    changed=not old or old.get('archived_at') or old['identity']!=identity or any(before.get(k)!=value.get(k) for k in SELECTION_KEYS)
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
    c.execute("""INSERT INTO subscriptions(id,title,identity,policy,enabled,interval_seconds,manual_requested) VALUES(%s,%s,%s,%s,%s,%s,%s)
       ON CONFLICT(id) DO UPDATE SET title=excluded.title,identity=excluded.identity,policy=excluded.policy,enabled=excluded.enabled,
       interval_seconds=excluded.interval_seconds,manual_requested=excluded.manual_requested,next_run=now(),archived_at=NULL,last_error='',
       last_checked=CASE WHEN subscriptions.archived_at IS NULL THEN subscriptions.last_checked ELSE NULL END,
       revision=subscriptions.revision+1""",(sid,title,Jsonb(identity),Jsonb(policy),enabled,when,enabled))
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
