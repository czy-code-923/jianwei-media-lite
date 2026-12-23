"""Bounded automation controls shared by the Lite web interface."""
import time
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from . import db,recognition

DEFAULTS={'auto_import':False,'scan_enabled':True,'window_enabled':True,'scan_window_start':0,'scan_window_end':24,'scan_spacing_seconds':30,'scan_pages_per_hour':120,'scan_seconds':21600,'rss_seconds':900,'api_seconds':21600,'max_downloads':1,'people_images':False,'people_budget_mib':32,'media_artwork':True,'rich_metadata':True,'task_retry_minutes':10,'dashboard_thumbnails':True}

def settings():return DEFAULTS|{'workflow_concurrency':1,'recognition_concurrency':1,'transfer_concurrency':1,'max_downloads':int(db.setting('policy',{}).get('max_active',2))}|db.setting('automation',{})

class Settings(BaseModel):
    background_concurrency:int=Field(default=1,ge=1,le=8)
    workflow_concurrency:int=Field(default=1,ge=1,le=8)
    recognition_concurrency:int=Field(default=1,ge=1,le=6)
    transfer_concurrency:int=Field(default=1,ge=1,le=4)
    search_concurrency:int|None=Field(default=None,ge=1,le=8)
    verify_concurrency:int|None=Field(default=None,ge=1,le=8)
    import_concurrency:int|None=Field(default=None,ge=1,le=8)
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
    scan_seconds:int=Field(default=21600,ge=3600,le=604800)
    rss_seconds:int=Field(default=900,ge=600,le=604800)
    api_seconds:int=Field(default=21600,ge=3600,le=604800)
    max_downloads:int=Field(default=1,ge=1,le=4)
    task_retry_minutes:int=Field(default=10,ge=1,le=10080)
    dashboard_thumbnails:bool=True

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

def one():
    from .background_budget import busy,playback_active
    from .disc_policy import mode as disc_mode
    if busy() or playback_active():return False
    cfg=settings()
    if not cfg['auto_import'] or db.system()['paused'] or not in_window(cfg):return False
    if time.time()-db.setting('automation_last_submit',0)<60:return False
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922151)')
        if c.execute("SELECT 1 FROM resource_automation WHERE state IN ('queued','running')").fetchone():return False
        rows=c.execute("""SELECT * FROM resources WHERE available AND retired_at IS NULL AND emby_item_id=''
          AND connector_id IS NOT NULL AND (%s OR NOT labels?'disc_image')
          AND coalesce((labels->>'automation_retry_at')::bigint,0)<extract(epoch FROM now()) AND (labels->'automation_snapshot' IS DISTINCT FROM jsonb_build_array(path,size,provider_hash,identity,%s::int))
          AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id::text=resources.labels->>'intake_job_id'
              AND NOT j.cancel_requested AND j.state NOT IN ('completed','failed','cancelled'))
          ORDER BY (labels?'disc_image'),updated_at LIMIT 100""",(disc_mode()=='process',recognition.RECOGNITION_VERSION)).fetchall()
    db.save_setting('automation_last_submit',int(time.time()))
    if not rows:return False
    from .queue_capacity import configured
    lanes=configured(cfg)['recognition_concurrency'];submitted=False
    for index in range(lanes):
        part=rows[index::lanes]
        if not part:continue
        result=recognition.submit(recognition.AutoOrganize(ids=[r['id'] for r in part]),automatic=True)
        if result.get('id'):
            submitted=True;db.audit('auto_import','增量索引已发现新文件或身份变化，提交安全识别与入库',result['id'],{'count':len(part)})
    return submitted

def install(app,admin):
    @app.get('/api/automation/activity',dependencies=[Depends(admin)])
    def activity():
        from . import queue_capacity
        return queue_capacity.snapshot(settings())

    @app.get('/api/automation',dependencies=[Depends(admin)])
    def view():
        from . import queue_capacity,people
        with db.tx() as c:
            cursors=c.execute('SELECT count(*) AS directories,min(last_success) AS oldest_success,max(last_success) AS newest_success,min(next_run) AS next_run,count(*) FILTER (WHERE failures>0) AS failed FROM index_cursors').fetchone()
            accounts=c.execute("SELECT a.id,a.name,count(i.path) AS directories,min(i.next_run) AS next_run,max(i.last_success) AS last_success,count(*) FILTER (WHERE i.failures>0) AS failed FROM connectors a LEFT JOIN index_cursors i ON i.connector_id=a.id WHERE a.kind='openlist' AND a.enabled GROUP BY a.id,a.name ORDER BY a.name").fetchall()
        from . import attention
        alerts=attention.snapshot()
        return {'settings':settings(),'queue':queue_capacity.snapshot(settings()),'storage':people.capacity(),'index':cursors,'accounts':accounts,'paused':db.system()['paused'],'last_submit':db.setting('automation_last_submit',0),'alert':db.setting('automation_last_alert',{}),'alerts':alerts['items'],'alerts_total':alerts['total']}
    @app.put('/api/automation',dependencies=[Depends(admin)])
    def save(body:Settings):
        from .people import POLICY_KEY
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922157)')
            previous=c.execute("SELECT value FROM settings WHERE key='automation' FOR UPDATE").fetchone()
            c.execute("INSERT INTO settings(key,value) VALUES('automation',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(Jsonb(body.model_dump()),))
            if bool(previous and previous['value'].get('people_images'))!=body.people_images:
                c.execute("DELETE FROM settings WHERE key=%s OR key LIKE 'people_queue:%%'",(POLICY_KEY,))
            if (previous['value'].get('task_retry_minutes',10) if previous else 10)!=body.task_retry_minutes:
                from .task_retry import reschedule
                reschedule(c,body.task_retry_minutes)
        db.save_setting('policy',db.setting('policy',{})|{'max_active':body.max_downloads})
        db.save_setting('system',db.system()|{'index_interval':body.scan_seconds})
        with db.tx() as c:
            c.execute("UPDATE index_cursors SET next_run=least(next_run,now()+%s*interval '1 second')",(body.scan_seconds,))
            c.execute("UPDATE jobs SET next_run=now() WHERE state='downloading' AND last_error LIKE '下载并发达到预算%%' AND archived_at IS NULL")
        db.audit('automation_settings','自动入库、检查间隔和运行时下载并发已更新；不恢复取消任务')
        return {'ok':True}

