import json
import os
import random
import re
import shutil
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from psycopg.types.json import Jsonb
from . import config, db, media, joined_episode
from .adapters import adapter, UpstreamError, Deferred, OpenList
from .security import local_path, redacted_error, safe_name, seal

TERMINAL={'completed','failed','cancelled','blocked'}
STAGE={'searching':'searching','downloading':'downloading','uploading':'importing','verifying':'importing','importing':'importing','completed':'completed','failed':'failed'}
LABEL={'searching':'正在检索本地库与多源资源','downloading':'下载中，保留保种源','uploading':'待上传 / 上传中','verifying':'校验中，尚未删除本地','importing':'整理并识别本次新增文件','completed':'已核实 Emby 入库','failed':'任务失败，请查看媒体管家'}
WAITING_VERIFIED_SHARE='暂未找到唯一且已解锁的替代分享，原求片保留，稍后继续复查'
WAITING_SOURCE='暂未找到符合身份、季集和容量规则的资源，等待下载来源更新'
SHARE_RETRY_SECONDS=21600
FOREGROUND="""(coalesce(policy->>'_request_origin','false')='true' OR policy ? '_subscription_id'
    OR context ? 'search_result_id' OR coalesce(context->>'manual_run','false')='true'
    OR coalesce(context->>'dedup_dependency','false')='true'
    OR EXISTS(SELECT 1 FROM requests r WHERE r.job_id=jobs.id AND r.status IN ('accepted','downloading')))"""

def series_for_paths(items,native_paths):
    matches=[item for item in items if item.get('Path') and all(path.startswith(item['Path'].rstrip('/')+'/') for path in native_paths)]
    if len(matches)!=1:raise Deferred('等待 Emby 唯一匹配本次整理路径所在的剧集',retry_after=60)
    return matches[0]

def emby_paths(paths):
    return list(dict.fromkeys((Path('/media/jianwei')/Path(p).relative_to(config.ROOT/'library')).as_posix() for p in paths))

def refresh_import_root(emby,library,native_paths,*,register_new=False):
    """Refresh one verified physical folder after an item cannot be found."""
    from .background_budget import busy,playback_active
    if busy() or playback_active():raise Deferred('资源紧张，稍后核对目标媒体库目录',retry_after=60)
    roots=[p for p in library['paths'] if all(path.startswith(p.rstrip('/')+'/') for path in native_paths)]
    if len(roots)!=1:raise Deferred('无法核实唯一媒体库根目录，等待 Emby 增量识别',retry_after=120)
    key='emby_import_refresh:'+str(library['id'])
    recursive=True
    if register_new:
        native_root=Path(roots[0])
        if not native_root.is_relative_to('/media/jianwei'):
            raise Deferred('当前显式媒体库没有可核对的 Lite 物理目录',retry_after=120)
        local_root=local_path(config.ROOT/'library'/native_root.relative_to('/media/jianwei'),[config.ROOT/'library'],exists=False)
        if not local_root.is_dir():raise Deferred('Lite 媒体目录尚未准备就绪',retry_after=120)
        wanted={Path(path).relative_to(native_root).parts[0] for path in native_paths}
        # A populated library needs only a direct-child check at its root.
        # Recurse when that physical folder contains just the incoming title.
        with os.scandir(local_root) as contents:
            recursive=all(entry.name in wanted or entry.name.startswith('.') for entry in contents)
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,108))',(key,))
        last=c.execute('SELECT value FROM settings WHERE key=%s',(key,)).fetchone()
        if last and time.time()-last['value']<900:
            raise Deferred('目标媒体库正在等待已发出的目录复核',retry_after=120)
        folders=emby.api('GET','/Items',params={'ParentId':library['id'],'Recursive':'true',
            'IncludeItemTypes':'Folder','Path':roots[0],'Fields':'Path','Limit':2}).json().get('Items',[])
        matches=[item for item in folders if item.get('Type')=='Folder' and item.get('Path')==roots[0] and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(item.get('Id','')))]
        if len(matches)!=1:raise Deferred('Emby 尚未确认独立媒体库目录，暂不刷新其他库',retry_after=120)
        emby.api('POST','/Items/'+str(matches[0]['Id'])+'/Refresh',params={
            'Recursive':str(recursive).lower(),'MetadataRefreshMode':'Default' if recursive else 'ValidationOnly',
            'ImageRefreshMode':'ValidationOnly' if register_new else 'Default','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
        c.execute('INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,Jsonb(int(time.time()))))

def notify_new_files(emby,library,files,new_folders=()):
    paths=emby_paths(files)
    folders=emby_paths([*new_folders,*(Path(file).parent for file in files)])
    roots=library['paths'] if library else ['/media/jianwei']
    def only_descendants(path):return any(path.startswith(root.rstrip('/')+'/') for root in roots)
    if not paths or not all(map(only_descendants,paths)):
        raise Deferred('新文件的媒体库归属尚未核实',retry_after=60)
    changes=list(dict.fromkeys([*paths,*(p for p in folders if only_descendants(p))]))
    for start in range(0,len(changes),100):emby.changed(changes[start:start+100])


def refresh_missing_episodes(emby,series,native_paths,season):
    from .background_budget import busy,playback_active
    if busy() or playback_active():raise Deferred('播放或主机负载优先，稍后核对缺失集数',retry_after=60)
    parent=str(series['Id'])
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',parent) or not all(path.startswith(series['Path'].rstrip('/')+'/') for path in native_paths):
        raise Deferred('无法核实剧集目录，等待原生增量识别',retry_after=120)
    key=f'emby_episode_refresh:{parent}:{season or "series"}'
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,108))',(key,))
        last=c.execute('SELECT value FROM settings WHERE key=%s',(key,)).fetchone()
        if last and time.time()-last['value']<300:raise Deferred('已通知 Emby 核对缺失集数，等待识别',retry_after=60)
        folder=parent
        if season:
            expected={Path(path).parent.as_posix() for path in native_paths}
            seasons=emby.api('GET','/Shows/'+parent+'/Seasons',params={'Fields':'Path','Limit':100}).json().get('Items',[])
            matches=[x for x in seasons if x.get('IndexNumber')==season and x.get('Path') in expected
                     and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(x.get('Id','')))]
            if len(matches)==1:folder=str(matches[0]['Id'])
        emby.api('POST','/Items/'+folder+'/Refresh',params={'Recursive':'true','MetadataRefreshMode':'Default',
            'ImageRefreshMode':'ValidationOnly','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
        c.execute('INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,Jsonb(int(time.time()))))


def transferred_share_files(job):
    from .security import unseal
    with db.tx() as c:
        feed=c.execute('SELECT config FROM feeds WHERE id=%s',(job['context']['dian_feed_id'],)).fetchone()
        if not feed or not feed['config'].get('intake_scan_complete'):return []
        entries=c.execute('SELECT state,secret,job_id FROM feed_entries WHERE feed_id=%s',(job['context']['dian_feed_id'],)).fetchall()
        if any(e['state'] in ('pending','transferring','importing','review') for e in entries):return []
        files=[]
        for entry in entries:
            if entry['state']!='transferred' or entry['job_id']!=job['id']:continue
            ref=unseal(entry['secret'])
            resource=c.execute('SELECT * FROM resources WHERE id=%s AND connector_id=%s AND path=%s AND available AND retired_at IS NULL AND verified_at IS NOT NULL',
                (ref.get('resource_id'),ref.get('account'),ref.get('remote_path'))).fetchone()
            if not resource:raise Deferred('待核实已转存文件的当前路径',retry_after=30)
            resource_identity=resource['identity']
            if any(str(resource_identity.get(key,''))!=str(job['identity'].get(key,'')) for key in ('source','media_id','media_type')):
                raise Deferred('转存文件的资料身份已变化，请核对原任务',retry_after=60)
            file=resource_entry(resource)
            file['name']=media.entry_name(file['name'],resource_identity,job['title'])
            files.append(file)
    return files

def retry_share_source(job,reason,*,unavailable=False,partial=False):
    """Continue the original episode after a conclusively unusable share."""
    from . import sources
    ctx=job['context']
    candidate=ctx.pop('candidate',None) or ctx.get('selected_candidate')
    if ctx.get('search_result_id') and ctx.get('selected_candidate'):
        # An explicit click authorizes the selected share only. A replacement
        # that requires another unlock is shown for confirmation.
        ctx['confirm_new_unlock']=True
    ctx.pop('selected_candidate',None)
    if candidate:
        ctx['rejected_candidates']=list(dict.fromkeys([*ctx.get('rejected_candidates',[]),sources.fingerprint(candidate)]))[-100:]
    ctx['source_retry_at']=int(time.time())+SHARE_RETRY_SECONDS
    ctx.pop('resume_dian_until',None)
    ctx['share_fallback']=reason
    for key in ('candidate_confirmation','dispatch_hold','execution_confirmed'):
        ctx.pop(key,None)
    feed_id=ctx.pop('dian_feed_id',None)
    if feed_id:
        with db.tx() as c:
            receipt={'intake_superseded':True,'intake_superseded_at':int(time.time())}
            if candidate:receipt['dian_candidate']=candidate
            c.execute('UPDATE feeds SET enabled=false,manual_requested=false,config=config||%s WHERE id=%s',
                      (Jsonb(receipt),uuid.UUID(feed_id)))
            if unavailable and candidate:
                c.execute('DELETE FROM settings WHERE key=%s',('dian-acquire:'+str(candidate['source'])+':'+str(candidate['id']),))
    if partial or (job['identity'].get('media_type')=='tv' and not job['identity'].get('episode') and len(ctx.get('expected',[]))>1):
        ctx['fallback_episode_children']=True
    transition(job,'searching',0,ctx,1)
    with db.tx() as c:
        emit(c,job,'searching',0,reason+'，已排队重新检索缺失季集')
        db.audit('source_fallback',reason+'，已排队重新检索缺失季集',job['id'],conn=c)


def create_job(title, identity, policy=None, conn=None,resource_id=None,hold_for_dispatch=False, *, recheck_completed=False, context=None,
               adopt_held_follow=False):
    if not media.valid_identity(identity):raise ValueError('需要有效且独立的影视或音乐资料身份')
    if 'joined_through' in identity and not resource_id:raise ValueError('合并集仅允许从已核对的单个文件入库')
    if not identity.get('media_id') or identity.get('source') not in ('tmdb','tvdb','musicbrainz','local_music'):
        raise ValueError('需要确认 TMDB/TVDB 编号')
    if identity.get('media_type') not in ('movie','tv','series','music'):
        raise ValueError('媒体类型必须是 movie 或 tv')
    ident=dict(identity)
    ident['media_type']=ident['media_type'] if ident['media_type'] in ('movie','music') else 'tv'
    if ident['media_type']=='tv':
        ident=media.season_scope(ident)
        ident.setdefault('season',0)
        if ident.get('episode') is not None:
            if not ident['season']:raise ValueError('绑定集数时必须指定季数')
            ident['episode']=int(ident['episode'])
            if not 1<=ident['episode']<=10000:
                raise ValueError('集数超出范围')
        if ident.get('episode_start') or ident.get('episode_end'):
            low=int(ident.get('episode_start') or 1);high=int(ident.get('episode_end') or low)
            if not ident['season'] or not 1<=low<=high<=10000 or high-low>=2000:raise ValueError('合集需明确季数和有效集数范围，一次最多2000集')
            ident.update(episode_start=low,episode_end=high)
    key=media.asset_key(ident)+(('@resource:'+str(uuid.UUID(str(resource_id)))) if resource_id else '')
    def save(c):
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(key,))
        old=c.execute('SELECT * FROM jobs WHERE asset_key=%s ORDER BY generation DESC LIMIT 1 FOR UPDATE',(key,)).fetchone()
        adopt=(adopt_held_follow and old and old['state']=='blocked' and old['progress']==0
               and old['policy'].get('_subscription_id') and not old['archived_at'] and not old['cancel_requested']
               and old['context'].get('dispatch_hold') and old['context'].get('_resume_state')=='searching'
               and (old['context'].get('subscription_scope_excluded') or old['context'].get('candidate_confirmation'))
               and not any(old['context'].get(k) for k in ('execution_confirmed','dian_feed_id','downloader_seen','torrent_hash','files','manual_files'))
               and not (old['lease_until'] and old['lease_until'].timestamp()>time.time())
               and not c.execute("SELECT 1 FROM requests WHERE job_id=%s AND status IN ('accepted','downloading')",(old['id'],)).fetchone())
        if recheck_completed and old and old['state']=='cancelled' and old['context'].get('downloader_seen') and old['context'].get('candidate'):
            from .sources import fingerprint
            selected=(context or {}).get('selected_candidate')
            same_candidate=not selected or fingerprint(selected)==fingerprint(old['context']['candidate'])
            same_mode=(policy or {}).get('mode') in (None,old['policy'].get('mode'))
            pending=c.execute("SELECT 1 FROM download_deletions WHERE job_id=%s AND state IN ('queued','detached')",(old['id'],)).fetchone()
            if same_candidate and same_mode and not pending and not (old['lease_until'] and old['lease_until'].timestamp()>time.time()):
                resumed=old['context']|dict(context or {})|{'resume_download':True,'dispatch_hold':hold_for_dispatch,'_resume_state':'downloading'}
                return c.execute("""UPDATE jobs SET state=%s,context=%s,archived_at=NULL,cancel_requested=false,next_run=now(),
                    lease_owner=NULL,lease_until=NULL,last_error='',attempt=0,updated_at=now() WHERE id=%s RETURNING *""",
                    ('blocked' if hold_for_dispatch else 'downloading',Jsonb(resumed),old['id'])).fetchone()
        if old and not adopt and not old['cancel_requested'] and old['state'] not in ('failed','cancelled'):
            replay=not old['archived_at'] and any((context or {}).get(key) and context[key]==old['context'].get(key)
                                                  for key in ('search_result_id','recheck_parent_id'))
            if replay or old['state']!='completed' or not (recheck_completed or (policy or {}).get('upgrade')):
                return old
        ident_id=uuid.uuid4()
        generation=old['generation']+1 if old else 1
        p=config.DEFAULT_POLICY | db.setting('policy',{}) | (policy or {})
        p['_storage_inherited']=(policy or {}).get('_storage_inherited',not (policy or {}).get('mode'))
        if (policy or {}).get('mode')=='upload_then_delete' and 'delete_after_upload' not in policy:
            p['delete_after_upload']=True
        if (policy or {}).get('site_ids') and 'source_mode' not in policy:p['source_mode']='only'
        from .sources import normalize
        p=normalize(p)
        if p.get('primary_account'):p['account_ids']=[p['primary_account']]
        initial=dict(context or {})
        if recheck_completed:initial['recheck_children']=True
        if hold_for_dispatch:initial.update(dispatch_hold=True,_resume_state='searching')
        if adopt:
            # The follow job only held a search candidate. Reuse its canonical
            # slot, and search afresh with the authorized request's policy.
            adopted=c.execute("""UPDATE jobs SET title=%s,identity=%s,policy=%s,state='searching',
                context=%s,attempt=0,next_run=now(),lease_owner=NULL,lease_until=NULL,last_error='',updated_at=now()
                WHERE id=%s RETURNING *""",(title[:250],Jsonb(ident),Jsonb(p),Jsonb(initial),old['id'])).fetchone()
            db.audit('task','自动执行的求片已接续尚未分派的追新集，按求片来源重新检索',old['id'],conn=c)
            return adopted
        return c.execute('INSERT INTO jobs(id,asset_key,generation,title,identity,policy,state,context) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *',
                         (ident_id,key,generation,title[:250],Jsonb(ident),Jsonb(p),'blocked' if hold_for_dispatch else 'searching',Jsonb(initial))).fetchone()
    if conn:
        return save(conn)
    with db.tx() as c:
        return save(c)

def emit(c, job, state, progress, note):
    if state not in STAGE:
        return
    for request in c.execute("SELECT * FROM requests WHERE job_id=%s AND status IN ('accepted','downloading') FOR UPDATE",(job['id'],)).fetchall():
        seq=request['sequence']+1
        stage=STAGE[state]
        if state=='searching' and job['context'].get('dispatch_hold') and 'waiting' in db.setting('sync_worker_stages',[]):stage='waiting'
        if state=='failed' and job.get('cancel_requested') and 'cancelled' in db.setting('sync_worker_stages',[]):stage='cancelled'
        payload={'job_id':str(job['id']),'event_id':str(uuid.uuid4()),'sequence':seq,'stage':stage,
                 'progress':progress,'note':note[:1500],'media_item_id':job['context'].get('emby_id','')}
        c.execute('INSERT INTO outbox(id,require_key,job_id,sequence,payload) VALUES(%s,%s,%s,%s,%s)',
                   (uuid.UUID(payload['event_id']),request['require_key'],job['id'],seq,Jsonb(payload)))
        c.execute('UPDATE requests SET sequence=%s WHERE require_key=%s',(seq,request['require_key']))

def transition(job, state, progress, context=None, wait=1, *, note=None):
    job['context']=context if context is not None else job['context']
    job['context'].pop('retry_schedule',None)
    if state!='searching':job['context'].pop('daily_unlock_retry',None)
    with db.tx() as c:
        fresh=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(job['id'],)).fetchone()
        if fresh['cancel_requested'] or fresh['lease_owner']!=job.get('lease_owner'):
            raise Deferred('任务已取消或租约已移交',retry_after=30)
        c.execute("UPDATE jobs SET state=%s,progress=%s,context=%s,attempt=0,last_error='',next_run=now()+%s*interval '1 second',updated_at=now() WHERE id=%s",(state,progress,Jsonb(job['context']),wait,job['id']))
        message=note or LABEL.get(state,state)
        unchanged_range=note and fresh['state']==state and fresh['progress']==progress and fresh['context'].get('range_status')==job['context'].get('range_status')
        if not unchanged_range:emit(c,job,state,progress,message)
        if state=='completed':
            from . import notifications
            notifications.enqueue(c,job)
            c.execute("UPDATE feed_entries SET state='completed',error='' WHERE job_id=%s",(job['id'],))
            if job['identity'].get('episode') and (job.get('foreground') or job['context'].get('range_owner')):
                # Recheck the parent's own inventory instead of counting a
                # successful child as evidence of a playable file.
                c.execute("""UPDATE jobs SET next_run=least(next_run,now()+interval '5 seconds') WHERE id IN (
                    SELECT p.id FROM job_workset w JOIN jobs p ON p.id=w.id
                    WHERE w.state='searching' AND NOT p.cancel_requested AND p.archived_at IS NULL
                    AND p.context->'range_children' ? %s AND (p.lease_until IS NULL OR p.lease_until<now())
                    FOR UPDATE OF p SKIP LOCKED)""",(str(job['id']),))
        details={'state':state,'progress':progress}
        if job.get('paced_intake') and (state!=fresh['state'] or progress>fresh['progress']):
            details['paced_intake']=job['paced_intake']
        if not unchanged_range:db.audit('task',message,job['id'],details,conn=c)
    if state=='completed' and job['policy'].get('_subscription_id'):
        from . import subscription_windows
        from psycopg import Error
        try:
            with db.tx() as c:subscription_windows.completed(c,job)
        except Error:
            # The next window check can observe the committed completed job.
            pass

def _lease(c,owner,row):
    return c.execute(f"UPDATE jobs SET lease_owner=%s,lease_until=now()+interval '120 seconds',context=context-'run_now' WHERE id=%s RETURNING *,{FOREGROUND} AS foreground",
                     (owner,row['id'])).fetchone()|{'manual_window_check':row['run_now']}


def claim(owner,manual_only=False,foreground_only=False,*,stage_limits=None):
    from . import playback_intake
    from .background_budget import busy
    from .queue_service import stage_admission,CODEC_ITEMS
    with db.tx() as c:
        # A priority job cannot preempt an in-flight ffprobe. Leave it due
        # instead of claiming it, losing the probe race and backing off 30 s.
        # Serialize just the short DB admission even with default stage limits.
        c.execute('SELECT pg_advisory_xact_lock(67922241)')
        playback=playback_intake.decision(c)
        if playback['mode']!='idle':
            row,_=playback_intake.pick(c,playback,manual_only,stage_limits,lock=True,foreground_only=foreground_only)
            if not row:return None
            job=_lease(c,owner,row)
            if not row['cancel_requested']:
                playback_intake.reserve(c,playback)
                job['paced_intake']=playback['mode']
                if playback['mode']=='proxy' and row.get('priority_episode'):
                    job['proxy_episode']=row['drive']
                    job['indexed_id']=row['indexed_id']
            return job
        from .task_priority import follow_active
        defer_auto=not manual_only and follow_active(c)
        full,free,items=stage_admission(c,stage_limits)
        probe_occupied=not free
        probe_busy=probe_occupied or (bool(stage_limits) and busy(reclaim_clean_cache=True))
        # Sort narrow rows, never thousands of full JSON documents. Re-check
        # every condition on the real job under its row lock. A stale candidate,
        # a closed subscription window or a racing claimant gets the full query.
        prefer_probe=bool(stage_limits and stage_limits.get('import_concurrency',1)>1 and not probe_busy)
        projection="""SELECT id,state='importing' AND progress IN (96,97) AND NOT cancel_requested AS codec
            FROM (SELECT *,foreground OR id IN (
              SELECT job_id FROM requests WHERE job_id IS NOT NULL AND status IN ('accepted','downloading')
            ) AS priority FROM job_workset
            WHERE next_run<=now() AND (lease_until IS NULL OR lease_until<now())
              AND (cancel_requested OR (state<>'blocked' AND state<>ALL(%s::text[])))
              AND (NOT %s OR manual OR cancel_requested)) w
            WHERE (NOT %s OR priority OR cancel_requested)
              AND (NOT %s OR priority OR cancel_requested OR immediate OR NOT automatic)
              AND (NOT %s OR cancel_requested OR state<>'importing' OR progress NOT IN (96,97))
              AND (NOT %s OR cancel_requested OR priority OR immediate OR NOT automatic
                 OR state<>'importing' OR progress NOT IN (96,97))
            ORDER BY cancel_requested DESC,priority DESC,immediate DESC,
              (%s AND state='importing' AND progress IN (96,97)) DESC,
              next_run - CASE WHEN state='importing' AND progress IN (96,97) THEN interval '3 minutes'
                ELSE interval '0 seconds' END,created_at,id"""
        params=(full,manual_only,foreground_only,defer_auto,probe_occupied,probe_busy,prefer_probe)
        if items:
            # Check mapped items lazily after sorting the small workset rows.
            projection=f"""SELECT id FROM ({projection} OFFSET 0) candidate
                WHERE NOT codec OR NOT EXISTS(SELECT 1 FROM jobs WHERE jobs.id=candidate.id
                    AND {CODEC_ITEMS} && %s::text[])"""
            params+= (items,)
        first=c.execute(projection+' LIMIT 1',params).fetchone()
        if not first:return None
        statement=f"""SELECT id,context->>'run_now'='true' AS run_now FROM jobs WHERE (state NOT IN ('completed','failed','cancelled','blocked') OR (state='blocked' AND cancel_requested))
          AND next_run<=now() AND (NOT %s OR context->>'manual_run'='true' OR cancel_requested) AND (lease_until IS NULL OR lease_until<now())
          AND archived_at IS NULL AND (cancel_requested OR state<>ALL(%s::text[]))
          AND (NOT %s OR cancel_requested OR {FOREGROUND})
          AND (NOT %s OR cancel_requested OR context->>'automatic_origin' IS DISTINCT FROM 'true'
            OR context->>'run_now'='true' OR {FOREGROUND})
          AND (NOT %s OR cancel_requested OR state<>'importing' OR progress NOT IN (96,97))
          AND (NOT %s OR cancel_requested OR state<>'importing' OR progress NOT IN (96,97)
            OR NOT ({CODEC_ITEMS} && %s::text[]))
          AND (NOT %s OR cancel_requested OR state<>'importing' OR progress NOT IN (96,97)
            OR context->>'automatic_origin' IS DISTINCT FROM 'true' OR context->>'run_now'='true' OR {FOREGROUND})
          AND (state<>'searching' OR cancel_requested OR context ? 'dian_feed_id' OR context->>'execution_confirmed'='true'
            OR context->>'run_now'='true' OR CASE WHEN policy ? '_follow_window_until'
              THEN (policy->>'_follow_window_until' IS NULL OR (policy->>'_follow_window_until')::double precision>extract(epoch FROM now())) AND EXISTS(
                SELECT 1 FROM subscriptions s WHERE s.id::text=jobs.policy->>'_subscription_id' AND s.enabled AND s.archived_at IS NULL)
              ELSE true END)
          AND NOT EXISTS(SELECT 1 FROM jobs earlier WHERE earlier.asset_key=jobs.asset_key AND earlier.generation<jobs.generation
            AND earlier.cancel_requested AND earlier.state NOT IN ('completed','failed','cancelled'))
          ORDER BY cancel_requested DESC,{FOREGROUND} DESC,(coalesce(context->>'run_now','false')='true') DESC,
            (%s AND state='importing' AND progress IN (96,97)) DESC,
            next_run - CASE WHEN state='importing' AND progress IN (96,97) THEN interval '3 minutes'
              ELSE interval '0 seconds' END,created_at,id FOR UPDATE SKIP LOCKED LIMIT 1"""
        args=(manual_only,full,foreground_only,defer_auto,probe_occupied,bool(items),items,probe_busy,prefer_probe)
        row=c.execute(statement.replace('FROM jobs WHERE','FROM jobs WHERE id=%s AND',1),(first['id'],*args)).fetchone()
        if not row:row=c.execute(statement,args).fetchone()
        if not row:
            return None
        return _lease(c,owner,row)

def heartbeat(job, stop):
    while not stop.wait(25):
        try:
            with db.tx() as c:
                c.execute("UPDATE jobs SET lease_until=now()+interval '120 seconds' WHERE id=%s AND lease_owner=%s",(job['id'],job['lease_owner']))
        except Exception:
            pass  # 租约失效后 transition 会再次验证所有权。

def select_storage(accounts,job):
    fixed=job['context'].get('intake_storage_account') or job['policy'].get('primary_account')
    if fixed:return next((a for a in accounts if str(a['id'])==str(fixed)),None)
    with db.tx() as c:
        rows=c.execute("""SELECT a.id,a.failures,a.next_allowed,a.circuit_until,a.health,
             (SELECT count(*) FROM playback_leases p WHERE p.connector_id=a.id AND p.expires_at>now())+
             (SELECT count(*) FROM account_leases l WHERE l.connector_id=a.id AND l.expires_at>now()) AS active
             FROM connectors a WHERE a.id=ANY(%s::uuid[]) AND a.enabled""",([str(a['id']) for a in accounts],)).fetchall()
    now=time.time()
    live=[r for r in rows if not r['circuit_until'] or r['circuit_until'].timestamp()<=now]
    if not live:return None
    best=min(live,key=lambda r:(r['failures'],r['active'],max(0,r['next_allowed'].timestamp()-now),r['health'].get('latency_ms',0),str(r['id'])))
    return next(a for a in accounts if str(a['id'])==str(best['id']))


def advance_episode_range(job, chosen):
    identity,ctx,policy=(job[k] for k in ('identity','context','policy'))
    target=set(ctx['expected'])
    covered={ep[1] if identity.get('season') else ep[0]*100000+ep[1]
             for entry in chosen if (ep:=media.episode_number(entry['name'])) and media.season_in_scope(identity,ep[0])} & target
    scope={k:v for k,v in identity.items() if k not in ('episode_start','episode_end')}
    children={}
    for number in sorted(target-covered)[:2000]:
        season,episode=(identity['season'],number) if identity.get('season') else divmod(number,100000)
        child_identity=media.season_identity(scope,season)|{'episode':episode}
        children[media.asset_key(child_identity)]=child_identity
    with db.tx() as c:
        existing={x['asset_key']:x for x in c.execute("""SELECT DISTINCT ON (asset_key) id,asset_key,state,policy,context,archived_at,cancel_requested
            FROM jobs WHERE asset_key=ANY(%s) ORDER BY asset_key,generation DESC""",(list(children),)).fetchall()}
        # Existing requests may have split before group hints were introduced.
        # This only changes sorting among eligible sources, never ownership,
        # payment, selection, limits, or the requested episodes.
        legacy=[r['id'] for r in existing.values() if r['state']=='searching' and r['policy']==policy
                and 'range_targets' not in r['context'] and r['context'].get('source_wait')]
        if legacy and identity.get('season') and 1<len(children)<=100:
            c.execute("""UPDATE jobs SET context=context||%s WHERE id IN (
                SELECT id FROM jobs WHERE id=ANY(%s) AND state='searching'
                AND NOT cancel_requested AND archived_at IS NULL AND (lease_until IS NULL OR lease_until<now())
                AND NOT context ?| array['range_targets','candidate','selected_candidate','dian_feed_id','search_result_id']
                AND NOT EXISTS (SELECT 1 FROM requests WHERE job_id=jobs.id AND status IN ('accepted','downloading'))
                ORDER BY id FOR UPDATE SKIP LOCKED)""",(Jsonb({'range_targets':sorted(target-covered)}),legacy))
    first_pass=ctx.get('recheck_children') and not (ctx.get('range_status') or ctx.get('range_children'))
    confirmed_request=bool(policy.get('_request_origin') and policy.get('execution_mode')=='auto')
    child_policy=policy|{'collection_only':False} if ctx.get('fallback_episode_children') else policy
    totals={'total':len(target),'verified':len(covered),'attention':0,'waiting_source':0}
    refs={}
    for key,child_identity in children.items():
        child=existing.get(key)
        held=confirmed_request and child and child['state']=='blocked' and child['policy'].get('_subscription_id')
        reopen=(first_pass or job.get('manual_window_check')) and child and child['state'] in ('completed','failed','cancelled')
        if not child or held or reopen:
            flags={k:True for k in ('manual_run','prefer_single_episode','confirm_new_unlock','dian_existing_only') if ctx.get(k) or (k=='prefer_single_episode' and ctx.get('fallback_episode_children'))}
            flags['range_owner']=str(job['id'])
            if identity.get('season') and 1<len(children)<=100:flags['range_targets']=sorted(target-covered)
            if reopen:flags['recheck_parent_id']=str(job['id'])
            child=create_job(job['title'],child_identity,child_policy,recheck_completed=bool(reopen),context=flags,
                             adopt_held_follow=confirmed_request)
        refs[str(child['id'])]=int(child_identity['season'])*100000+child_identity['episode']
        if child['state'] in ('blocked','failed','cancelled','completed') or child['archived_at'] or child['cancel_requested']:
            totals['attention']+=1
        elif child['context'].get('_waiting_sources') or child['context'].get('source_wait'):
            totals['waiting_source']+=1
    ctx['range_children']=refs
    ctx['range_status']=totals
    progress=min(75,10+len(covered)*60//len(target))
    remaining=totals['total']-totals['verified']
    note=f"已核实资源 {totals['verified']}/{totals['total']} 集，按缺集处理"
    if totals['waiting_source']:note+=f"，{totals['waiting_source']} 集等待可用来源"
    if totals['attention']:note+=f"，{totals['attention']} 集需要处理"
    delay=300 if remaining>totals['attention'] else 900
    transition(job,'searching',progress,ctx,delay,note=note)


def step(job):
    from . import playback_intake
    automatic=(job['context'].get('automatic_origin') and not job['cancel_requested'] and
               not job.get('foreground') and job['state'] in ('verifying','importing'))
    pacing=playback_intake.active.set(job.get('paced_intake') or ('idle' if automatic else ''))
    relay=playback_intake.proxy_episode.set(job.get('proxy_episode'))
    try:
        playback_intake.checkpoint()
        return _step(job)
    finally:
        playback_intake.proxy_episode.reset(relay)
        playback_intake.active.reset(pacing)


def _episode_stat(job,account,path):
    """Permit one OpenList size check only on the admitted episode's drive."""
    from . import playback_intake
    token=playback_intake.proxy_stat.set(bool(job.get('proxy_episode')))
    try:
        return OpenList(account).stat(path)
    finally:
        playback_intake.proxy_stat.reset(token)


def _indexed_episode(job,emby):
    """Never fall through to provider search, unlock or transfer during a relay."""
    from . import playback_intake
    identity,ctx=job['identity'],job['context']
    with db.tx() as c:
        row=c.execute(f"""SELECT r.* FROM resources r JOIN jobs j ON j.asset_key=r.asset_key
            WHERE j.id=%s AND r.id=%s AND r.connector_id=%s AND r.size>0
              AND NOT r.identity?'joined_through' AND {playback_intake.EPISODE_RESOURCE}""",
            (job['id'],job['indexed_id'],job['proxy_episode'])).fetchone()
    if not row:
        raise Deferred('单集索引已变化，等待重新核对',retry_after=60)
    found=emby.find(identity)
    if found:
        if (len(found)!=1 or str(found[0]['Id'])!=row['emby_item_id'] or not row['verified_at']):
            raise Deferred('Emby 已有该集，等待核实对应的文件映射',retry_after=60)
        account=next((a for a in db.connectors('openlist') if a['id']==row['connector_id']),None)
        if not account:raise Deferred('等待网盘连接恢复',retry_after=60)
        check=_episode_stat(job,account,row['path'])
        if check.get('is_dir') or int(check.get('size',-1))!=row['size']:
            raise Deferred('已映射的单集大小未核实，等待重新核对',retry_after=60)
        ctx['emby_id']=str(found[0].get('SeriesId') or found[0]['Id'])
        if job['policy'].get('secondary_accounts'):
            from . import replicas
            ctx['files']=[resource_entry(row)]
            replicas.plan_job(job)
        transition(job,'completed',100,ctx)
        return
    entry=resource_entry(row)
    entry['name']=media.entry_name(entry['name'],identity,job['title'])
    expected=[int(identity['episode'])]
    if not coverage([entry],identity,expected):
        raise Deferred('单集文件名与索引不一致，等待重新核对',retry_after=60)
    # The next paced step verifies this exact file once; no speculative stats.
    ctx.update(files=[entry],expected=expected)
    transition(job,'verifying',70,ctx)


def _step(job):
    with db.tx() as c:
        if c.execute("SELECT 1 FROM download_deletions WHERE job_id=%s AND state IN ('queued','detached')",(job['id'],)).fetchone():raise Deferred('本地源处理正在执行，任务等待安全完成',retry_after=30)
    if job['cancel_requested']:
        stop_owned_download(job)
        with db.tx() as c:
            c.execute("UPDATE jobs SET state='cancelled',updated_at=now() WHERE id=%s",(job['id'],))
            emit(c,job,'failed',job['progress'],'管理员已取消执行；已下载文件和网盘资源保留')
        return
    identity=job['identity']
    ctx=job['context']
    if any(f.get('connector_id') and str(f.get('path','')).lower().endswith('.iso') for f in ctx.get('files',[])):
        from .disc_policy import mode as disc_mode
        if disc_mode()!='process':raise UpstreamError('按网盘 ISO 策略停止此项识别及入库',permanent=True)
    if ctx.get('manual_attached') and not ctx.get('download_stopped'):
        stop_owned_download(job)
        ctx['download_stopped']=True
    emby_rows=db.connectors('emby')
    if not emby_rows:
        raise UpstreamError('请先配置 Emby 连接',permanent=True)
    emby=adapter(emby_rows[0])
    if job['state']=='searching':
        if job.get('proxy_episode'):
            return _indexed_episode(job,emby)
        if ctx.get('dian_feed_id') and 'expected' in ctx:
            transferred=transferred_share_files(job)
            if transferred:
                files=select_files(transferred,identity,ctx['expected'],job['policy'].get('quality','1080p'))
                if identity['media_type']=='tv' and not coverage(files,identity,ctx['expected']):
                    from .subscription_plan import mapped_versions
                    existing=[]
                    with db.tx() as c:
                        for number in ctx['expected']:
                            if identity.get('season'):season,episode=identity['season'],number
                            else:season,episode=divmod(number,100000)
                            existing.extend(resource_entry(r) for r in mapped_versions(c,identity|{'season':season,'episode':episode}))
                    files=select_files(files+existing,identity,ctx['expected'],job['policy'].get('quality','1080p'))
                if not coverage(files,identity,ctx['expected']):
                    retry_share_source(job,'合集只覆盖部分目标集数，已核实转存的文件将继续复用',partial=True)
                    return
                ctx['files']=files
                with db.tx() as c:
                    c.execute("UPDATE jobs SET policy=policy||'{\"organize_cloud\":true}'::jsonb WHERE id=%s AND lease_owner=%s",(job['id'],job['lease_owner']))
                transition(job,'verifying',75,ctx)
                return
        found=emby.find(identity)
        upgrade_pending=bool(job['policy'].get('upgrade'))
        if upgrade_pending and job['policy'].get('_subscription_id'):
            from . import subscription_plan
            with db.tx() as c:versions=subscription_plan.mapped_versions(c,identity)
            # A feed child or manual import may have already satisfied this
            # upgrade. Verify that mapped file below before completing parent.
            if subscription_plan.sufficient(versions,job['policy']):upgrade_pending=False
        # 电影已有时验证实际文件或已核实的资源映射，避免幽灵条目被报为完成。
        if not upgrade_pending and (identity['media_type'] in ('movie','music') or identity.get('episode')) and found:
            item=found[0]
            path=item.get('Path','')
            mapped=False
            with db.tx() as c:
                mapped=c.execute('SELECT * FROM resources WHERE emby_item_id=%s AND available AND verified_at IS NOT NULL LIMIT 1',(str(item['Id']),)).fetchone()
            if mapped and mapped['connector_id']:
                account=next((a for a in db.connectors('openlist') if a['id']==mapped['connector_id']),None)
                if not account:mapped=None
                else:
                    check=OpenList(account).stat(mapped['path'])
                    if check.get('is_dir') or int(check.get('size',-1))!=mapped['size']:mapped=None
            if mapped and not mapped['connector_id']:
                try:
                    local=local_path(mapped['path'],[config.ROOT/'downloads',config.ROOT/'library'])
                    if local.stat().st_size!=mapped['size'] or mapped['size']<=0:mapped=None
                except (OSError,ValueError):mapped=None
            if not mapped:
                raise Deferred('Emby已有相同影视身份，但Lite尚无可核实的文件映射；请先关联或导入现库，未重复下载',retry_after=600)
            if mapped:
                parent=emby.find(identity | {'episode':None}) if identity.get('episode') else found
                ctx['emby_id']=str(parent[0]['Id']) if parent else str(item['Id'])
                if mapped and job['policy'].get('secondary_accounts'):
                    ctx['files']=[resource_entry(mapped)]
                    from . import replicas
                    replicas.plan_job(job|{'context':ctx})
                transition(job,'completed',100,ctx)
                return
        meta=media.metadata(identity,job['title'])
        if identity['media_type']=='tv' and not identity.get('season') and meta.get('_seasons_complete') is False:
            raise UpstreamError('此剧季数超过单次核验范围，请分段填写季数后提交',permanent=True)
        ctx['expected']=sorted(media.expected_episodes(meta,identity))
        if identity['media_type']=='tv' and not any(identity.get(k) for k in ('episode','episode_start','episode_end','season_start')) and not job['policy'].get('collection_only') and meta.get('status') in ('Returning Series','In Production','Planned'):
            sid=uuid.uuid5(uuid.NAMESPACE_URL,'jianwei-auto-follow:'+media.asset_key(identity))
            follow_policy=job['policy']|{'start_episode':1}
            if follow_policy.get('_request_origin'):follow_policy.pop('quality',None)
            with db.tx() as c:
                c.execute('INSERT INTO subscriptions(id,title,identity,policy,enabled) VALUES(%s,%s,%s,%s,true) ON CONFLICT DO NOTHING',(sid,job['title'],Jsonb(identity),Jsonb(follow_policy)))
        if identity['media_type']=='tv' and not ctx['expected']:
            raise UpstreamError('缺少完整季集资料，需指定单集或补全资料',permanent=True)
        with db.tx() as c:
            existing=c.execute("SELECT * FROM resources WHERE available AND retired_at IS NULL AND identity->>'source'=%s AND identity->>'media_id'=%s AND identity->>'media_type'=%s ORDER BY verified_at DESC NULLS LAST",(identity['source'],str(identity['media_id']),identity['media_type'])).fetchall()
        chosen=[]
        if existing and not upgrade_pending:
            expected=set(ctx['expected'])
            for resource in existing:
                bound=resource['identity']
                # An import by a single episode must never rewrite the joined
                # file's identity. Its verified Emby item covers both episodes.
                if joined_episode.span(bound):continue
                ep=(int(bound['season']),int(bound['episode'])) if bound.get('season') and bound.get('episode') else media.episode_number(Path(resource['path']).name)
                if identity['media_type']=='tv' and (not ep or not media.season_in_scope(identity,ep[0])):
                    continue
                if identity['media_type']=='tv' and (ep[1] if identity.get('season') else ep[0]*100000+ep[1]) not in expected:
                    continue
                if identity.get('episode') and ep!=(identity['season'],identity['episode']):
                    continue
                if resource['connector_id']:
                    row=next((x for x in db.connectors('openlist') if x['id']==resource['connector_id']),None)
                    if row:
                        info=OpenList(row).stat(resource['path'])
                        if int(info.get('size',-1))==resource['size']:
                            entry=resource_entry(resource)
                            entry['name']=media.entry_name(entry['name'],bound,job['title'])
                            chosen.append(entry)
                else:
                    p=local_path(resource['path'],[config.ROOT/'downloads',config.ROOT/'library'])
                    if p.stat().st_size==resource['size']:
                        entry=resource_entry(resource)
                        entry['name']=media.entry_name(entry['name'],bound,job['title'])
                        chosen.append(entry)
            chosen=select_files(chosen,identity,ctx['expected'],job['policy'].get('quality','1080p'))
            if chosen and coverage(chosen,identity,ctx['expected']):
                if ctx.get('range_status') and not job['policy'].get('secondary_accounts'):
                    from .request_inventory import match
                    with db.tx() as c:
                        proof=match(c,job)
                    if proof and proof['complete'] and set(proof['resource_ids'])=={f['id'] for f in chosen}:
                        ctx.update(files=chosen,emby_id=proof['emby_id'],completed_by='local_inventory')
                        ctx.pop('range_status',None)
                        transition(job,'completed',100,ctx)
                        return
                ctx['files']=chosen
                transition(job,'verifying',70,ctx)
                return
        if ctx.get('manual_files'):
            ctx['files']=ctx['manual_files']
            transition(job,'uploading' if job['policy']['mode']=='upload_then_delete' else 'verifying',60,ctx)
            return
        if (identity['media_type']=='tv' and not identity.get('episode') and (not identity.get('season') or len(ctx['expected'])>1 or identity.get('episode_start'))
                and not ctx.get('selected_candidate') and not ctx.get('dian_feed_id')
                and (not job['policy'].get('collection_only') or ctx.get('fallback_episode_children'))):
            advance_episode_range(job,chosen)
            return
        titles=[job['title'],meta.get('original_title',''),meta.get('original_name',''),meta.get('_title',''),*meta.get('_aliases',[])]
        if ctx.get('dian_feed_id'):
            with db.tx() as c:
                failed=c.execute("SELECT error FROM feed_entries WHERE feed_id=%s AND state='review' LIMIT 1",(uuid.UUID(ctx['dian_feed_id']),)).fetchone()
                scan_status=c.execute("SELECT config->>'intake_scan_failure' AS failure,last_error FROM feeds WHERE id=%s",(uuid.UUID(ctx['dian_feed_id']),)).fetchone()
                missing=c.execute("SELECT 1 FROM feeds f WHERE f.id=%s AND f.config->>'intake_scan_complete'='true' AND NOT EXISTS(SELECT 1 FROM feed_entries e WHERE e.feed_id=f.id AND e.state<>'filtered') LIMIT 1",(uuid.UUID(ctx['dian_feed_id']),)).fetchone()
            if failed:raise UpstreamError('癫影分享转存需要处理，请到网盘分享记录查看错误；未重复解锁',permanent=True)
            failure=(scan_status or {}).get('failure')
            if failure=='review':raise UpstreamError('癫影分享读取需要核对：'+scan_status['last_error'],permanent=True)
            if missing:
                # A fully read collection can truthfully lack this episode.
                # Exclude only this candidate for this job and try other already
                # authorized sources. Do not retry an uncertain transfer here.
                reason='所选分享已取消或过期' if failure=='unavailable' else '该分享未确认包含目标集数'
                retry_share_source(job,reason,unavailable=failure=='unavailable');return
            transition(job,'searching',10,ctx,30);return
        from . import sources
        if ctx.get('source_retry_at') and time.time()>=ctx['source_retry_at']:
            ctx.pop('rejected_candidates',None);ctx.pop('source_retry_at',None)
        search_options={}
        if ctx.pop('refresh_stale_source',False):
            # Refresh the affected season, never force unrelated PT/RSS polls.
            search_options['refresh_dian']=True
        source_policy=job['policy']|{'_dian_existing_only':True} if ctx.get('dian_existing_only') else job['policy']
        if ctx.get('range_targets'):source_policy=source_policy|{'_range_targets':ctx['range_targets']}
        if identity.get('episode') and (ctx.get('share_fallback') or ctx.get('prefer_single_episode')):
            source_policy=source_policy|{'_prefer_single_episode':True}
        ctx.pop('_waiting_sources',None)
        ctx.pop('source_wait',None)
        # The connector cooldown may be longer than the season's result TTL.
        # Resume a pending verification without converting it to a manual selection.
        pending=ctx.get('candidate') or {}
        candidates=[]
        if (ctx.pop('resume_dian_until',0)>time.time() and not search_options
                and not ctx.get('selected_candidate') and pending.get('kind')=='cloud_share'):
            candidates=sources.resume_dian(pending,identity,titles,source_policy,ctx.get('rejected_candidates',[]))
        try:
            if not candidates:
                candidates=sources.collect(identity,job['title'],titles,sources.with_lookup(source_policy,identity,meta),ctx.get('selected_candidate'),ctx.get('rejected_candidates',[]),**search_options)
        except Deferred:
            if search_options.get('refresh_dian'):ctx['refresh_stale_source']=True
            ctx['source_wait']=True
            raise
        if (identity['media_type']=='tv' and not identity.get('episode') and identity.get('episode_start')
                and job['policy'].get('collection_only') and job['policy'].get('_subscription_id')
                and not ctx.get('selected_candidate') and not ctx.get('search_result_id')):
            # An interval subscription may prefer a single complete pack. A
            # lone episode returned by the search cannot satisfy that interval.
            candidates=[x for x in candidates if media.candidate_scope(x).get('pack')]
            if not candidates or chosen:
                ctx['fallback_episode_children']=True
                advance_episode_range(job,chosen)
                return
        if not candidates:
            ctx['_waiting_sources']=True
            note=WAITING_VERIFIED_SHARE if ctx.get('dian_existing_only') else WAITING_SOURCE
            delay=sources.next_search_delay(identity,job['title'],source_policy,ctx.get('selected_candidate'))
            raise Deferred(note,retry_after=max(delay,int(job['policy'].get('_follow_poll_seconds') or 0)))
        ctx.pop('_waiting_sources',None)
        desired=job['policy'].get('quality','2160p')
        if job['policy'].get('upgrade') and job['policy'].get('upgrade_quality'):
            candidates=[x for x in candidates if media.resolution_rank(media.quality(x['title'])['resolution'])>=media.resolution_rank(desired)]
            if not candidates:raise Deferred('尚未检索到目标高清版本，保留现有资源并等待下一轮',
                                              retry_after=sources.next_search_delay(identity,job['title'],source_policy))
        ctx['candidate']=dict(candidates[0])
        if ctx.get('dian_existing_only'):ctx['candidate']['dian_existing_only']=True
        source=sources.catalog().get(str(ctx['candidate']['source']))
        effective_mode=sources.delivery_mode(source,ctx['candidate'],job['policy'])
        if effective_mode and effective_mode!=job['policy']['mode']:
            patch={'mode':effective_mode,'delete_after_upload':effective_mode=='upload_then_delete','_storage_inherited':False}
            with db.tx() as c:
                c.execute('UPDATE jobs SET policy=policy||%s WHERE id=%s AND lease_owner=%s',(Jsonb(patch),job['id'],job['lease_owner']))
            job['policy'].update(patch)
        if ctx['candidate'].get('url'):
            ctx['candidate']['url_secret']=seal({'url':ctx['candidate'].pop('url')})
        if job['policy'].get('_subscription_id') and not ctx.get('execution_confirmed'):
            from . import subscription_dispatch,automation,subscription_windows
            with db.tx() as c:
                if not job.get('manual_window_check'):subscription_windows.check_dispatch(c,job)
                current=subscription_dispatch.current_for_job(c,job)
                if current and current!='excluded' and current!=job['policy'].get('execution_mode'):
                    job['policy']['execution_mode']=current
                    c.execute('UPDATE jobs SET policy=policy||%s WHERE id=%s AND lease_owner=%s',(Jsonb({'execution_mode':current}),job['id'],job['lease_owner']))
            if current=='excluded':
                ctx.update(subscription_scope_excluded=True,dispatch_hold=True,_resume_state='searching')
                ctx.pop('manual_run',None)
                transition(job,'blocked',0,ctx);return
            if current and ctx.get('manual_run') and current=='auto':
                ctx.pop('manual_run',None);ctx.pop('subscription_check_only',None)
                if db.system()['paused'] or not automation.in_window():
                    transition(job,'searching',0,ctx,1);return
        confirm_replacement=ctx.get('confirm_new_unlock') and not ctx['candidate'].get('dian_unlocked')
        if (job['policy'].get('execution_mode')=='manual' and not ctx.get('execution_confirmed')
                or confirm_replacement and not (ctx.get('selected_candidate') and ctx.get('execution_confirmed'))):
            ctx.update(dispatch_hold=True,_resume_state='searching',candidate_confirmation=True,selected_candidate=dict(ctx['candidate']))
            transition(job,'blocked',0,ctx)
            with db.tx() as c:emit(c,job,'searching',0,'已匹配资源，等待管理员确认执行；尚未下载或转存')
            return
        if ctx['candidate'].get('kind')=='cloud_share':
            from . import share_intake
            if job['policy']['mode']!='cloud_direct':
                raise UpstreamError('所选分享只支持云端直存；请改用云端直存或选择支持当前存储方式的下载来源',permanent=True)
            site=next((r for r in db.connectors('dianying') if str(r['id'])==ctx['candidate']['source']),None)
            if not site:raise UpstreamError('癫影网页来源已停用',permanent=True)
            choices=share_intake.account_options()
            targets=job['policy'].get('account_ids') or [site['config'].get('target_account')]
            choice=select_storage([a for a in choices if a['id'] in targets and a['native_share']],job)
            if not choice:raise UpstreamError('请为癫影任务指定已授权的115主盘，未消耗解锁额度',permanent=True)
            target=choice['id']
            if job.get('paced_intake'):
                from . import playback_intake
                with db.tx() as c:
                    playback_intake.checkpoint(c)
                    if str(target) in playback_intake.unavailable(c):
                        raise Deferred('目标盘暂时没有空闲额度，尚未解锁，稍后继续',retry_after=45)
            from .dianying import CandidateChanged,UnlockBudgetExceeded
            if ctx.get('confirm_new_unlock') and not ctx.get('execution_confirmed'):
                ctx['candidate']['dian_existing_only']=True
            try:url=adapter(site).acquire(ctx['candidate'],identity)
            except UnlockBudgetExceeded as error:
                if ctx.get('selected_candidate') or len(candidates)==1:
                    raise
                # Another candidate might already be unlocked or free. The
                # site confirmation and budgets still govern its acquisition.
                ctx['rejected_candidates']=list(dict.fromkeys([*ctx.get('rejected_candidates',[]),
                    sources.fingerprint(ctx.pop('candidate'))]))[-100:]
                ctx['source_retry_at']=int(time.time())+error.retry_after
                transition(job,'searching',0,ctx,1)
                return
            except Deferred as wait:
                ctx['source_wait']=True
                ctx['resume_dian_until']=int(time.time())+min(86400,max(60,int(wait.retry_after))+600)
                raise
            except CandidateChanged:
                ctx['refresh_stale_source']=True
                retry_share_source(job,'所选分享无法唯一复核')
                return
            bound=dict(identity)
            if identity.get('episode'):bound.update(episode_start=identity['episode'],episode_end=identity['episode'])
            result=share_intake.submit(share_intake.Intake(url=url,account_id=uuid.UUID(target),title_hint=job['title'],identity=bound),
                                       retry_empty=True)
            feed_id=result.get('id') or result.get('feed_id')
            if not feed_id:raise UpstreamError('分享队列没有返回任务凭证；未重复解锁',permanent=True)
            if result.get('skipped'):
                with db.tx() as c:
                    empty=c.execute("""SELECT 1 FROM feeds f WHERE id=%s AND config->>'intake_superseded'='true'
                      AND config->>'intake_scan_complete'='true' AND NOT EXISTS
                      (SELECT 1 FROM feed_entries WHERE feed_id=f.id AND state<>'filtered')""",(uuid.UUID(feed_id),)).fetchone()
                if empty:
                    retry_share_source(job,'同一分享目录已核实缺集，继续查找其他来源')
                    return
            with db.tx() as c:
                options={k:v for k,v in job['policy'].items() if k in ('primary_account','secondary_accounts','quality','max_size_gb')}
                options['automatic_intake']=not bool(ctx.get('manual_run'))
                options['intake_job_id']=str(job['id']);options['primary_account']=target
                options['dian_candidate']=ctx['candidate']
                options['intake_titles']=list(dict.fromkeys(t.strip() for t in titles if isinstance(t,str) and t.strip() and len(t)<=160))[:32]
                c.execute('UPDATE feeds SET manual_requested=%s,config=config||%s WHERE id=%s',(bool(ctx.get('manual_run')),Jsonb(options),uuid.UUID(feed_id)))
            ctx.update(dian_feed_id=str(feed_id),intake_storage_account=target);transition(job,'searching',10,ctx,30);return
        if job['policy']['mode']=='cloud_direct':
            raise UpstreamError('直存网盘需驱动提供官方转存/离线下载能力；当前候选为种子，未降级到本地下载',permanent=True)
        transition(job,'downloading',10,ctx)
    elif job['state']=='downloading':
        qb_rows=db.connectors('qbittorrent')
        if not qb_rows:
            raise UpstreamError('尚未配置下载器',permanent=True)
        qb=adapter(qb_rows[0])
        tag='jw-'+str(job['id'])
        torrents=qb.find(tag)
        if not torrents:
            if ctx.get('resume_download'):
                raise UpstreamError('原下载器任务已移除，保留旧文件。请选择其他来源，或在清理记录确认本地源后重新提交',permanent=True)
            with db.tx() as admission:
                admission.execute('SELECT pg_advisory_xact_lock(67922154)')
                from .automation import settings as automation_settings
                all_active=qb.api('GET','torrents/info',params={'filter':'downloading'}).json()
                active=[x for x in all_active if x.get('state') not in ('pausedDL','stoppedDL','queuedDL','error','missingFiles')]
                if len(active)>=int(automation_settings()['max_downloads']):
                    raise Deferred('下载并发达到预算，等待空闲槽位',retry_after=60)
                free=shutil.disk_usage(config.ROOT).free
                needed=job['context']['candidate']['size']
                if free-needed<float(job['policy']['min_free_gb'])*1024**3:
                    raise Deferred('磁盘低水位，下载调度已背压',retry_after=600)
                from . import sources
                rows=sources.catalog();row=rows.get(ctx['candidate']['source'])
                if not sources.eligible(row,job['policy'],rows):
                    ctx.pop('candidate',None)
                    if ctx.get('selected_candidate'):raise Deferred('手选来源暂不可下载，请更换候选或解除站点暂停',retry_after=600)
                    transition(job,'searching',5,ctx,1);return
                from . import pt_accounting
                pt_accounting.check_download(row,ctx['candidate'],rows)
                try:torrent=adapter(row).torrent(ctx['candidate'])
                except UpstreamError as e:
                    # Never switch sources after qBittorrent accepted a torrent;
                    # preserve its files and tracker obligations for manual handling.
                    if ctx.get('selected_candidate'):raise
                    ctx.setdefault('rejected_candidates',[]).append(sources.fingerprint(ctx['candidate']))
                    ctx['rejected_candidates']=ctx['rejected_candidates'][-100:]
                    ctx['source_retry_at']=int(time.time())+600
                    ctx['source_failover_note']=redacted_error(e);ctx.pop('candidate',None)
                    db.audit('source_failover','取种未下单，改用其他合规候选；下载器已有任务不会自动换源',job['id'])
                    transition(job,'searching',5,ctx,3);return
                from .adapters import torrent_payload_size
                actual_size=torrent_payload_size(torrent)
                from .capacity import admit
                admit(job,actual_size)
                if actual_size>float(job['policy']['max_size_gb'])*1024**3:
                    raise UpstreamError('实际种子文件总容量超过任务预算，未下单',permanent=True)
                if free-actual_size<float(job['policy']['min_free_gb'])*1024**3:
                    raise Deferred('实际种子容量触发磁盘低水位，未下单',retry_after=600)
                directory=config.ROOT/'downloads'/str(job['id'])
                ctx['accounting']=pt_accounting.admit(job,row,ctx['candidate'],actual_size)
                directory.mkdir(parents=True,exist_ok=True)
                qb.add(torrent,tag,str(directory),int(job['policy'].get('download_limit_kib',4096)))
                ctx['downloader_seen']=True
                transition(job,'downloading',10,ctx,30)
                return
        tor=torrents[0]
        ctx['downloader_seen']=True
        if float(tor.get('progress',0))<1 and ctx.get('candidate',{}).get('discount_until'):
            from . import pt_accounting,sources
            billing_rows=sources.catalog()
            billed=pt_accounting.billing_source(billing_rows.get(ctx['candidate']['source']),billing_rows) if ctx['candidate']['source'] in billing_rows else None
            if billed and billed['config'].get('download_cost_mode')=='free_only' and pt_accounting.estimate(billed,ctx['candidate'])['factor']:
                qb.stop(tor['hash'])
                raise Deferred('免费优惠即将结束或失效，已暂停未完成下载；源文件和保种数据保留，请调整预算后手动继续',retry_after=3600)
        if ctx.get('resume_download') and float(tor.get('progress',0))<1 and tor.get('state') in ('pausedDL','stoppedDL'):
            from . import sources
            rows=sources.catalog()
            if not sources.eligible(rows.get(ctx['candidate']['source']),job['policy'],rows):
                raise Deferred('原下载来源已暂停，等待恢复后继续已有种子',retry_after=600)
            with db.tx() as admission:
                admission.execute('SELECT pg_advisory_xact_lock(67922154)')
                from .automation import settings as automation_settings
                active=qb.api('GET','torrents/info',params={'filter':'downloading'}).json()
                if sum(x.get('state') not in ('pausedDL','stoppedDL','queuedDL','error','missingFiles') for x in active)>=int(automation_settings()['max_downloads']):
                    raise Deferred('下载并发达到预算，等待空闲槽位',retry_after=60)
                qb.start(tor['hash'])
        ctx.pop('resume_download',None)
        from .seed_sources import effective
        if float(tor.get('progress',0))>=1 and not effective(job)['seed_enabled'] and tor.get('state') not in ('stoppedUP','pausedUP'):
            qb.stop(tor['hash'])
        if tor.get('state') in ('error','missingFiles'):
            raise UpstreamError('下载器报告文件丢失或磁盘错误')
        if float(tor.get('progress',0))<1:
            transition(job,'downloading',min(55,10+int(float(tor.get('progress',0))*45)),ctx,60)
            return
        files=[]
        for f in qb.files(tor['hash']):
            if Path(f['name']).suffix.lower() not in media.VIDEO or float(f.get('progress',0))<1:
                continue
            p=local_path(str(config.ROOT/'downloads'/str(job['id'])/f['name']),[config.ROOT/'downloads'/str(job['id'])])
            if p.stat().st_size!=int(f['size']) or time.time()-p.stat().st_mtime<30:
                raise Deferred('文件尚未稳定落盘',retry_after=60)
            from . import naming
            parsed=naming.parse(f['name'])
            name=p.name
            if not parsed.get('manual_reason') and parsed.get('season') and parsed.get('episode'):
                name=naming.standard_name({'_title':job['title']},identity|{'season':parsed['season'],'episode':parsed['episode']},p.name)
            files.append({'path':str(p),'name':name,'size':p.stat().st_size,'seeding':True})
        files=select_files(files,identity,ctx['expected'],job['policy'].get('quality','1080p'))
        if not coverage(files,identity,ctx['expected']):
            # Partial season packs remain usable: import every requested episode
            # through a deduplicated child workflow, keep the parent pending.
            if files and not identity.get('episode') and not job['policy'].get('collection_only'):
                for entry in files:
                    season,episode=media.episode_number(entry['name'])
                    child_identity={k:v for k,v in identity.items() if k not in ('episode_start','episode_end')}
                    child=create_job(job['title'],child_identity|{'season':season,'episode':episode},job['policy'])
                    if child['state']=='searching':
                        with db.tx() as c:c.execute("UPDATE jobs SET context=context||%s,next_run=now() WHERE id=%s",(Jsonb({'manual_files':[entry],'manual_run':True}),child['id']))
                ctx.pop('candidate',None);ctx.pop('selected_candidate',None)
                ctx['partial_imports']=len(files)
                transition(job,'searching',60,ctx,21600)
                return
            raise UpstreamError('种子文件未覆盖指定季集；可在任务处理页核对文件并调整范围',permanent=True)
        ctx['files']=files
        ctx['seeding']=True
        transition(job,'uploading' if job['policy']['mode']=='upload_then_delete' else 'verifying',60,ctx)
    elif job['state']=='uploading':
        accounts=[x for x in db.connectors('openlist') if str(x['id']) in job['policy'].get('account_ids',[]) and not x['config'].get('read_only') and not x['config'].get('provider_capabilities',{}).get('no_upload')]
        if not accounts:
            raise UpstreamError('存储策略未选择可写网盘账号',permanent=True)
        uploaded=ctx.setdefault('uploaded',[])
        for f in ctx['files']:
            if any(x.get('source')==f['path'] for x in uploaded):
                continue
            row=select_storage(accounts,job)
            if not row:raise Deferred('所选网盘暂不可用，保留本地源等待恢复',retry_after=60)
            if not ctx.get('intake_storage_account'):
                ctx['intake_storage_account']=str(row['id'])
                transition(job,'uploading',job['progress'],ctx,1);return
            cloud=OpenList(row)
            p=local_path(f['path'],[config.ROOT/'downloads',config.ROOT/'staging'])
            staging=stage_upload(job,p,int(f['size']))
            remote=row['config'].get('root','/').rstrip('/')+'/'+safe_name(job['title'])+'/'+safe_name(p.name)
            try:
                info=cloud.stat(remote)
            except UpstreamError as e:
                if e.permanent:
                    raise
                info={}
            if not info:
                cloud.upload(staging,remote,int(job['policy'].get('upload_limit_kib',job['policy'].get('download_limit_kib',4096))))
                raise Deferred('上传请求已提交，等待远端完成后再校验',retry_after=60)
            if int(info.get('size',-1))!=p.stat().st_size:
                raise UpstreamError('远端同名文件大小不同，禁止覆盖或删本地',permanent=True)
            rid=save_resource(job,row['id'],remote,p.stat().st_size)
            uploaded.append({'id':str(rid),'connector_id':str(row['id']),'path':remote,'size':p.stat().st_size,
                             'name':p.name,'source':f['path'],'staging':str(staging)})
            transition(job,'uploading',65,ctx,10)
            return
        ctx['files']=uploaded
        transition(job,'verifying',75,ctx)
    elif job['state']=='verifying':
        refresh_file_references(job)
        if 'joined_through' in identity and (len(ctx['files'])!=1
                or not joined_episode.matches(identity,ctx['files'][0]['name'])
                or not joined_episode.matches(identity,ctx['files'][0]['path'])):
            raise UpstreamError('合并集文件名和季集范围不匹配，未覆盖原资源',permanent=True)
        if 'expected' not in ctx:
            # Explicit episodes and movies don't consult season metadata for
            # coverage. Load it at import, after the remote size check.
            simple=identity.get('media_type') in ('movie','music') or identity.get('episode')
            ctx['expected']=sorted(media.expected_episodes({} if simple else media.metadata(identity,job['title']),identity))
        for f in ctx['files']:
            if f.get('connector_id'):
                row=next(x for x in db.connectors('openlist') if str(x['id'])==f['connector_id'])
                info=_episode_stat(job,row,f['path'])
                if info.get('is_dir') or int(info.get('size',-1))!=f['size']:
                    raise UpstreamError('网盘校验失败，保留本地文件')
            else:
                p=local_path(f['path'],[config.ROOT/'downloads',config.ROOT/'library',config.ROOT/'staging'])
                if p.stat().st_size!=f['size'] or time.time()-p.stat().st_mtime<30:
                    raise Deferred('文件未稳定落盘',retry_after=60)
            f['id']=str(save_resource(job,f.get('connector_id'),f['path'],f['size'],file_name=f['name']))
        if not coverage(ctx['files'],identity,ctx['expected']):
            raise UpstreamError('资源覆盖不完整，未标记完成',permanent=True)
        transition(job,'importing',80,ctx)
    elif job['state']=='importing':
        from . import playback_intake
        from .background_budget import playback_active
        paced=job.get('paced_intake')
        relay_episode=job.get('proxy_episode')
        if not paced and playback_active():raise Deferred('播放优先，等待空闲后继续刮削和入库',retry_after=30)
        refresh_file_references(job)
        from . import library_routes
        identity.update(library_routes.apply_job(job))
        # Finalized paths with an explicit category need only the exact
        # mapping and track checks. Avoid reloading whole-season metadata
        # (and refreshing providers) on each retry. Fall back if it moved.
        codec_only=(job.get('progress') in (96,97) and ctx.get('artwork_synced')
                    and ctx.get('mapping_refreshed') and identity.get('category')
                    and identity.get('media_type') in ('movie','tv'))
        meta={} if codec_only else media.metadata(identity,job['title'])
        from . import libraries
        libraries.refresh_for_import(emby)
        library=libraries.binding(identity,meta)
        from . import duplicates
        if paced=='proxy' and not ctx.get('organized') and len(ctx.get('files',[]))==1:
            # A same-hash original can appear after queue_resource(). Leave
            # both sides untouched until duplicate verification may stat them.
            with db.tx() as c:
                twin=c.execute("""SELECT 1 FROM resources r JOIN resources other ON other.asset_key=r.asset_key
                    AND other.provider_hash=r.provider_hash AND other.size=r.size AND other.id<>r.id
                    WHERE r.id=%s AND r.provider_hash<>'' AND other.available AND other.retired_at IS NULL
                      AND (other.expires_at IS NULL OR other.expires_at>now()) AND other.emby_item_id<>''
                      AND other.identity->>'library_id' IS NOT DISTINCT FROM r.identity->>'library_id'
                    LIMIT 1""",(ctx['files'][0]['id'],)).fetchone()
            if twin:
                ctx['proxy_needs_replica_check']=True
                raise Deferred('代理播放期间保留副本，稍后核对主副文件再整理',retry_after=5)
        else:
            ctx.pop('proxy_needs_replica_check',None)
        if duplicates.before_import(job):
            cleanup_uploaded(job)
            from . import replicas
            replicas.plan_job(job)
            transition(job,'completed',100,ctx);return
        # A relay episode can have reached Emby before its artwork was ready.
        # Preserve the saved paths and finish the existing idle-only step once.
        if ctx.get('artwork_when_idle') and not relay_episode:
            if playback_active():raise Deferred('等待播放结束后补齐封面',retry_after=30)
            media.finish_proxy_artwork(job,meta)
            ctx.pop('artwork_when_idle',None)
            playback_intake.checkpoint()
        if resume_mapped_import(job,emby,library,meta):return
        if codec_only:meta=media.metadata(identity,job['title'])
        if not ctx.get('organized'):
            playback_intake.checkpoint()
            if job['policy'].get('organize_cloud'):
                from . import libraries
                for entry in ctx['files']:libraries.place_resource(job,entry,meta)
            ctx['organized']=media.organize(job,ctx['files'],meta)
            ctx['notify_when_idle']=True
            if paced=='proxy' and not relay_episode:
                # Preserve the exact paths; Emby notifications can start a
                # scan. Resume with the usual scoped notification when idle.
                transition(job,'importing',90,ctx)
                return
        if ctx.get('notify_when_idle'):
            playback_intake.checkpoint()
            notify_new_files(emby,library,ctx['organized'],ctx.get('new_episode_folders',[]))
            ctx.pop('new_episode_folders',None)
            ctx.pop('notify_when_idle',None)
            ctx['paths_notified']=True
            ctx['paths_notified_at']=int(time.time())
            transition(job,'importing',90,ctx)
            return
        organized=ctx['organized']
        if len(organized)!=len(ctx['files']) or not organized:
            raise Deferred('入库文件与整理路径数量未核实',retry_after=60)
        native_paths=set(emby_paths(organized))
        found=emby.find(identity | {'episode':None} if identity['media_type']=='tv' else identity)
        if not found:
            if not ctx.get('paths_notified'):
                notify_new_files(emby,library,organized)
                ctx['paths_notified']=True
                ctx['paths_notified_at']=int(time.time())
                transition(job,'importing',job['progress'],ctx)
                return
            if not ctx.get('waiting_new_item'):
                ctx['waiting_new_item']=True
                ctx.setdefault('paths_notified_at',int(time.time()))
                transition(job,'importing',job['progress'],ctx,8)
                return
            # Emby's file notifications are debounced. Once that first window
            # elapses, look up the exact physical folder without paging its children.
            if notify_missing_paths(emby,library,ctx,native_paths):
                raise Deferred('Emby 正在识别本次新增文件',retry_after=60)
            if paced and library and time.time()-ctx.get('paths_notified_at',0)>=60:
                # A library-root refresh cannot run during playback. Keep
                # checking the scoped notification on the paced lane instead.
                raise Deferred('播放保护中，等待 Emby 确认新增条目，仅核对本次文件',
                               retry_after=60 if paced=='proxy' else 30)
            if library and time.time()-ctx.get('paths_notified_at',0)>=60:
                refresh_import_root(emby,library,native_paths,register_new=True)
            raise Deferred('Emby 正在识别本次新增文件',retry_after=30)
        if identity['media_type']=='tv':
            try:parent=series_for_paths(found,native_paths)
            except Deferred:
                if not any(item.get('Path') and all(p.startswith(item['Path'].rstrip('/')+'/') for p in native_paths) for item in found):
                    notify_missing_paths(emby,library,ctx,native_paths)
                raise
            from .episode_lookup import lookup
            mapped=lookup(emby,parent['Id'],identity.get('season'),native_paths=native_paths)
        else:
            parent=found[0];mapped=found
        by_path={}
        for item in mapped:
            paths={item.get('Path')}|{source.get('Path') for source in item.get('MediaSources') or []}
            for path in paths & native_paths:
                if path in by_path and by_path[path]['Id']!=item['Id']:
                    raise Deferred('同一入库路径对应多个 Emby 条目，等待完成对账',retry_after=60)
                by_path[path]=item
        if len(by_path)!=len(native_paths):
            missing=native_paths-set(by_path)
            if identity['media_type']=='tv' and time.time()-ctx.get('paths_notified_at',0)>=90:
                refresh_missing_episodes(emby,parent,missing,int(identity.get('season') or 0))
            elif identity['media_type']=='movie':
                notify_missing_paths(emby,library,ctx,missing)
            raise Deferred('等待 Emby 识别已整理文件的准确路径',retry_after=60)
        if identity['media_type']=='tv':
            present={int(x.get('IndexNumber',0)) if identity.get('season') else int(x.get('ParentIndexNumber',0))*100000+int(x.get('IndexNumber',0)) for x in by_path.values()}
            if 'joined_through' in identity:
                if len(by_path)!=1 or not joined_episode.native_matches(identity,next(iter(by_path.values()))):
                    raise Deferred('等待 Emby 核实合并集的首尾集号，尚未完成映射',retry_after=120)
                present.add(int(identity['joined_through']))
            if not set(ctx['expected']).issubset(present):raise Deferred('Emby 尚未按正确季集识别本次文件',retry_after=120)
        from .emby_streams import mapped_source
        imported=[]
        with db.tx() as c:
            anchors={str(r['id']):r['anchor'] for r in c.execute("""SELECT id,
                coalesce(labels->>'strm_anchor',labels->>'replica_of') AS anchor
                FROM resources WHERE id=ANY(%s::uuid[])""",([f['id'] for f in ctx['files']],))}
        bindings=[]
        for f,path in zip(ctx['files'],organized):
            native=emby_paths([path])[0]
            match=by_path[native]
            if identity['media_type']=='movie' and not imported:parent=match
            imported.append(match)
            sources=match.get('MediaSources') or []
            source=mapped_source(sources,native,{'id':anchors.get(str(f['id'])) or f['id']})
            if sources and not source:
                notify_missing_paths(emby,library,ctx,{native})
                raise Deferred('Emby 已识别媒体但版本路径尚未核实',retry_after=60)
            bindings.append((f,match,sources,source or {}))
        with db.tx() as c:
            for f,match,sources,source in bindings:
                probe=match|{'MediaSources':[source],'MediaStreams':source.get('MediaStreams',[])} if source else match
                labels=media.native_labels(media.quality(f['name']),probe)|{'primary_source':bool(source and sources and source.get('Id')==sources[0].get('Id'))}
                item_id,source_id=str(match['Id']),str(source.get('Id') or '')
                c.execute("""UPDATE resources SET emby_item_id=%s,emby_source_id=%s,labels=(labels-'library_detached')||%s,
                  mapping_version=mapping_version+CASE WHEN emby_item_id<>%s OR emby_source_id<>%s OR labels?'library_detached' THEN 1 ELSE 0 END
                  WHERE id=%s""",(item_id,source_id,Jsonb(labels),item_id,source_id,f['id']))
        if ctx.get('emby_id') and ctx['emby_id']!=str(parent['Id']):
            for key in ('mapping_refreshed','artwork_synced','season_covers_synced','native_probed'):
                ctx.pop(key,None)
        ctx['emby_id']=str(parent['Id'])
        if identity['media_type']=='tv' and not ctx.get('season_covers_synced'):
            if relay_episode:
                ctx['season_covers_synced']=False
            else:
                media.sync_season_covers(emby,parent['Id'],identity)
                ctx['season_covers_synced']=True
        if not ctx.get('mapping_refreshed'):
            # STRM probing can precede its Emby ID mapping. Refresh only mapped
            # items once after committing the mapping, then await recognition.
            for item in imported[:100]:
                emby.api('POST','/Items/'+str(item['Id'])+'/Refresh',params={'Recursive':'false','MetadataRefreshMode':'FullRefresh','ImageRefreshMode':'Default','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
            ctx['mapping_refreshed']=True
            transition(job,'importing',95,ctx,2)
            return
        finish_import(job,emby,meta)


def notify_missing_paths(emby,library,ctx,missing):
    """Re-announce only existing unmatched files, at most twice per import."""
    now=int(time.time())
    attempts=ctx.get('path_notify_retries',0)
    if (not library or attempts>=2 or now-ctx.get('paths_notified_at',0)<90
            or attempts and now-ctx.get('path_retry_at',0)<300):return False
    files=[]
    for path in ctx.get('organized',[]):
        if emby_paths([path])[0] in missing and local_path(path,[config.ROOT/'library'],exists=False).is_file():
            files.append(path)
            if len(files)>=50:break
    if not files:return False
    ctx.update(path_notify_retries=attempts+1,path_retry_at=now)
    notify_new_files(emby,library,files)
    return True


def resume_mapped_import(job,emby,library,meta):
    """Use exact persisted native mappings instead of enumerating a whole series again."""
    from .emby_streams import mapped_source
    identity,ctx=job['identity'],job['context']
    files,paths=ctx.get('files') or [],ctx.get('organized') or []
    if (not ctx.get('mapping_refreshed') or not ctx.get('emby_id') or not library or
            identity['media_type'] not in ('movie','tv') or not files or len(files)>100 or len(files)!=len(paths)):
        return False
    ids=[uuid.UUID(str(f['id'])) for f in files]
    with db.tx() as c:
        rows={str(r['id']):r for r in c.execute('SELECT * FROM resources WHERE id=ANY(%s)',(ids,)).fetchall()}
    expected_paths=emby_paths(paths)
    if len(expected_paths)!=len(files) or not all(any(p.startswith(root.rstrip('/')+'/') for root in library['paths']) for p in expected_paths):return False
    resources=[]
    for f,path in zip(files,paths):
        row=rows.get(str(f['id']))
        if (not row or not row['available'] or row['retired_at'] or not row['verified_at'] or not row['emby_item_id']
                or not row['emby_source_id'] or row['size']!=f['size'] or row['labels'].get('library_path')!=path
                or row['labels'].get('content_changed') or row['labels'].get('library_detached')
                or any(str(row['identity'].get(k,''))!=str(identity.get(k,'')) for k in ('source','media_id','media_type'))
                or f.get('provider_hash') and f['provider_hash']!=row['provider_hash']):return False
        if not local_path(path,[config.ROOT/'library'],exists=False).is_file():return False
        resources.append(row)
    native_ids=list(dict.fromkeys(r['emby_item_id'] for r in resources))
    items={}
    data=emby.api('GET','/Items',params={'Ids':','.join(native_ids),
        'Fields':'Path,ProviderIds,MediaSources,MediaStreams','Limit':100}).json()
    items={str(x['Id']):x for x in data.get('Items',[])}
    sources={};episodes=set()
    for f,row,path in zip(files,resources,expected_paths):
        item=items.get(row['emby_item_id'],{})
        if item.get('Type')!=('Episode' if identity['media_type']=='tv' else 'Movie'):return False
        source=mapped_source(item.get('MediaSources') or [],path,row)
        if not source or source.get('Id')!=row['emby_source_id'] or path not in (item.get('Path'),source.get('Path')):return False
        if identity['media_type']=='tv':
            season,number=int(item.get('ParentIndexNumber') or 0),int(item.get('IndexNumber') or 0)
            if (not season or not number or item.get('SeriesId') and str(item['SeriesId'])!=str(ctx['emby_id'])
                    or identity.get('season') and season!=int(identity['season'])
                    or str(row['identity'].get('season'))!=str(season) or str(row['identity'].get('episode'))!=str(number)):return False
            episodes.add(number if identity.get('season') else season*100000+number)
            if row['identity'].get('joined_through')!=identity.get('joined_through'):return False
            if 'joined_through' in identity:
                if len(files)!=1 or not joined_episode.native_matches(identity,item):return False
                episodes.add(int(identity['joined_through']))
        sources[str(f['id'])]=source
    if identity['media_type']=='tv' and (not ctx.get('expected') or not set(ctx['expected']).issubset(episodes)):return False
    if identity['media_type']=='movie' and str(ctx['emby_id']) not in items:return False
    if identity['media_type']=='tv' and ctx.get('season_covers_synced') is False and not job.get('proxy_episode'):
        media.sync_season_covers(emby,ctx['emby_id'],identity)
        ctx['season_covers_synced']=True
    finish_import(job,emby,meta,sources)
    return True


def finish_import(job,emby,meta,known_sources=None):
    from .emby_streams import verified_probe,has_primary_track,AUDIO,probe_source
    from .adapters import NoMediaTracks
    from . import probe_guard
    identity,ctx=job['identity'],job['context']
    paced=(job.get('paced_intake')=='direct' or job.get('proxy_episode')) and len(ctx['files'])==1
    if not ctx.get('artwork_synced'):
        from . import artwork,automation
        if job.get('proxy_episode') and (ctx.get('artwork_when_idle') or automation.settings()['media_artwork']):
            raise Deferred('已核实 Emby 映射，等待播放结束后同步封面',retry_after=60)
        artwork.tracking(emby,ctx['emby_id'],identity,ctx['files'],meta)
        ctx['artwork_synced']=True
        if not paced or not known_sources:
            transition(job,'importing',96,ctx,1)
            return
        # The item query already returned the exact mapped source. Reuse
        # proven tracks, never start a cloud probe to finish a paced job.
    native_call=False
    for f in ctx['files']:
        with db.tx() as c:resource=c.execute("""SELECT id,connector_id,emby_item_id,emby_source_id,labels,size,provider_hash,path,mapping_version FROM resources
            WHERE id=%s AND available AND retired_at IS NULL AND verified_at IS NOT NULL
              AND labels->>'content_changed' IS DISTINCT FROM 'true'""",(f['id'],)).fetchone()
        if not resource or not resource['emby_item_id']:raise Deferred('等待文件映射提交后再探测媒体',retry_after=60)
        stored=resource['labels'].get('playback_tracks') or {}
        audio=Path(resource['path']).suffix.lower().lstrip('.') in AUDIO
        confirmed=(stored.get('source')==resource['emby_source_id'] and stored.get('bytes')==resource['size']
            and stored.get('hash','')==(resource['provider_hash'] or '') and has_primary_track(stored.get('streams'),audio=audio))
        completed=ctx.setdefault('native_probed',[])
        if confirmed:
            if f['id'] not in completed:completed.append(f['id'])
            continue
        if f['id'] in completed:completed.remove(f['id'])
        source=(known_sources or {}).get(str(f['id']))
        if not source or source.get('Id')!=resource['emby_source_id'] or not verified_probe(source,resource):
            if paced:
                transition(job,'importing',96,ctx,1)
                return
            if native_call:
                transition(job,'importing',97,ctx,1)
                return
            try:
                with probe_guard.target(resource):
                    info=emby.probe(resource['emby_item_id'],resource['emby_source_id'],resource=resource)
            except NoMediaTracks as error:
                from .media_file_check import probe_failed
                probe_failed(ctx,resource,error.safe_message)
            native_call=True
            source=probe_source(info['MediaSources'],resource)
        if not source or not (proof:=verified_probe(source,resource)):
            from .media_file_check import probe_failed
            probe_failed(ctx,resource,'Emby 返回的文件大小或音视频轨道不符')
        ctx.pop('codec_review',None)
        labels=media.native_labels({}, {'MediaSources':[source]})|{'playback_tracks':proof}
        new_source=str(source.get('Id') or resource['emby_source_id'])
        with db.tx() as c:
            changed=c.execute("""UPDATE resources SET labels=(labels-'probe_zero'-'invalid_media'-'stream_mismatch')||%s,emby_source_id=%s,
              mapping_version=mapping_version+CASE WHEN emby_source_id<>%s THEN 1 ELSE 0 END
              WHERE id=%s AND available AND retired_at IS NULL AND verified_at IS NOT NULL AND emby_item_id=%s AND emby_source_id=%s AND size=%s AND provider_hash=%s
              AND labels->>'content_changed' IS DISTINCT FROM 'true' RETURNING id""",(Jsonb(labels),new_source,new_source,f['id'],resource['emby_item_id'],resource['emby_source_id'],resource['size'],resource['provider_hash'])).fetchone()
            if not changed:raise Deferred('媒体版本在探测期间变化，请重新确认',retry_after=30)
            if new_source!=resource['emby_source_id']:
                c.execute("""UPDATE resources r SET emby_source_id=%s,mapping_version=r.mapping_version+1
                    FROM resources p WHERE p.id=%s AND r.labels->>'replica_of'=p.id::text
                    AND r.emby_item_id=%s AND r.emby_source_id=%s AND r.asset_key=p.asset_key
                    AND r.size=p.size AND r.provider_hash=p.provider_hash AND length(p.provider_hash) IN (40,64)
                    AND r.available AND r.retired_at IS NULL AND r.verified_at IS NOT NULL
                    AND NOT r.labels ?| array['content_changed','invalid_media','library_detached']""",
                    (new_source,f['id'],resource['emby_item_id'],resource['emby_source_id']))
                # The changed mappings have new versioned link keys; unrelated
                # streams must not lose their cached links during imports.
        completed.append(f['id'])
    cleanup_uploaded(job)
    from . import replicas
    replicas.plan_job(job)
    transition(job,'completed',100,ctx)

def cleanup_uploaded(job):
    ctx=job['context']
    if job['policy'].get('delete_after_upload') and job['policy']['mode']=='upload_then_delete':
        for f in ctx['files']:
            if f.get('staging') and Path(f['staging']).exists():
                row=next(x for x in db.connectors('openlist') if str(x['id'])==f['connector_id'])
                f['cleanup_result']=media.cleanup(job,f['staging'],f['path'],f['id'],OpenList(row))
            from .download_cleanup import one_file
            f['source_cleanup_result']=one_file(job,f)

def select_files(files,identity,expected,quality):
    ordered=sorted(files,key=lambda f:(media.quality(f['name'])['resolution']==quality,media.resolution_rank(media.quality(f['name'])['resolution']),f['size']),reverse=True)
    if identity['media_type']=='music':return [f for f in ordered if Path(f['name']).suffix.lower() in media.AUDIO]
    if identity['media_type'] in ('movie','music'):
        return ordered[:1]
    picked={}
    for f in ordered:
        ep=media.episode_number(f['name'])
        if ep and (not identity.get('season') or ep[0]==identity['season']) and (ep[1] if identity.get('season') else ep[0]*100000+ep[1]) in expected:
            picked.setdefault(ep,f)
    return list(picked.values())

def stop_seeding_if_disabled():
    from .seed_sources import effective,job_for
    for row in db.connectors('qbittorrent'):
        qb=adapter(row)
        for item in qb.api('GET','torrents/info',params={'filter':'completed'}).json():
            if item.get('state') in ('stoppedUP','pausedUP'):continue
            if not any(t.strip().startswith('jw-') for t in str(item.get('tags','')).split(',')):continue
            try:job=job_for(item)
            except Exception:job=None
            if effective(job)['seed_enabled'] if job else (config.DEFAULT_POLICY|db.setting('policy',{}))['seed_enabled']:continue
            qb.stop(item['hash'])
            db.audit('seeding','已按全局及单种子策略停止保种，是否清理由独立保留源策略决定',row['id'])


def stop_owned_download(job):
    if not job['context'].get('candidate'):return
    rows=db.connectors('qbittorrent')
    if not rows:raise UpstreamError('请恢复下载器连接以暂停本任务下载；已有文件保留',retry_after=600)
    qb=adapter(rows[0])
    for torrent in qb.find('jw-'+str(job['id'])):
        qb.stop(torrent['hash'])

def stage_upload(job,source,expected):
    """Copy atomically; a crashed previous copy must never become an upload source."""
    import os
    info=source.stat()
    if info.st_size!=expected or time.time()-info.st_mtime<30:raise Deferred('下载源尚未稳定或大小变化，未执行上传',retry_after=60)
    directory=config.ROOT/'staging'/str(job['id'])
    directory.mkdir(parents=True,exist_ok=True)
    staging=directory/source.name
    if staging.exists():
        local_path(staging,[config.ROOT/'staging'])
        if staging.stat().st_nlink!=1:raise UpstreamError('上传暂存与其他文件存在硬链接，停止覆盖',permanent=True)
        if staging.stat().st_size==expected:return staging
    if shutil.disk_usage(config.ROOT).free-expected<float(job['policy']['min_free_gb'])*1024**3:raise Deferred('暂存空间不足，保留下载源',retry_after=600)
    temporary=directory/(source.name+'.copying')
    if temporary.exists():
        local_path(temporary,[config.ROOT/'staging'])
        if temporary.stat().st_nlink!=1:raise UpstreamError('暂存复制路径异常',permanent=True)
    with source.open('rb') as original,temporary.open('wb') as copied:
        while chunk:=original.read(1024*1024):copied.write(chunk)
        copied.flush();os.fsync(copied.fileno())
    after=source.stat()
    if (info.st_ino,info.st_size,info.st_mtime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns) or temporary.stat().st_size!=expected:raise Deferred('暂存复制期间源文件改变，保留源文件并重试',retry_after=60)
    with temporary.open('rb') as copied:os.fsync(copied.fileno())
    temporary.replace(staging)
    return staging

def coverage(files, identity, expected):
    if identity['media_type'] in ('movie','music'):
        return bool(files)
    if 'joined_through' in identity:
        return (len(files)==1 and joined_episode.matches(identity,files[0]['name'])
                and set(expected)==set(joined_episode.numbers(identity)))
    return bool(expected) and set(expected).issubset({ep[1] if identity.get('season') else ep[0]*100000+ep[1] for f in files if (ep:=media.episode_number(f['name'])) and (not identity.get('season') or ep[0]==int(identity['season']))})

def resource_entry(r):
    name=Path(r['path']).name
    if (r.get('labels') or {}).get('disc_image'):
        from .disc import projection
        if view:=projection(r):name=str(Path(name).with_suffix('.'+view['extension']))
    return {'id':str(r['id']),'connector_id':str(r['connector_id']) if r['connector_id'] else None,'path':r['path'],'size':r['size'],'name':name,'provider_hash':r.get('provider_hash','')}

def refresh_file_references(job):
    """Follow a verified relocation by resource UUID, never by guessed filename.

    Independent import/reconciliation can organize Inbox while an older job is
    waiting. Keep cleanup's local source/staging receipts, but use the current
    same-account, same-identity, same-size resource for subsequent cloud checks.
    """
    for entry in job['context'].get('files',[]):
        if not entry.get('id') or not entry.get('connector_id'):continue
        with db.tx() as c:r=c.execute('SELECT * FROM resources WHERE id=%s',(entry['id'],)).fetchone()
        if r and r['labels'].get('superseded_path'):
            raise UpstreamError('文件已换版，旧任务不可继续使用原路径',permanent=True)
        if not r or not r['available'] or r['retired_at']:continue
        if str(r['connector_id'])!=str(entry['connector_id']) or r['size']!=entry['size'] or r['labels'].get('content_changed'):
            raise Deferred('资源内容或账号已变化，保留原任务待核对；不沿用旧路径',retry_after=300)
        identity=job['identity']
        if any(str(identity.get(k,''))!=str(r['identity'].get(k,'')) for k in ('source','media_id','media_type')):
            raise Deferred('资源资料身份已变更，请核对原任务；未覆盖新资料',retry_after=300)
        if (any(identity.get(k) and identity[k]!=r['identity'].get(k) for k in ('season','episode'))
                or identity.get('joined_through')!=r['identity'].get('joined_through')):
            raise Deferred('资源季集已变更，请核对任务范围；未使用其他剧集',retry_after=300)
        if entry.get('provider_hash') and entry['provider_hash']!=r['provider_hash']:
            raise Deferred('资源强散列已变更，未沿用旧校验凭证',retry_after=300)
        if entry['path']!=r['path']:
            entry['path']=r['path']
            if not r['labels'].get('disc_image'):entry['name']=Path(r['path']).name
        if r['provider_hash']:entry['provider_hash']=r['provider_hash']

def save_resource(job, connector_id, path, size, *, file_name=None):
    identity=dict(job['identity'])
    if identity.get('media_type')=='tv':
        # A verified file's normalized name identifies its episode even when
        # the provider keeps a bare number or a different original filename.
        ep=media.episode_number(file_name or Path(path).name)
        if ep:
            identity=media.season_identity(identity,ep[0])
            identity={k:v for k,v in identity.items() if k not in ('episode_start','episode_end')}
            identity['episode']=ep[1]
    key=media.asset_key(identity)
    labels=media.quality(path)
    # The resource commit precedes transition() persisting the verified file
    # list. Reserve this exact resource across that gap, including multi-file
    # requests. A finished job ID no longer blocks intake.
    if connector_id and job.get('id') and not (job.get('context') or {}).get('automatic_origin'):
        labels={**labels,'intake_job_id':str(job['id'])}
    with db.tx() as c:
        # Use the existing resource_location index for both cloud and local
        # files. Keep the exact nullable owner check for the zero UUID case.
        old=c.execute("""SELECT id FROM resources
              WHERE COALESCE(connector_id,'00000000-0000-0000-0000-000000000000'::uuid)
                  = COALESCE(%s::uuid,'00000000-0000-0000-0000-000000000000'::uuid)
                AND path=%s AND connector_id IS NOT DISTINCT FROM %s::uuid""",
              (connector_id,path,connector_id)).fetchone()
        if old:
            c.execute('UPDATE resources SET asset_key=%s,identity=%s,labels=labels||%s,size=%s,available=true,missing_since=NULL,verified_at=now(),mapping_version=mapping_version+1,updated_at=now() WHERE id=%s',
                      (key,Jsonb(identity),Jsonb(labels),size,old['id']))
            return old['id']
        rid=uuid.uuid4()
        c.execute('INSERT INTO resources(id,asset_key,connector_id,path,size,identity,labels,verified_at) VALUES(%s,%s,%s,%s,%s,%s,%s,now())',
                  (rid,key,connector_id,path,size,Jsonb(identity),Jsonb(labels)))
        return rid

def work_once(owner,manual_only=False,foreground_only=False,*,stage_limits=None):
    from . import probe_guard
    job=claim(owner,manual_only,foreground_only,**({'stage_limits':stage_limits} if stage_limits else {}))
    if not job:
        return False
    stop=threading.Event()
    thread=threading.Thread(target=heartbeat,args=(job,stop),daemon=True)
    thread.start()
    token=probe_guard.job_id.set(job['id'])
    try:
        from .task_priority import operation
        with operation(not job.get('paced_intake') and (job['foreground'] or job['context'].get('share_origin',False))):
            step(job)
    except Exception as e:
        permanent=isinstance(e,UpstreamError) and e.permanent
        attempt=job['attempt']+(0 if isinstance(e,Deferred) else 1)
        failed=attempt>=job['max_attempts']
        state='failed' if failed else 'blocked' if permanent else job['state']
        job['context']['_resume_state']=job['state']
        from . import task_retry
        delay=task_retry.schedule(job,e,attempt)
        if job['context']['retry_schedule']['kind']!='daily_rollover':
            delay+=random.randint(0,3 if job['foreground'] else 15)
        msg=redacted_error(e)
        if job['context']['retry_schedule']['kind']=='daily_rollover':
            msg+='；今日连续 3 次预算不足，次日自动复查'
        with db.tx() as c:
            updated=c.execute("UPDATE jobs SET state=%s,last_error=%s,attempt=%s,next_run=now()+%s*interval '1 second',context=%s,updated_at=now() WHERE id=%s AND lease_owner=%s",(state,msg,attempt,delay,Jsonb(job['context']),job['id'],owner))
            if updated.rowcount and failed:
                emit(c,job,'failed',job['progress'],msg)
            elif updated.rowcount and state=='searching' and (msg in (WAITING_VERIFIED_SHARE,WAITING_SOURCE) or job['context'].get('source_wait')) and job['last_error']!=msg:
                emit(c,job,state,job['progress'],msg)
            from .observability import error
            error('task',e,job['id'],conn=c)
    finally:
        probe_guard.job_id.reset(token)
        stop.set()
        thread.join(timeout=1)
        with db.tx() as c:
            c.execute('UPDATE jobs SET lease_owner=NULL,lease_until=NULL WHERE id=%s AND lease_owner=%s',(job['id'],owner))
    return True
