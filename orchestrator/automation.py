"""Bounded automation controls shared by the Lite web interface."""
import threading
import time
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field,field_validator
from psycopg.types.json import Jsonb
from . import db,recognition

SCAN_PAGE_DEFAULT=100
SCAN_PAGE_MIN=20
SCAN_PAGE_MAX=200
intake_wake=threading.Event()

UNMAPPED=f"""available AND retired_at IS NULL AND emby_item_id='' AND connector_id IS NOT NULL
    AND id IN (SELECT n.id FROM resource_search_names n WHERE {recognition.QUEUE_SCOPE})"""
FILE_CHANGED="""labels->'automation_snapshot' IS DISTINCT FROM jsonb_build_array(path,size,provider_hash,identity,%s::int)"""
# Hash the active identifiers once. Keep stale, missing and malformed links
# eligible for re-evaluation instead of casting untrusted label text to UUID.
IMPORT_ACTIVE="""coalesce(resources.labels->>'intake_job_id','') IN
    (SELECT j.id::text FROM jobs j WHERE NOT j.cancel_requested AND j.state NOT IN ('completed','failed','cancelled'))"""
RETRY_READY="""coalesce((labels->>'automation_retry_at')::bigint,0)<extract(epoch FROM now())"""

DEFAULTS={'auto_import':False,'scan_enabled':True,'window_enabled':True,'scan_window_start':0,'scan_window_end':24,'scan_spacing_seconds':30,'scan_pages_per_hour':120,'scan_page_size':SCAN_PAGE_DEFAULT,'scan_seconds':21600,'rss_seconds':900,'api_seconds':21600,'max_downloads':1,'people_images':False,'people_budget_mib':32,'media_artwork':True,'rich_metadata':True,'task_retry_minutes':10,'dashboard_thumbnails':True}

def settings():return DEFAULTS|{'workflow_concurrency':1,'recognition_concurrency':1,'transfer_concurrency':1,'codec_concurrency':1,'max_downloads':int(db.setting('policy',{}).get('max_active',2))}|db.setting('automation',{})

class Settings(BaseModel):
    background_concurrency:int=Field(default=1,ge=1,le=8)
    workflow_concurrency:int=Field(default=1,ge=1,le=8)
    recognition_concurrency:int=Field(default=1,ge=1,le=6)
    transfer_concurrency:int=Field(default=1,ge=1,le=4)
    search_concurrency:int|None=Field(default=None,ge=1,le=8)
    verify_concurrency:int|None=Field(default=None,ge=1,le=8)
    import_concurrency:int|None=Field(default=None,ge=1,le=8)
    codec_concurrency:int=Field(default=1,ge=1,le=3,strict=True)
    auto_import:bool=False
    scan_enabled:bool=True
    window_enabled:bool=True
    people_images:bool=False
    media_artwork:bool=True
    rich_metadata:bool=True
    people_budget_mib:int=Field(default=32,ge=1,le=16384)
    scan_window_start:int=Field(default=0,ge=0,le=23)
    scan_window_end:int=Field(default=24,ge=0,le=24)
    scan_spacing_seconds:int=Field(default=30,ge=15,le=3600)
    scan_pages_per_hour:int=Field(default=120,ge=1,le=120)
    scan_page_size:int=Field(default=SCAN_PAGE_DEFAULT,ge=SCAN_PAGE_MIN,le=SCAN_PAGE_MAX)
    index_max_dirs:int|None=Field(default=None,strict=True)
    scan_seconds:int=Field(default=21600,ge=3600,le=604800)
    rss_seconds:int=Field(default=900,ge=600,le=604800)
    api_seconds:int=Field(default=21600,ge=3600,le=604800)
    max_downloads:int=Field(default=1,ge=1,le=4)
    task_retry_minutes:int=Field(default=10,ge=1,le=10080)
    dashboard_thumbnails:bool=True

    @field_validator('index_max_dirs')
    @classmethod
    def directory_limit(cls,value):
        from .scan_schedule import validate_directory_limit
        return None if value is None else validate_directory_limit(value)

def snapshot(row):return [row['path'],row['size'],row['provider_hash'],row['identity']]

def in_window(cfg=None,hour=None):
    cfg=cfg or settings()
    if not cfg['window_enabled']:return True
    if hour is None:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        hour=datetime.now(ZoneInfo(db.system().get('timezone','Asia/Shanghai'))).hour
    start,end=cfg['scan_window_start'],cfg['scan_window_end']
    return start==end or (start<=hour<end if start<end else hour>=start or hour<end)

def one(expedite=False):
    from . import playback_intake
    from .background_budget import busy
    from .disc_policy import mode as disc_mode
    from .queue_capacity import configured
    if busy():return False
    cfg=settings()
    if not cfg['auto_import'] or db.system()['paused'] or not in_window(cfg):return False
    if not expedite and time.time()-db.setting('automation_last_submit',0)<60:return False
    with db.tx() as c:
        from .task_priority import follow_active
        playback=playback_intake.decision(c)
        paced=playback['mode']!='idle'
        if (playback_intake.following(c) if paced else follow_active(c)):
            intake_wake.set()
            return False
        c.execute('SELECT pg_advisory_xact_lock(67922151)')
        if c.execute("SELECT 1 FROM resource_automation WHERE state IN ('queued','running')").fetchone():return False
        if paced:
            if playback['mode']=='hold':return False
            # Only enqueue here. Claiming still requires the shared paced
            # lease, so the minute tick cannot override a 30/60s cooldown.
            rows=c.execute(f"""SELECT i.id FROM intake_readiness i JOIN resource_search_names n USING(id)
                WHERE NOT i.disc AND NOT n.cloud_iso AND {recognition.QUEUE_SCOPE}
                  AND coalesce(i.retry_at,0)<extract(epoch FROM now())
                  AND NOT EXISTS(SELECT 1 FROM resources r WHERE r.id=i.id AND r.labels?'automation_wait_idle')
                  AND i.snapshot_version IS DISTINCT FROM to_jsonb(%s::int)
                  AND i.linked_job NOT IN (SELECT id::text FROM job_workset WHERE NOT cancel_requested)
                LIMIT 4""",(recognition.RECOGNITION_VERSION,)).fetchall()
            if not rows:
                from . import review_recovery
                return review_recovery.enqueue(c,1,paced=True)
        else:
            rows=c.execute(f"""SELECT id FROM resources WHERE {UNMAPPED} AND (%s OR NOT labels?'disc_image')
              AND ({RETRY_READY}) AND ({FILE_CHANGED}) AND NOT ({IMPORT_ACTIVE})
              ORDER BY (labels?'disc_image'),updated_at LIMIT 100""",(disc_mode()=='process',recognition.RECOGNITION_VERSION)).fetchall()
        if not rows:
            from . import review_recovery
            return review_recovery.enqueue(c,configured(cfg)['recognition_concurrency'])
    lanes=1 if paced else configured(cfg)['recognition_concurrency'];submitted=False
    for index in range(lanes):
        part=rows[index::lanes]
        if not part:continue
        result=recognition.submit(recognition.AutoOrganize(ids=[r['id'] for r in part]),automatic=True)
        if result.get('id') and not result.get('skipped'):
            submitted=True;db.audit('auto_import','增量索引已发现新文件或身份变化，提交安全识别与入库',result['id'],{'count':len(part)})
    if submitted:db.save_setting('automation_last_submit',int(time.time()))
    return submitted

def intake_status(cfg, queue):
    from .review_recovery import KEY as recovery_key
    from . import playback_intake
    from .disc_policy import mode as disc_mode
    system=db.system()
    from .task_priority import follow_active
    allow_disc=disc_mode()=='process'
    allowed_window=in_window(cfg)
    with db.tx() as c:
        counts=c.execute("""WITH pending AS (SELECT snapshot_version IS DISTINCT FROM to_jsonb(%s::int) AS changed,
            linked_job IN (SELECT id::text FROM jobs WHERE NOT cancel_requested
                AND state NOT IN ('completed','failed','cancelled')) AS in_job,
            coalesce(retry_at,0)<extract(epoch FROM now()) AS ready,disc,recognition,retry_at FROM intake_readiness
              WHERE id IN (SELECT n.id FROM resource_search_names n WHERE (n.pending OR n.unmatched)
                AND (n.expires_at IS NULL OR n.expires_at>now()))),
            available AS (SELECT * FROM pending WHERE %s OR NOT disc)
            SELECT count(*) FILTER (WHERE changed AND NOT in_job AND ready) AS eligible,
                count(*) FILTER (WHERE NOT changed AND recognition='manual') AS review,
                (SELECT value - 'cursor' - 'trials' FROM settings WHERE key=%s) AS review_recovery,
                count(*) FILTER (WHERE changed AND NOT in_job AND NOT ready) AS waiting,
                min(retry_at) FILTER (WHERE changed AND NOT in_job AND NOT ready) AS retry_at,
                (SELECT count(*) FROM pending)-(SELECT count(*) FROM available) AS excluded_discs,
                (SELECT count(*) FROM job_workset WHERE state='blocked' AND NOT cancel_requested AND automatic) AS blocked,
                (SELECT count(*) FROM resource_automation WHERE state IN ('queued','running')
                  AND options->>'automatic'='true') +
                (SELECT count(*) FROM job_workset WHERE state IN ('verifying','scraping','importing')
                  AND NOT cancel_requested AND automatic) AS queued
            FROM available""",(recognition.RECOGNITION_VERSION,allow_disc,recovery_key)).fetchone()
        playback=playback_intake.status(c,queue=queue,cfg=cfg,paused=system['paused'])
        if system['paused']:state='paused'
        elif not cfg['auto_import']:state='disabled'
        elif not allowed_window:state='outside_window'
        elif queue['stale']:state='worker_stale'
        elif playback['mode']=='hold':state='playback_priority'
        elif playback['mode']=='idle' and follow_active(c):state='follow_priority'
        elif playback['mode']!='idle':state='playback_paced'
        elif counts['queued']:state='processing'
        elif counts['eligible']:state='ready'
        elif counts['waiting']:state='retry'
        elif counts['review'] or counts['blocked']:state='review'
        elif not cfg['scan_enabled']:state='scan_disabled'
        else:state='idle'
    return counts|{'state':state,'directory_limit':system['index_max_dirs'],'playback':playback,
                   'last_submit':db.setting('automation_last_submit',0)}


def install(app,admin):
    @app.get('/api/automation/activity',dependencies=[Depends(admin)])
    def activity():
        from . import queue_capacity
        cfg=settings()
        queue=queue_capacity.snapshot(cfg)
        return queue|{'intake':intake_status(cfg,queue)}

    @app.get('/api/automation/settings',dependencies=[Depends(admin)])
    def edit_settings():
        return {'settings':settings()|{'index_max_dirs':db.system()['index_max_dirs']}}

    @app.get('/api/automation/alerts',dependencies=[Depends(admin)])
    def alerts():
        from . import attention
        return attention.snapshot()

    @app.get('/api/automation',dependencies=[Depends(admin)])
    def view(summary:bool=False):
        from . import queue_capacity,people
        cfg=settings()
        with db.tx() as c:
            cursors=c.execute('SELECT count(*) AS directories,min(last_success) AS oldest_success,max(last_success) AS newest_success,min(next_run) AS next_run,count(*) FILTER (WHERE failures>0) AS failed FROM index_cursors').fetchone()
            accounts=c.execute("""SELECT a.id,a.name,(a.config->'index_limits'->>'directory_limit')::int AS directory_limit,
                count(i.path) AS directories,min(i.next_run) AS next_run,max(i.last_success) AS last_success,
                count(*) FILTER (WHERE i.failures>0) AS failed FROM connectors a LEFT JOIN index_cursors i ON i.connector_id=a.id
                WHERE a.kind='openlist' AND a.enabled GROUP BY a.id ORDER BY a.name""").fetchall()
        system=db.system()
        if summary:
            return {'settings':cfg|{'index_max_dirs':system['index_max_dirs']},'accounts':accounts,'paused':system['paused']}
        from . import attention
        alerts=attention.snapshot()
        queue=queue_capacity.snapshot(cfg)
        return {'settings':cfg|{'index_max_dirs':system['index_max_dirs']},'queue':queue|{'intake':intake_status(cfg,queue)},'storage':people.capacity(),'index':cursors,'accounts':accounts,'paused':system['paused'],'last_submit':db.setting('automation_last_submit',0),'alert':db.setting('automation_last_alert',{}),'alerts':alerts['items'],'alerts_total':alerts['total']}
    @app.put('/api/automation',dependencies=[Depends(admin)])
    def save(body:Settings):
        from .people import POLICY_KEY
        from . import scan_schedule
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922157)')
            previous=c.execute("SELECT value FROM settings WHERE key='automation' FOR UPDATE").fetchone()
            c.execute("INSERT INTO settings(key,value) VALUES('automation',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(Jsonb(body.model_dump(exclude={'index_max_dirs'})),))
            if bool(previous and previous['value'].get('people_images'))!=body.people_images:
                c.execute("DELETE FROM settings WHERE key=%s OR key LIKE 'people_queue:%%'",(POLICY_KEY,))
            if (previous['value'].get('task_retry_minutes',10) if previous else 10)!=body.task_retry_minutes:
                from .task_retry import reschedule
                reschedule(c,body.task_retry_minutes)
            changes={'index_interval':body.scan_seconds}
            if body.index_max_dirs is not None:changes['index_max_dirs']=body.index_max_dirs
            scan_schedule.save_system(c,changes)
            if body.scan_seconds<(previous['value'].get('scan_seconds',DEFAULTS['scan_seconds']) if previous else DEFAULTS['scan_seconds']):
                c.execute("""UPDATE index_cursors SET next_run=least(next_run,now()+%s*interval '1 second')
                    WHERE page=1 AND failures=0 AND last_error='' AND coalesce(lease_until,'-infinity')<=now()""",(body.scan_seconds,))
        db.save_setting('policy',db.setting('policy',{})|{'max_active':body.max_downloads})
        with db.tx() as c:
            c.execute("UPDATE jobs SET next_run=now() WHERE state='downloading' AND last_error LIKE '下载并发达到预算%%' AND archived_at IS NULL")
        db.audit('automation_settings','自动入库、检查间隔和运行时下载并发已更新；不恢复取消任务')
        if body.auto_import and not (previous and previous['value'].get('auto_import')):intake_wake.set()
        return {'ok':True}

