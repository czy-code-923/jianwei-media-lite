"""Subscription defaults are independent of approved media request dispatch."""
from typing import Literal
from fastapi import Depends
from pydantic import BaseModel
from psycopg.types.json import Jsonb
from . import db

Quality=Literal['highest','4320p','2160p','1440p','1080p','720p','576p','480p','any']


def policy(conn=None):
    if conn is None:return {'mode':'auto','quality':'highest'}|db.setting('subscription_dispatch',{})
    row=conn.execute("SELECT value FROM settings WHERE key='subscription_dispatch'").fetchone()
    return {'mode':'auto','quality':'highest'}|(row['value'] if row else {})

def mode(value):return value.get('execution_mode') or policy()['mode']


def in_scope(subscription,identity):
    from . import media
    parent=subscription['identity'];rules=subscription['policy']
    if any(str(parent.get(key))!=str(identity.get(key)) for key in ('source','media_id')):return False
    season=int(identity.get('season') or 0)
    if not season or not media.season_in_scope(parent,season):return False
    first=int(identity.get('episode') or identity.get('episode_start') or 0)
    last=int(identity.get('episode') or identity.get('episode_end') or 0)
    if rules.get('subscription_mode')=='collection':
        low=int(parent.get('episode_start') or 0);high=int(parent.get('episode_end') or 0)
        return 0<low<=first<=last<=high
    return bool(identity.get('episode') and first>=int(rules.get('start_episode',1)))


def pending(job):
    ctx=job['context']
    return (not any(ctx.get(key) for key in ('dian_feed_id','torrent_hash','downloader_seen','files','manual_files','manual_attached'))
            and not ctx.get('execution_confirmed') and not job['policy'].get('_request_origin'))


def reconcile(c,sid=None,include_disabled=False):
    """Apply live dispatch modes to unstarted jobs of active subscriptions only."""
    default=policy(c)['mode']
    rows=c.execute("""SELECT j.*,s.identity AS sub_identity,s.policy AS sub_policy FROM jobs j
        JOIN subscriptions s ON j.policy->>'_subscription_id'=s.id::text
        WHERE (s.enabled OR %s) AND s.archived_at IS NULL AND (%s::uuid IS NULL OR s.id=%s)
        AND j.archived_at IS NULL AND NOT j.cancel_requested AND (j.lease_until IS NULL OR j.lease_until<now())
        AND (j.state='searching' OR j.state='blocked' AND j.context->>'dispatch_hold'='true')
        AND NOT EXISTS(SELECT 1 FROM requests r WHERE r.job_id=j.id AND r.status IN ('accepted','downloading'))
        FOR UPDATE OF j SKIP LOCKED""",(include_disabled,sid,sid)).fetchall()
    result={'updated':0,'released':0,'excluded':0}
    for job in rows:
        if not pending(job):continue
        ctx=dict(job['context']);rules=job['sub_policy']
        matches=in_scope({'identity':job['sub_identity'],'policy':rules},job['identity'])
        desired=rules.get('execution_mode') or default
        state=job['state'];previous=job['policy'].get('execution_mode')
        if not matches:
            if ctx.get('subscription_scope_excluded'):continue
            ctx.update(subscription_scope_excluded=True,dispatch_hold=True,_resume_state='searching')
            ctx.pop('manual_run',None)
            state='blocked';result['excluded']+=1
        else:
            excluded=ctx.pop('subscription_scope_excluded',False)
            if state=='blocked' and desired=='auto':
                if not (excluded or ctx.get('candidate_confirmation')):continue
                for key in ('dispatch_hold','candidate_confirmation','selected_candidate','candidate','manual_run','subscription_check_only'):
                    ctx.pop(key,None)
                state='searching';result['released']+=1
            elif excluded and not ctx.get('candidate_confirmation'):
                ctx.pop('dispatch_hold',None);state='searching'
            elif not excluded and desired==previous:continue
            result['updated']+=1
        c.execute("""UPDATE jobs SET policy=policy||%s,context=%s,state=%s,
            next_run=CASE WHEN %s THEN now() ELSE next_run END,
            last_error=CASE WHEN %s THEN '' ELSE last_error END,
            attempt=CASE WHEN %s THEN 0 ELSE attempt END,updated_at=now()
            WHERE id=%s""",(Jsonb({'execution_mode':desired if matches else previous or 'manual'}),Jsonb(ctx),state,matches,matches,matches,job['id']))
    return result


def current_for_job(c,job):
    """Recheck an unstarted, leased job immediately before dispatch."""
    sid=job['policy'].get('_subscription_id')
    if not sid or not pending(job):return None
    if c.execute("SELECT 1 FROM requests WHERE job_id=%s AND status IN ('accepted','downloading')",(job['id'],)).fetchone():return None
    sub=c.execute('SELECT * FROM subscriptions WHERE id::text=%s',(sid,)).fetchone()
    if not sub:return None
    if sub['archived_at'] or not in_scope(sub,job['identity']):return 'excluded'
    return sub['policy'].get('execution_mode') or policy(c)['mode']

class Policy(BaseModel):
    mode:Literal['auto','manual']='auto'
    quality:Quality|None=None

def install(app,admin):
    @app.get('/api/subscriptions/dispatch-policy',dependencies=[Depends(admin)])
    def get():return policy()
    @app.put('/api/subscriptions/dispatch-policy',dependencies=[Depends(admin)])
    def save(body:Policy):
        with db.tx() as c:
            value=policy(c)|body.model_dump(exclude_none=True)
            c.execute("INSERT INTO settings(key,value) VALUES('subscription_dispatch',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(Jsonb(value),))
            changed=reconcile(c)
            db.audit('subscription_dispatch','已保存追新执行策略并核对当前范围内尚未开始的任务',details=changed,conn=c)
        return {'ok':True,**changed,'message':f"已保存。已更新 {changed['updated']} 项未执行任务，放行 {changed['released']} 项，已保护 {changed['excluded']} 项旧范围任务。"}
