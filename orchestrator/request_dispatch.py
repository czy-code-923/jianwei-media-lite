"""Approval remains upstream; this policy only gates local dispatch."""
from typing import Literal
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from . import db,tracking,sources
import uuid
from .subscription_dispatch import Quality

class Policy(BaseModel):
    mode:Literal['auto','manual']='auto'
    hold_unstarted:bool=False
    reconcile_enabled:bool=True
    reconcile_seconds:int=Field(default=120,ge=60,le=3600)
    source_mode:Literal['auto','prefer','only']|None=None
    site_ids:list[str]|None=Field(default=None,max_length=100)
    apply_unstarted:bool=False
    release_waiting:bool=False
    storage_mode:Literal['local','cloud_direct','upload_then_delete']|None=None
    storage_accounts:list[uuid.UUID]|None=Field(default=None,max_length=30)
    quality:Quality|None=None

def install(app,admin):
    @app.get('/api/tracking/dispatch',dependencies=[Depends(admin)])
    def current():
        return tracking.dispatch_policy()

    @app.put('/api/tracking/dispatch',dependencies=[Depends(admin)])
    def save(body:Policy):
        if body.hold_unstarted and body.mode!='manual':raise HTTPException(400,'仅等待操作模式可将尚未执行的求片放入等待区')
        if body.release_waiting and body.mode!='auto':raise HTTPException(400,'只有自动执行模式可放行既有等待求片')
        held=0
        with db.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended('request-dispatch-policy',0))")
            previous=tracking.dispatch_policy()
            selection=sources.normalize({k:previous[k] for k in ('source_mode','site_ids')}|body.model_dump(include={'source_mode','site_ids'},exclude_none=True))
            rows=sources.catalog()
            if any(sid not in rows or rows[sid]['config'].get('deleted') or rows[sid]['config'].get('deleting') for sid in selection['site_ids']):raise HTTPException(409,'所选下载来源已移除，请刷新后重新选择')
            storage={k:previous[k] for k in ('storage_mode','storage_accounts')}|body.model_dump(mode='json',include={'storage_mode','storage_accounts'},exclude_unset=True)
            from .share_intake import account_options
            accounts=list(dict.fromkeys(storage['storage_accounts'] or []))
            if set(accounts)-{row['id'] for row in account_options()}:raise HTTPException(400,'所选网盘不可写或已停用，请刷新后重选')
            storage['storage_accounts']=accounts if storage['storage_mode']!='local' else []
            quality=body.quality or previous['quality']
            c.execute('INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()',('request_dispatch',Jsonb({'mode':body.mode,'reconcile_enabled':body.reconcile_enabled,'reconcile_seconds':body.reconcile_seconds,'quality':quality,**selection,**storage})))
            changed=[]
            if body.apply_unstarted:
                from . import config
                defaults=config.DEFAULT_POLICY|db.setting('policy',{})|tracking.request_storage(storage)
                update=selection|{k:defaults[k] for k in ('mode','account_ids','primary_account','secondary_accounts','_request_pt_upload') if k in defaults}|{'quality':quality,'_prefer_large_release':True}
                changed=c.execute("UPDATE jobs j SET policy=policy||%s,updated_at=now() WHERE (state='searching' OR state='blocked' AND context->>'dispatch_hold'='true' AND coalesce(context->>'_resume_state','searching')='searching') AND progress=0 AND archived_at IS NULL AND NOT cancel_requested AND NOT(context ?| array['candidate','selected_candidate','torrent_hash','dian_feed_id']) AND (lease_until IS NULL OR lease_until<now()) AND EXISTS(SELECT 1 FROM requests r WHERE r.job_id=j.id AND r.status IN ('accepted','downloading')) RETURNING id",(Jsonb(update),)).fetchall()
            if body.hold_unstarted:
                held=c.execute("UPDATE jobs j SET state='blocked',context=context||'{\"dispatch_hold\":true,\"_resume_state\":\"searching\"}',updated_at=now() WHERE state='searching' AND progress=0 AND archived_at IS NULL AND NOT cancel_requested AND NOT(context ? 'candidate') AND (lease_until IS NULL OR lease_until<now()) AND EXISTS(SELECT 1 FROM requests r WHERE r.job_id=j.id AND r.status IN ('accepted','downloading')) RETURNING *").fetchall()
                for job in held:tracking.workflow.emit(c,job,'searching',0,'等待管理员匹配已有网盘资源或执行下载；尚未下单')
                held=len(held)
            released=[]
            if body.release_waiting:
                released=c.execute("UPDATE jobs j SET state='searching',next_run=now(),attempt=0,last_error='',context=context||'{\"dispatch_hold\":false,\"execution_confirmed\":true}',updated_at=now() WHERE state='blocked' AND context->>'dispatch_hold'='true' AND coalesce(context->>'_resume_state','searching')='searching' AND progress=0 AND archived_at IS NULL AND NOT cancel_requested AND NOT(context ?| array['candidate','selected_candidate','torrent_hash','dian_feed_id']) AND (lease_until IS NULL OR lease_until<now()) AND EXISTS(SELECT 1 FROM requests r WHERE r.job_id=j.id AND r.status IN ('accepted','downloading')) RETURNING *").fetchall()
                for job in released:tracking.workflow.emit(c,job,'searching',0,'管理员已放行等待求片，按来源策略自动检索，先核对已有资源')
            db.audit('request_dispatch','求片默认来源与执行策略已更新；已下单、已租用任务保持原来源',details={'mode':body.mode,'held':held,'source_updated':len(changed),**selection},conn=c)
        return {'ok':True,'dispatch_policy':tracking.dispatch_policy(),'held':held,'released':len(released),'source_updated':len(changed),'message':'已保存。新求片使用默认来源，已下单保持原来源；只有明确勾选放行时才执行旧等待求片。'}
