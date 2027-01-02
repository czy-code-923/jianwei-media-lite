"""Correlate a range with the exact job generations it scheduled or reused."""
from datetime import datetime,timezone
import uuid

def linked(context):
    refs=context.get('range_children')
    if not isinstance(refs,dict):return []
    return [uuid.UUID(k) for k in refs]

def stage(row):
    if row['cancel_requested'] or row['archived_at'] or row['state'] in ('cancelled','failed','blocked'):return 'attention'
    if row['state']=='completed':return 'checking'
    if row['state']!='searching' or row['transfer']:return 'intake'
    if row['budget']:return 'budget'
    if row['empty']:return 'waiting_source'
    if row['active']:return 'searching'
    if row['source_wait']:
        error=row['last_error']
        if '登录已失效' in error or '需要站点验证' in error:return 'login'
        if any(x in error for x in ('页面读取未完成','页面响应超时','未加载','加载超时','浏览器读取失败','网页采集暂未完成')):return 'page'
        return 'deferred'
    return 'searching'

def present(c,items):
    # One query for the current page. Expose only counts, episode numbers and
    # retry times. A shared child may also belong to another household member.
    groups=[]
    for item in items:
        refs=item.pop('_children',None)
        if (isinstance(refs,dict) and refs and item.get('range_status') and item.get('state')=='searching'
                and item.get('status','accepted') in ('accepted','downloading')):
            groups.append((item,refs))
    if not groups:return
    ids=list({uuid.UUID(ref) for _,refs in groups for ref in refs})
    rows={str(r['id']):r for r in c.execute("""SELECT id,state,archived_at,cancel_requested,next_run,updated_at,
        identity->>'season' season,identity->>'episode' episode,lease_until>now() active,
        context->>'_waiting_sources'='true' AS empty,context->>'source_wait'='true' AS source_wait,
        context ? 'dian_feed_id' AS transfer,context->'retry_schedule'->>'kind' IN ('daily_budget','daily_rollover') AS budget,
        left(last_error,180) last_error FROM jobs WHERE id=ANY(%s)""",(ids,)).fetchall()}
    now=datetime.now(timezone.utc)
    for item,refs in groups:
        base=item['range_status']
        state={'verified':base['verified'],'total':base['total'],'attention':0,'waiting_source':0}
        samples=[];times=[]
        for key in sorted(refs,key=refs.get):
            row=rows.get(key)
            status=stage(row) if row else 'attention'
            state[status]=state.get(status,0)+1
            if not row:continue
            item['updated_at']=max(item['updated_at'],row['updated_at'])
            if status not in ('attention','checking') and not row['active']:times.append(row['next_run'])
            if len(samples)<16:
                samples.append({'season':int(row['season']),'episode':int(row['episode']),'stage':status})
        if 'next_review_at' in item and times and min(times)>now and not state.get('checking') and not state.get('searching'):
            item['next_review_at']=min(times)
        item['range_status']=state
        item['episodes']=samples

def retry(c,job):
    # Only wake uncommitted read-only searches. The source's cooldown and
    # shared per-season result apply even when an administrator clicks retry.
    ids=linked(job['context'])
    if not ids:return 0
    return c.execute("""UPDATE jobs SET next_run=now(),updated_at=now()
        WHERE id IN (SELECT id FROM jobs WHERE id=ANY(%s) AND state='searching'
          AND NOT cancel_requested AND archived_at IS NULL AND (lease_until IS NULL OR lease_until<now())
          AND next_run>now() AND (context->>'source_wait'='true' OR context->>'_waiting_sources'='true')
          AND NOT context ?| array['dispatch_hold','candidate','selected_candidate','execution_confirmed',
            'dian_feed_id','torrent_hash','downloader_seen','files','manual_files','daily_unlock_retry']
          AND NOT policy ? '_subscription_id' AND policy->>'_request_origin'='true'
          AND coalesce(context->'retry_schedule'->>'kind','') NOT IN ('daily_budget','daily_rollover')
          ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 24)""",(ids,)).rowcount

def cancel_unshared(c,job_id,refs):
    # A direct request, a subscription, or another live range retains its own
    # interest. Never undo transfers or discard an acquisition receipt.
    c.execute("""UPDATE jobs SET cancel_requested=true,next_run=now() WHERE id IN (
        SELECT j.id FROM jobs j WHERE j.state='searching' AND j.id=ANY(%s)
        AND j.policy->>'_request_origin'='true' AND NOT j.policy ? '_subscription_id'
        AND NOT j.context ?| array['search_result_id','execution_confirmed','dian_feed_id','torrent_hash','files','manual_files','downloader_seen']
        AND (j.lease_until IS NULL OR j.lease_until<now()) AND NOT j.cancel_requested
        AND NOT EXISTS(SELECT 1 FROM requests WHERE job_id=j.id AND status IN ('accepted','downloading'))
        AND NOT EXISTS(SELECT 1 FROM job_workset w JOIN jobs p ON p.id=w.id
          WHERE p.id<>%s AND NOT p.cancel_requested AND p.archived_at IS NULL
            AND p.context->'range_children' ? j.id::text)
        FOR UPDATE OF j SKIP LOCKED)""",([uuid.UUID(k) for k in refs],job_id))
