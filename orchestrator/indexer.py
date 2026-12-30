import hashlib
import json
import posixpath
import re
import random
import uuid
from pathlib import Path
from psycopg.types.json import Jsonb
from . import config, db, media, workflow
from .adapters import OpenList

def infer_identity(path):
    from . import naming
    parsed=naming.parse(path)
    if parsed.get('manual_reason') or not parsed.get('media_id'):return None
    identity={k:parsed[k] for k in ('source','media_id','media_type')}
    if parsed['media_type']=='tv':
        if not parsed.get('season') or not parsed.get('episode'):return None
        identity.update(season=parsed['season'],episode=parsed['episode'])
    return identity

def one(manual_only=False):
    from . import automation,scan_schedule,directory_checks
    claimed=scan_schedule.claim(manual_only=True) if manual_only else scan_schedule.claim()
    if not claimed:return False
    row,cursor=claimed
    cfg=automation.settings()
    limits=scan_schedule.limits(row,cfg)
    page_size=scan_schedule.page_size(cursor,limits)
    refresh=cursor['page']==1 and cursor.get('refresh_requested_at') is not None
    try:
        cloud=OpenList(row)
        from .scan_schedule import page_turn
        options={'per_page':page_size} if page_size!=automation.SCAN_PAGE_DEFAULT else {}
        if refresh:options['refresh']=True
        with page_turn(row):
            data=cloud.list(cursor['path'],cursor['page'],**options)
        content=data.get('content')
        total=data.get('total')
        past_end=cursor['page']>1 and type(total) is int and (cursor['page']-1)*page_size>=total
        # OpenList 成功响应的空目录使用 content:null,total:0。
        # 缺少总数、非零总数或上游失败均不能作为空目录处理。
        if content is None and (type(total) is int and total==0 or past_end):
            content=[]
        if not isinstance(content,list):
            from .adapters import UpstreamError
            raise UpstreamError('网盘没有返回有效目录快照',retry_after=120)
        if type(total) is not int or total<0 or len(content)>page_size or any(not isinstance(e,dict) or not isinstance(e.get('name'),str) or not e['name'] for e in content) or (not content and total>0 and not past_end):
            from .adapters import UpstreamError
            raise UpstreamError('目录分页不完整或总数无效，保留原索引并重试',retry_after=120)
    except Exception as e:
        from .security import redacted_error
        from .adapters import Deferred,CloudObjectMissing
        if isinstance(e,Deferred):
            with db.tx() as c:
                c.execute("UPDATE index_cursors SET next_run=now()+%s*interval '1 second',last_error=%s,lease_until=NULL WHERE connector_id=%s AND path=%s",(max(10,e.retry_after),redacted_error(e),row['id'],cursor['path']))
            return True
        attempt=cursor['failures']+1
        delay=max(60,getattr(e,'retry_after',0),min(21600,30*2**min(attempt,10)))+random.randint(0,30)
        with db.tx() as c:
            # A nested directory may itself have moved. Verify its mapped
            # children individually without treating an inaccessible root as empty.
            if isinstance(e,CloudObjectMissing) and cursor['path'].rstrip('/')!=row['config'].get('root','/').rstrip('/'):
                directory_checks.not_found(c,row['id'],cursor['path'],row['config'].get('root','/'))
            c.execute("UPDATE index_cursors SET failures=%s,last_error=%s,next_run=now()+%s*interval '1 second',lease_until=NULL WHERE connector_id=%s AND path=%s",
                      (attempt,redacted_error(e),delay,row['id'],cursor['path']))
            if attempt in (1,3,8):
                db.audit('index_error','目录索引暂未成功，保留存量资源并退避重试',row['id'],{'attempts':attempt,'retry_seconds':delay},conn=c)
        return True
    intake_found=False
    with db.tx() as c:
        from . import reconcile
        started=cursor['scan_started_at']
        directory_checks.present(c,row['id'],cursor['path'])
        if cursor['page']==1:
            started=c.execute('UPDATE index_cursors SET scan_started_at=now() WHERE connector_id=%s AND path=%s RETURNING scan_started_at',(row['id'],cursor['path'])).fetchone()['scan_started_at']
        state=cursor.get('scan_state') or {}
        row=dict(row,_fresh=refresh if cursor['page']==1 else state.get('refreshed',False),
                 _revisit=bool(cursor['page']>1 and state.get('revisit')))
        bounded=total<=10000 and (cursor['page']==1 or state.get('bounded',True))
        seen_before=state.get('seen',[])
        previous=set(seen_before if bounded else seen_before[-page_size:]) if cursor['page']>1 else set()
        names=[hashlib.sha256(e['name'].encode()).hexdigest() for e in content]
        seen=previous|set(names)
        # A changed/split directory or stale legacy continuation is not a
        # complete snapshot. Observe safe additions, then restart this directory
        # at a bounded interval; never infer deletion from an incomplete pass.
        consistent=(not past_end and len(names)==len(set(names)) and not previous.intersection(names)
                    and all(e['name'] not in ('.','..') and '/' not in e['name'] and '\\' not in e['name'] for e in content)
                    and (cursor['page']==1 or state.get('total')==total and state.get('page')==cursor['page']-1))
        row['_fresh']=row['_fresh'] and consistent
        more=cursor['page']*page_size<total
        complete=consistent and not more and (not bounded or len(seen)==total)
        restart=not consistent or not more and not complete
        children={}
        media_count=0
        for entry in content:
            name=entry.get('name','')
            if not name or '/' in name or '\\' in name or name in ('.','..'):
                continue
            path=posixpath.join(cursor['path'],name)
            if scan_schedule.is_replica(path):continue
            if entry.get('is_dir'):
                children[path]=scan_schedule.modified_at(entry.get('modified'))
            elif Path(name).suffix.lower() in media.VIDEO|media.DISC_IMAGES:
                if reconcile.observed(c,row,path,entry) and Path(name).suffix.lower() not in media.DISC_IMAGES:
                    intake_found=True
                media_count+=1
            else:
                from . import subtitles
                subtitles.observe(c,row,path,entry)
        skipped=scan_schedule.queue_children(c,row['id'],children,limits['directory_limit'],cursor.get('manual_until'))
        capacity_skipped=bool(skipped or cursor['page']>1 and state.get('capacity_skipped'))
        refreshed=refresh if cursor['page']==1 else state.get('refreshed',False)
        if complete and bounded:
            reconcile.missing(c,row['id'],cursor['path'],started)
            directory_checks.snapshot(c,row['id'],cursor['path'],seen,started,fresh=refreshed)
            if not capacity_skipped and not row['_revisit']:
                from . import subtitles
                subtitles.scanned(c,row['id'],cursor['path'],started)
        delay=120 if restart else limits['spacing_seconds'] if more else limits['revisit_seconds']
        saved={} if restart or complete else {'total':total,'page':cursor['page'],'page_size':page_size,'seen':sorted(seen) if bounded else names,'bounded':bounded}
        if refreshed and more and not restart:saved['refreshed']=True
        if row['_revisit'] and more and not restart:saved['revisit']=True
        if capacity_skipped and more and not restart:saved['capacity_skipped']=True
        saved['last_page']={'page':cursor['page'],'entries':len(content),'media':media_count,'total':total,'page_size':page_size}
        if skipped:saved['last_page']['skipped_directories']=skipped
        c.execute("""UPDATE index_cursors SET page=%s,scan_state=%s,next_run=now()+%s*interval '1 second',last_success=now(),fingerprint=%s,
                   failures=0,last_error=%s,lease_until=NULL,capacity_blocked=%s OR (NOT %s AND capacity_blocked) WHERE connector_id=%s AND path=%s""",
                  (1 if restart or not more else cursor['page']+1,Jsonb(saved),delay,
                   hashlib.sha256(json.dumps(content,sort_keys=True).encode()).hexdigest(),'分页快照变化或未完整，保留索引并重新核对本目录' if restart else '',capacity_skipped,complete,row['id'],cursor['path']))
        if complete:
            c.execute("""UPDATE index_cursors SET next_run=CASE WHEN manual_until>now() AND manual_until IS DISTINCT FROM %s::timestamptz
                THEN least(next_run,now()) ELSE next_run END,
                manual_until=CASE WHEN manual_until IS NOT DISTINCT FROM %s::timestamptz THEN NULL ELSE manual_until END
                WHERE connector_id=%s AND path=%s""",(cursor.get('manual_until'),cursor.get('manual_until'),row['id'],cursor['path']))
        if refresh:
            c.execute("""UPDATE index_cursors SET refresh_requested_at=NULL WHERE connector_id=%s AND path=%s
                AND refresh_requested_at=%s""",(row['id'],cursor['path'],cursor['refresh_requested_at']))
        if row['_revisit'] and (complete or restart):
            c.execute("""UPDATE index_cursors SET refresh_requested_at=now(),
                next_run=least(next_run,now()+%s*interval '1 second')
                WHERE connector_id=%s AND path=%s""",
                (max(limits['spacing_seconds'],120 if row['_fresh'] else 0),row['id'],cursor['path']))
    if intake_found and cfg['auto_import']:automation.intake_wake.set()
    # 不支持变化游标的驱动做有界低频分页对账；删除由单资源可用性复核处理。
    return True

def subscriptions(manual_only=False):
    from . import playback_intake
    import time
    from datetime import datetime,timezone
    from zoneinfo import ZoneInfo
    from .security import redacted_error
    from . import subscription_dispatch,subscription_plan,subscription_windows
    with db.tx() as c:
        if not c.execute("""SELECT 1 FROM subscriptions WHERE archived_at IS NULL
            AND (lease_until IS NULL OR lease_until<now()) AND (manual_requested OR (enabled AND NOT %s))
            AND next_run<=now() LIMIT 1""",(manual_only,)).fetchone():
            # Reconciliation also repairs stale queued dispatches between polls.
            from .background_budget import playback_active
            if not playback_active(c):subscription_dispatch.reconcile(c)
            return False
        c.execute('SELECT pg_advisory_xact_lock(67922241)')
        status=playback_intake.decision(c)
        if status['mode']=='hold':return False
        subscription_dispatch.reconcile(c)
        # A scheduled window tick only creates/updates local jobs. Do not wait
        # for a cloud slot just to record which episode is due.
        paced=status['mode']!='idle'
        row=c.execute("""SELECT * FROM subscriptions WHERE archived_at IS NULL
            AND (lease_until IS NULL OR lease_until<now()) AND (manual_requested OR (enabled AND NOT %s))
            AND next_run<=now() AND (%s OR (policy->'window'->>'start_local' IS NOT NULL AND NOT manual_requested))
            ORDER BY next_run FOR UPDATE SKIP LOCKED LIMIT 1""",(manual_only,not paced or
            (status['mode']=='direct' and playback_intake.ready(status) and not playback_intake.following(c)))).fetchone()
        if not row:
            return False
        remote=paced and (not row['policy'].get('window') or row['manual_requested'])
        if remote:playback_intake.reserve(c,status)
        c.execute("UPDATE subscriptions SET lease_until=now()+interval '5 minutes',manual_requested=false WHERE id=%s",(row['id'],))
    token=playback_intake.active.set(status['mode'] if remote else '')
    try:
        window=row['policy'].get('window')
        if window and not row['manual_requested']:
            subscription_windows.tick(row)
            return True
        identity=row['identity']
        from .automation import settings
        api_interval=int(row['policy'].get('api_interval_seconds') or settings()['api_seconds'])
        refresh=time.time()-float(row['policy'].get('_metadata_checked',0))>=api_interval
        if remote:playback_intake.checkpoint()
        meta=media.metadata(identity,row['title'],force=refresh)
        today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
        seasons=[meta['_season']] if meta.get('_season') else meta.get('_seasons',[])
        start=int(row['policy'].get('start_episode',1))
        calendar={(int(s.get('season_number') or identity.get('season') or 1),int(x.get('episode_number') or 0)):x['air_date']
                  for s in seasons for x in s.get('episodes',[]) if x.get('air_date')}
        plan=sorted((s,n) for s,n in calendar if n>=start and media.season_in_scope(identity,s))[:2000]
        episodes=[(s,n) for s,n in plan if calendar[s,n]<=today]
        with db.tx() as c:
            fresh=c.execute('SELECT revision,enabled,archived_at FROM subscriptions WHERE id=%s FOR UPDATE',(row['id'],)).fetchone()
            if not fresh or fresh['archived_at'] or fresh['revision']!=row['revision']:
                c.execute('UPDATE subscriptions SET lease_until=NULL WHERE id=%s',(row['id'],));return True
            if row['policy'].get('subscription_mode')=='collection':
                identities=[identity]
            else:
                # Older forms allowed collection bounds on a periodic episode
                # subscription. Do not inherit them into every episode job.
                parent={k:v for k,v in identity.items() if k not in ('episode','episode_start','episode_end')}
                identities=[media.season_identity(parent,season)|{'episode':episode} for season,episode in episodes]
            defaults=subscription_dispatch.policy(c)
            execution=row['policy'].get('execution_mode') or defaults['mode']
            if window:
                display=dict(row,policy=row['policy']|{'_follow_plan':plan})
                identities=subscription_windows.targets_for(c,display,defaults['quality'])
                window_end=subscription_windows.round_at(window,datetime.now(timezone.utc),row['window_state'])['ends_at']
            for ident in identities:
                last=c.execute('SELECT * FROM jobs WHERE asset_key=%s ORDER BY generation DESC LIMIT 1',(media.asset_key(ident),)).fetchone()
                if last and last['state']=='cancelled' and subscription_plan.cancelled_is_current(last,row):continue
                policy={k:v for k,v in row['policy'].items() if k not in ('_follow_plan','window')}|{'_subscription_id':str(row['id'])}
                policy['quality']=policy.get('quality') or defaults['quality']
                policy['_prefer_large_release']=True
                policy['execution_mode']=execution
                if window:
                    policy['_follow_window_until']=window_end
                    policy['_follow_poll_seconds']=window['check_minutes']*60
                versions=subscription_plan.mapped_versions(c,ident)
                if subscription_plan.sufficient(versions,policy):continue
                if policy.get('upgrade_quality'):
                    desired=media.resolution_rank(policy.get('quality','2160p'))
                    if versions and max(media.resolution_rank(x['labels'].get('resolution','unknown')) for x in versions)<desired:policy['upgrade']=True
                recheck=False
                if last and last['state']=='completed' and not versions:
                    if subscription_plan.completed_is_current(last,row):continue
                    # A new explicit range/refill may replace a completed task
                    # whose media was removed. Recheck the native library before fetching.
                    recheck=True
                created=workflow.create_job(row['title'],ident,policy,conn=c,recheck_completed=recheck)
                if row['manual_requested']:
                    patch={key:policy[key] for key in ('_follow_window_until','_follow_poll_seconds')} if window else {}
                    c.execute("UPDATE jobs SET context=context||%s,policy=policy||%s,next_run=now() WHERE id=%s AND policy->>'_subscription_id'=%s AND state='searching' AND NOT cancel_requested AND (lease_until IS NULL OR lease_until<now()) AND NOT(context ? 'execution_confirmed')",
                              (Jsonb({'manual_run':True,'subscription_check_only':True}|({'run_now':True} if window else {})),Jsonb(patch),created['id'],str(row['id'])))
            if plan or refresh:
                checkpoint={'_follow_plan':plan} if plan else {}
                if refresh:checkpoint['_metadata_checked']=int(time.time())
                c.execute('UPDATE subscriptions SET policy=policy||%s WHERE id=%s',(Jsonb(checkpoint),row['id']))
            window_next=subscription_windows.next_check(window,row['window_state'],datetime.now(timezone.utc)) if window else None
            c.execute("UPDATE subscriptions SET next_run=CASE WHEN manual_requested THEN now() ELSE coalesce(to_timestamp(%s),now()+interval_seconds*interval '1 second') END,last_error='',last_checked=now(),last_count=%s,lease_until=NULL WHERE id=%s",(window_next,len(episodes),row['id']))
            db.audit('subscription','已核实播出集数，重复剧集自动去重',row['id'],{'episodes':len(episodes)},conn=c)
    except Exception as e:
        from .adapters import Deferred
        if remote and isinstance(e,Deferred):
            with db.tx() as c:
                c.execute("""UPDATE subscriptions SET lease_until=NULL,
                    next_run=CASE WHEN revision=%s AND NOT manual_requested THEN now()+%s*interval '1 second' ELSE next_run END,
                    manual_requested=manual_requested OR (revision=%s AND %s)
                    WHERE id=%s""",(row['revision'],max(15,e.retry_after),row['revision'],row['manual_requested'],row['id']))
            return True
        with db.tx() as c:
            c.execute("""UPDATE subscriptions SET lease_until=NULL,
              next_run=CASE WHEN revision=%s AND NOT manual_requested THEN now()+interval '30 minutes' ELSE next_run END,
              manual_requested=CASE WHEN revision=%s AND %s THEN true ELSE manual_requested END,
              last_error=CASE WHEN revision=%s THEN %s ELSE last_error END WHERE id=%s""",
              (row['revision'],row['revision'],row['manual_requested'],row['revision'],redacted_error(e),row['id']))
        db.audit('subscription_error',redacted_error(e),row['id'])
    finally:
        playback_intake.active.reset(token)
    return True

