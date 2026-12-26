import hmac
import json
import os
import secrets
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb
from . import config, db, media, workflow
from . import cloud
from .adapters import CAPABILITIES, REGISTRY, adapter, ConfirmationRejected
from .dianying import Budget as DianBudget
from .media import TMDB, TVDB
from .music import MusicBrainz
from .security import GuardError, digest, endpoint, local_path, password_check, password_hash, redacted_error, seal, unseal

REGISTRY.update(tmdb=TMDB,tvdb=TVDB,musicbrainz=MusicBrainz)
from . import providers
REGISTRY.update(providers.REGISTRY)
for _kind in providers.REGISTRY:CAPABILITIES[_kind]={'metadata':True,'supplemental':True,'public':True}

@asynccontextmanager
async def lifespan(app):
    config.ROOT.mkdir(parents=True,exist_ok=True)
    for name in ('metadata','staging','downloads','library/movies','library/tv'):
        (config.ROOT/name).mkdir(parents=True,exist_ok=True)
    db.migrate()
    if not db.setting('admin_hash'):
        p=config.ROOT/'initial-admin.txt'
        initial=secrets.token_urlsafe(24)
        with p.open('w',encoding='utf-8') as f:
            f.write(initial+'\n')
        os.chmod(p,0o600)
        db.save_setting('admin_hash',password_hash(initial))
    from .standalone import bootstrap
    from .lite_worker import start
    bootstrap()
    app.state.emby_transport=httpx.AsyncHTTPTransport(trust_env=False,
        limits=httpx.Limits(max_connections=32,max_keepalive_connections=8,keepalive_expiry=25))
    stop,thread=start() if os.getenv('JW_LITE_WORKER','1') == '1' else (None,None)
    try:yield
    finally:
        if stop:
            stop.set()
            thread.join(timeout=10)
        await app.state.emby_transport.aclose()

app=FastAPI(title='见微 · 媒体管家 Lite',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
from . import playback_edge
app.add_middleware(playback_edge.PrivatePlaybackCache)

@app.middleware('http')
async def protection(request,call_next):
    if int(request.headers.get('content-length','0') or 0)>131072:
        return JSONResponse({'detail':'请求内容过大'},413)
    if request.method not in ('GET','HEAD','OPTIONS') and not request.url.path.startswith('/emby/'):
        origin=request.headers.get('origin','')
        allowed={x for x in os.getenv('JW_ORIGINS','http://127.0.0.1:13100,http://localhost:13100').split(',') if x}
        if (origin and origin not in allowed) or request.headers.get('x-jw-intent')!='admin':
            return JSONResponse({'detail':'请从媒体管家页面提交操作'},403)
    response=await call_next(request)
    if request.url.path.startswith('/api/lite/thumbnail/') and response.status_code==200 and response.headers.get('content-type')=='image/jpeg':
        response.headers['Cache-Control']='private, max-age=1800'
    elif request.url.path.startswith('/api/lite/thumbnail/') and response.status_code==404:
        response.headers['Cache-Control']='private, max-age=60'
    else:
        response.headers['Cache-Control']='private, no-store' if request.url.path.startswith('/emby/') else 'no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['X-Frame-Options']='DENY'
    response.headers.setdefault('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return response

from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError


@app.exception_handler(RequestValidationError)
async def invalid_request(request,exc):
    if request.url.path.startswith(('/api/lite/account-recovery/','/api/lite/member-password','/api/lite/recover')):
        return JSONResponse({'detail':'账号安全表单不完整或超出长度限制'},422)
    return await request_validation_exception_handler(request,exc)


@app.exception_handler(Exception)
async def unexpected(request,exc):
    db.audit('api_error',redacted_error(exc))
    return JSONResponse({'detail':'操作未完成，请查看告警或检查连接配置'},500)

def admin(request:Request):
    from .request_guard import admit
    token=request.cookies.get('jw_admin','')
    if len(token)<32:
        raise HTTPException(401,'请登录管理后台')
    with db.tx() as c:
        row=c.execute('SELECT token_hash,username FROM sessions WHERE token_hash=%s AND expires_at>now()',(digest(token),)).fetchone()
    from .admin_accounts import credential
    if not row or row.get('username') and not credential(row['username']):
        raise HTTPException(401,'管理会话已过期')
    admit(request,'local:'+str(row.get('username') or 'primary'))

class Login(BaseModel):
    password:str=Field(min_length=1,max_length=200)
    username:str=Field(default='',max_length=100)
    otp:str=Field(default='',max_length=10)

@app.post('/api/login')
def login(body:Login,request:Request,response:Response):
    ip=request.client.host
    with db.tx() as c:
        row=c.execute("INSERT INTO rate_limits(key,count,reset_at) VALUES(%s,1,now()+interval '10 minutes') ON CONFLICT(key) DO UPDATE SET count=CASE WHEN rate_limits.reset_at<now() THEN 1 ELSE rate_limits.count+1 END,reset_at=CASE WHEN rate_limits.reset_at<now() THEN excluded.reset_at ELSE rate_limits.reset_at END RETURNING count",('login:'+ip,)).fetchone()
    if row['count']>10:
        raise HTTPException(429,'登录尝试过多，请十分钟后再试')
    from .admin_accounts import credential
    record=credential(body.username)
    if not record or not password_check(body.password,record['password_hash']):
        raise HTTPException(401,'账号或密码不正确')
    from .management import verify_otp
    otp=db.setting('admin_totp','') if record.get('primary') else db.setting('admin_totp:'+body.username,record.get('totp',''))
    if otp and not verify_otp(unseal(otp)['secret'],body.otp):
        raise HTTPException(401,'请输入有效的动态验证码')
    token=secrets.token_urlsafe(40)
    with db.tx() as c:
        c.execute("INSERT INTO sessions(token_hash,expires_at,username) VALUES(%s,now()+interval '8 hours',%s)",(digest(token),body.username))
    response.set_cookie('jw_admin',token,httponly=True,secure=request.url.scheme=='https' or request.headers.get('x-forwarded-proto')=='https',samesite='strict',max_age=28800)
    return {'ok':True}

@app.post('/api/logout',dependencies=[Depends(admin)])
def logout(request:Request,response:Response):
    with db.tx() as c:
        c.execute('DELETE FROM sessions WHERE token_hash=%s',(digest(request.cookies.get('jw_admin','')),))
    response.delete_cookie('jw_admin')
    return {'ok':True}

@app.get('/health')
def health():
    with db.tx() as c:
        c.execute('SELECT 1')
    return {'ok':True,'version':config.VERSION}

@app.get('/api/cloud/drivers',dependencies=[Depends(admin)])
def cloud_drivers():
    return cloud.available()

class CloudAccount(BaseModel):
    name:str=Field(min_length=1,max_length=100)
    driver:str=Field(max_length=100)
    mount_path:str=Field(max_length=100)
    addition:dict=Field(default_factory=dict)

@app.post('/api/cloud/accounts',dependencies=[Depends(admin)])
def cloud_account(body:CloudAccount):
    try:
        return cloud.save(body.model_dump(),create_only=True)
    except ValueError as e:
        raise HTTPException(400,str(e)) from e

@app.get('/api/overview',dependencies=[Depends(admin)])
def overview():
    with db.tx() as c:
        states=c.execute('SELECT state,count(*) AS count FROM jobs WHERE archived_at IS NULL GROUP BY state').fetchall()
        counts={x['state']:x['count'] for x in states}
        resources=c.execute("""SELECT count(DISTINCT (r.emby_item_id,r.emby_source_id)) AS count
          FROM resources r WHERE r.retired_at IS NULL AND """+IMPORTED_RESOURCE).fetchone()['count']
        outbox=c.execute('SELECT count(*) AS count FROM outbox WHERE sent_at IS NULL').fetchone()['count']
        errors=c.execute("SELECT count(*) AS count FROM audit WHERE created_at>now()-interval '24 hours' AND category LIKE '%error%'").fetchone()['count']
        audit=c.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 12').fetchall()
        recent=c.execute("SELECT id,title,state,progress,identity,policy,last_error,updated_at,coalesce(context->>'dispatch_hold','false')='true' AS awaiting_dispatch FROM jobs WHERE archived_at IS NULL AND context->>'subscription_scope_excluded' IS DISTINCT FROM 'true' ORDER BY (state IN ('cancelled','failed')),updated_at DESC LIMIT 5").fetchall()
        subscriptions=overview_subscriptions(c)
        accounts=c.execute("SELECT c.id,count(l.viewer) FILTER(WHERE l.expires_at>now()) AS active FROM connectors c LEFT JOIN playback_leases l ON l.connector_id=c.id GROUP BY c.id").fetchall()
        pipeline=task_pipeline(c)
    disk=shutil.disk_usage(config.ROOT)
    return {'version':config.VERSION,'counts':counts,'resources':resources,'outbox':outbox,'errors':errors,
            'free_gb':round(disk.free/1024**3,1),'total_gb':round(disk.total/1024**3,1),'system':db.system(),'audit':audit,
            'recent_jobs':recent,'subscriptions':subscriptions,'account_load':accounts,'completed_today':pipeline['completed_today'],'pipeline':pipeline,
            'worker_seen':db.setting('worker_seen',0),'metadata_writable':os.access(config.ROOT/'metadata',os.W_OK)}

def task_pipeline(c):
    rows=c.execute("""SELECT state,count(*) AS n,
        count(*) FILTER (WHERE lease_until>now() AND state<>'completed') AS running,
        count(*) FILTER (WHERE state NOT IN ('blocked','completed')
          AND COALESCE(lease_until<=now(),true) AND next_run>now()) AS deferred
      FROM jobs WHERE NOT cancel_requested AND NOT context?'duplicate_of'
        AND context->>'subscription_scope_excluded' IS DISTINCT FROM 'true'
        AND (archived_at IS NULL AND state IN ('blocked','searching','downloading','uploading','verifying','importing')
          OR state='completed' AND updated_at>=date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai')
      GROUP BY state""").fetchall()
    completed=next((row['n'] for row in rows if row['state']=='completed'),0)
    active=[row for row in rows if row['state']!='completed']
    return {'stages':{row['state']:row['n'] for row in active},'completed_today':completed,
            'running':sum(row['running'] for row in active),'deferred':sum(row['deferred'] for row in active)}


@app.get('/api/overview/task-pipeline',dependencies=[Depends(admin)])
def overview_task_pipeline():
    with db.tx() as c:return task_pipeline(c)


def overview_subscriptions(c):
    rows=c.execute("""WITH scoped AS (
        SELECT id,title,identity,policy,enabled,last_checked,last_count,next_run,last_error,created_at,
          identity->>'source' AS provider,identity->>'media_id' AS media_id,
          greatest(last_checked,created_at) AS activity
        FROM subscriptions WHERE archived_at IS NULL AND identity->>'media_type' IN ('tv','series')
          AND identity ? 'media_id'
      ), recent AS (
        SELECT provider,media_id,max(activity) AS activity,bool_or(enabled) AS enabled,max(last_checked) AS last_checked,
          (array_agg(last_error ORDER BY activity DESC,id))[1] AS last_error,
          (array_agg(id ORDER BY activity DESC,id))[1] AS id,
          (array_agg(title ORDER BY activity DESC,id))[1] AS title,
          (array_agg(identity ORDER BY activity DESC,id))[1] AS identity,
          (array_agg(policy ORDER BY activity DESC,id))[1] AS policy,
          (array_agg(last_count ORDER BY activity DESC,id))[1] AS last_count,
          min(next_run) FILTER (WHERE enabled) AS next_run
        FROM scoped GROUP BY provider,media_id
        ORDER BY max(activity) DESC,provider,media_id LIMIT 5
      )
      SELECT recent.*,latest.season AS latest_season,latest.episode AS latest_episode
      FROM recent LEFT JOIN LATERAL (
        SELECT (r.identity->>'season')::int AS season,(r.identity->>'episode')::int AS episode
        FROM resources r
        WHERE r.retired_at IS NULL AND r.available AND r.emby_item_id<>''
          AND (r.expires_at IS NULL OR r.expires_at>now())
          AND r.identity->>'source'=recent.provider AND r.identity->>'media_id'=recent.media_id
          AND r.identity->>'media_type' IN ('tv','series')
          AND r.identity->>'season' ~ '^[0-9]{1,3}$' AND r.identity->>'episode' ~ '^[0-9]{1,5}$'
          AND EXISTS (SELECT 1 FROM scoped s WHERE s.provider=recent.provider AND s.media_id=recent.media_id
            AND (coalesce(s.identity->>'season','0')='0' OR s.identity->>'season'=r.identity->>'season'))
        ORDER BY season DESC,episode DESC LIMIT 1
      ) latest ON true ORDER BY recent.activity DESC,recent.provider,recent.media_id""").fetchall()
    from . import subscription_dispatch,subscription_plan
    subscription_plan.annotate_progress(c,rows,subscription_dispatch.policy(c)['quality'])
    for row in rows:row.pop('policy')
    return rows

@app.get('/api/overview/subscriptions',dependencies=[Depends(admin)])
def overview_follow():
    with db.tx() as c:return {'items':overview_subscriptions(c)}


@app.get('/api/overview/connections',dependencies=[Depends(admin)])
def overview_connections():
    from . import connector_health
    return connector_health.status()

@app.get('/api/subscriptions/{sid}/poster',dependencies=[Depends(admin)])
def subscription_poster(sid:uuid.UUID):
    with db.tx() as c:
        row=c.execute('SELECT identity FROM subscriptions WHERE id=%s',(sid,)).fetchone()
    if not row:raise HTTPException(404,'订阅不存在')
    p=config.ROOT/'metadata'/digest(media.asset_key(row['identity']))/'poster.jpg'
    if not p.is_file():raise HTTPException(404,'暂无海报')
    return FileResponse(p,media_type='image/jpeg')

@app.get('/api/connectors',dependencies=[Depends(admin)])
def connectors():
    rows=db.connectors(enabled=False)
    for r in rows:
        r['configured']=bool(r.pop('secret'))
        r['capabilities']=CAPABILITIES.get(r['kind'],{})
        if r['kind']=='mteam' and r['config'].get('search_only'):
            r['capabilities']=r['capabilities']|{'torrent':False}
    return {'items':rows,'kinds':list(REGISTRY),'dianying':{'status':'browser_ui','url':'https://m.dian115.com/announcements','message':'癫影使用TMDB作品路由和正常网页采集；OpenAPI仍需要站方批准的SDK，不模拟其认证。'}}

class Connector(BaseModel):
    kind:str=Field(max_length=30)
    name:str=Field(min_length=1,max_length=100)
    enabled:bool=False
    config:dict=Field(default_factory=dict)
    credentials:dict|None=None

@app.get('/api/connectors/{cid}/dian-budget',dependencies=[Depends(admin)])
def dian_budget(cid:uuid.UUID):
    from .dianying import budget
    row=next((x for x in db.connectors('dianying',enabled=False) if x['id']==cid),None)
    if not row:raise HTTPException(404,'未找到癫影连接')
    return budget(row)

@app.put('/api/connectors/{cid}/dian-budget',dependencies=[Depends(admin)])
def save_dian_budget(cid:uuid.UUID,body:DianBudget):
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,128))',(str(cid),))
        row=c.execute("""UPDATE connectors SET config=config||%s WHERE id=%s AND kind='dianying'
          AND config->>'deleted' IS DISTINCT FROM 'true' AND config->>'deleting' IS DISTINCT FROM 'true' RETURNING id""",
          (Jsonb(body.model_dump()),cid)).fetchone()
        if not row:raise HTTPException(404,'未找到癫影连接')
        db.audit('dian_budget','已更新癫影单份积分及每日次数、积分预算',cid,conn=c)
    return {'ok':True,'message':'已保存癫影解锁预算'}

@app.put('/api/connectors/{cid}',dependencies=[Depends(admin)])
def save_connector(cid:uuid.UUID,body:Connector):
    if body.kind not in REGISTRY:
        raise HTTPException(400,'未支持的接口类型')
    cfg=body.config
    if body.kind=='dianying':
        from .dianying import validate_config
        cfg=validate_config(cfg)
    from urllib.parse import urlsplit,parse_qs
    if any(x.lower() in ('apikey','api_key','token','password','cookie','secret') for x in parse_qs(urlsplit(cfg.get('url','')).query)):
        raise HTTPException(400,'请将地址中的密钥移到凭据栏，避免在页面回显')
    url=endpoint(cfg.get('url',''),bool(cfg.get('allow_private')))
    if body.kind in ('mteam','tmdb','tvdb','musicbrainz',*providers.REGISTRY) and cfg.get('allow_private'):
        raise HTTPException(400,'公共资料源不允许私网地址')
    if body.kind=='mteam' and cfg.get('torrent_storage_fallback') not in (None,'','local','upload_then_delete'):
        raise HTTPException(400,'馒头种子存储方式无效')
    cfg['url']=url
    if not 1<=int(cfg.get('concurrency',1))<=8 or not 1<=int(cfg.get('interval_seconds',5))<=3600:
        raise HTTPException(400,'并发需为 1–8，请求间隔需为 1–3600 秒')
    if body.kind=='openlist':
        from .security import cloud_path
        cloud_path(cfg.get('root','/'))
        if cfg.get('provider_capabilities',{}).get('only_proxy') and cfg.get('redirect_compatible'):
            raise HTTPException(400,'仅代理型驱动不能启用302；请选择兼容账号作为播放副本')
    with db.tx() as c:
        old=c.execute('SELECT * FROM connectors WHERE id=%s FOR UPDATE',(cid,)).fetchone()
        if old and (old['config'].get('deleting') or old['config'].get('deleted')):
            raise HTTPException(409,'连接正在移除或已移除，请完成移除流程；需要使用时重新接入')
        if old and old['config'].get('managed_cloud'):
            for key in ['root','driver','managed_cloud','provider_capabilities']:
                cfg[key]=old['config'].get(key)
            if cfg.get('provider_capabilities',{}).get('only_proxy') and not cfg.get('tv_playback_id'):
                cfg['redirect_compatible']=False
        encrypted=seal(unseal(old['secret']) | body.credentials if old else body.credentials) if body.credentials is not None else old['secret'] if old else ''
        if old and old['kind']!=body.kind:
            raise HTTPException(409,'已有连接不可修改类型')
        if old and body.kind=='dianying':
            for key,field in DianBudget.model_fields.items():
                if key not in body.config:cfg[key]=old['config'].get(key,field.default)
        c.execute('INSERT INTO connectors(id,kind,name,enabled,config,secret) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET name=excluded.name,enabled=excluded.enabled,config=excluded.config,secret=excluded.secret,failures=0,circuit_until=NULL,next_allowed=now()',
                   (cid,body.kind,body.name,body.enabled,Jsonb(cfg),encrypted))
        c.execute('DELETE FROM link_cache WHERE connector_id=%s',(cid,))
        db.audit('config','连接配置已保存，凭据已加密',cid,conn=c)
    return {'ok':True,'id':cid}

@app.post('/api/connectors/{cid}/test',dependencies=[Depends(admin)])
def test_connector(cid:uuid.UUID):
    with db.tx() as c:
        row=c.execute('SELECT * FROM connectors WHERE id=%s FOR UPDATE',(cid,)).fetchone()
        if row and (row['config'].get('deleting') or row['config'].get('deleted')):
            raise HTTPException(409,'连接正在移除或已移除，不能通过连通性测试重新启用')
        if row:row=c.execute('UPDATE connectors SET circuit_until=NULL,failures=0,next_allowed=now() WHERE id=%s RETURNING *',(cid,)).fetchone()
    if not row:
        raise HTTPException(404,'连接不存在')
    # A connectivity test must never override the administrator's disabled state.
    try:
        from .connector_health import measure
        result=measure(row,adapter)
        if not result['ok']:
            db.audit('connection_error',result['message'],cid)
            raise HTTPException(400,result['message'])
        return result
    except HTTPException:
        raise
    except Exception as e:
        with db.tx() as c:c.execute('UPDATE connectors SET health=health||%s,last_test=now() WHERE id=%s',(Jsonb({'ok':False,'message':redacted_error(e)}),cid))
        db.audit('connection_error',redacted_error(e),cid)
        raise HTTPException(400,redacted_error(e)) from e

def _page_ids(c, table, sort, where, args, page, filtered, size=30):
    """Page narrow keys before any JSON projection or related-table joins.

    All identifiers and predicate fragments come from server constants.
    A filtered page and its total share the same matches, even past the end.
    """
    offset=(page-1)*size
    columns='id' if sort=='id' else f'id,{sort}'
    order='id DESC' if sort=='id' else f'{sort} DESC,id DESC'
    if filtered:
        result=c.execute(f"""WITH matches AS MATERIALIZED (
            SELECT {columns} FROM {table} WHERE {where})
            SELECT count(*) AS n,ARRAY(SELECT id FROM matches ORDER BY {order}
              LIMIT %s OFFSET %s) AS ids FROM matches""",(*args,size,offset)).fetchone()
        return result['n'],result['ids']
    rows=c.execute(f"SELECT id FROM {table} WHERE {where} ORDER BY {order} LIMIT %s OFFSET %s",
                   (*args,size,offset)).fetchall()
    total=c.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}",args).fetchone()['n']
    return total,[row['id'] for row in rows]


@app.get('/api/jobs',dependencies=[Depends(admin)])
def jobs(page:int=1,state:str='',archived:bool=False,q:str=''):
    from .subscription_plan import RESUMABLE_CANCELLED
    page=max(1,min(page,100000))
    where="archived_at IS NOT NULL" if archived else "archived_at IS NULL"
    args=[]
    if state:
        where+=" AND state=%s"
        args.append(state)
    if q:
        where+=" AND (title ILIKE %s OR asset_key ILIKE %s)"
        args.extend(['%'+q[:200]+'%']*2)
    with db.tx() as c:
        total,ids=_page_ids(c,'jobs','created_at',where,args,page,state or q)
        rows=c.execute(f"""SELECT id,asset_key,title,identity,policy,state,progress,attempt,last_error,cancel_requested,created_at,updated_at,
            context->>'dispatch_hold'='true' AS awaiting_dispatch,context->>'_waiting_sources'='true' AS waiting_sources,
            context->>'subscription_scope_excluded'='true' AS subscription_scope_excluded,context->'range_status' AS range_status,next_run,
            context->'retry_schedule' AS retry_schedule,
            coalesce(lease_until>now(),false) AS worker_active,
            context->>'emby_id' AS emby_id,coalesce(context->'candidate'->>'title',context->'selected_candidate'->>'title') AS release_title,
            CASE WHEN identity ? 'episode' AND jsonb_typeof(context->'files')='array'
              THEN CASE WHEN jsonb_array_length(context->'files')=1 THEN context->'files'->0->>'name' END END AS episode_file,
            (({RESUMABLE_CANCELLED}) AND NOT EXISTS(SELECT 1 FROM jobs newer WHERE newer.asset_key=jobs.asset_key
              AND newer.generation>jobs.generation)) AS can_resume_cancelled,
            source.name AS source_name,EXISTS(SELECT 1 FROM requests r WHERE r.job_id=jobs.id) AS request_linked FROM jobs
            LEFT JOIN LATERAL (SELECT name FROM connectors WHERE id::text=coalesce(jobs.context->'candidate'->>'source',jobs.context->'selected_candidate'->>'source') LIMIT 1) source ON true
            WHERE jobs.id=ANY(%s) ORDER BY created_at DESC,id DESC""",(ids,)).fetchall() if ids else []
    return {'items':rows,'total':total,'page':page,'page_size':30}


@app.post('/api/jobs/{jid}/resume-follow',dependencies=[Depends(admin)])
def resume_cancelled_follow(jid:uuid.UUID):
    from . import subscription_plan,subscription_dispatch
    with db.tx() as c:
        old=c.execute('SELECT * FROM jobs WHERE id=%s',(jid,)).fetchone()
        if not old:raise HTTPException(404,'任务不存在')
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(old['asset_key'],))
        latest=c.execute('SELECT id,state FROM jobs WHERE asset_key=%s ORDER BY generation DESC LIMIT 1',(old['asset_key'],)).fetchone()
        if latest and latest['id']!=jid:
            return {'ok':True,'id':latest['id'],'message':'此集已有后续任务，可在任务栏查看'}
        if not subscription_plan.can_resume_cancelled(c,jid):
            raise HTTPException(409,'仅尚未开始下载或转存的已取消追新单集可重新排队')
        sub=c.execute('SELECT * FROM subscriptions WHERE id::text=%s AND archived_at IS NULL',(old['policy']['_subscription_id'],)).fetchone()
        if not sub or not subscription_dispatch.in_scope(sub,old['identity']):
            raise HTTPException(409,'此集已不在当前追新范围，请先调整追新设置')
        default=subscription_dispatch.policy(c)
        policy={k:v for k,v in sub['policy'].items() if k not in ('_follow_plan','window')}
        policy.update(_subscription_id=str(sub['id']),execution_mode=policy.get('execution_mode') or default['mode'],
                      quality=policy.get('quality') or default['quality'],_prefer_large_release=True)
        context={k:old['context'][k] for k in ('selected_candidate','rejected_candidates','source_retry_at','dian_existing_only') if k in old['context']}
        context.update(manual_run=True,subscription_check_only=True)
        restarted=workflow.create_job(sub['title'],old['identity'],policy,conn=c,context=context)
        db.audit('manual_retry','已恢复此追新单集，沿用订阅执行规则；旧任务记录保留',restarted['id'],conn=c)
    return {'ok':True,'id':restarted['id'],'message':'已重新排队检查该集，执行遵守当前追新规则'}


class Job(BaseModel):
    title:str=Field(min_length=1,max_length=250)
    identity:dict
    policy:dict=Field(default_factory=dict)

@app.post('/api/jobs',dependencies=[Depends(admin)])
def job_create(body:Job):
    row=workflow.create_job(body.title,body.identity,body.policy)
    return {'id':row['id'],'state':row['state']}

@app.post('/api/jobs/{jid}/cancel',dependencies=[Depends(admin)])
def cancel(jid:uuid.UUID):
    with db.tx() as c:
        if not c.execute("UPDATE jobs SET cancel_requested=true,next_run=now(),context=context||'{\"manual_run\":true}'::jsonb WHERE id=%s AND state NOT IN ('completed','failed','cancelled') RETURNING id",(jid,)).fetchone():raise HTTPException(409,'任务不存在或已结束')
        db.audit('cancel','已请求取消任务；下载源和远端文件保留',jid,conn=c)
    return {'ok':True}

@app.post('/api/jobs/{jid}/retry',dependencies=[Depends(admin)])
def retry(jid:uuid.UUID):
    with db.tx() as c:
        job=c.execute('SELECT *,coalesce(lease_until>now(),false) AS worker_active FROM jobs WHERE id=%s FOR UPDATE',(jid,)).fetchone()
        if not job:raise HTTPException(404,'任务不存在')
        if job['archived_at']:raise HTTPException(409,'请先恢复归档记录，再重试任务')
        if job['cancel_requested'] or job['state'] in ('completed','cancelled'):raise HTTPException(409,'任务已完成或取消，请重新提交需要处理的资源')
        if job['context'].get('dispatch_hold'):raise HTTPException(409,'此求片正在等待分派，请选择匹配已有网盘或执行检索与下载')
        if job['worker_active']:return {'ok':True,'message':'原任务正在处理，请稍等片刻'}
        if c.execute("SELECT 1 FROM download_deletions WHERE job_id=%s AND state IN ('queued','detached')",(jid,)).fetchone():raise HTTPException(409,'本地源处理正在执行，请等待完成后重试任务')
        now=int(time.time())
        if now-int(job['context'].get('run_now_requested_at') or 0)<30:
            return {'ok':True,'message':'刚刚已提交原任务，请等待调度'}
        resetting=job['state'] in ('blocked','failed')
        state=job['context'].get('_resume_state','searching') if resetting else job['state']
        if state not in workflow.STAGE or state in workflow.TERMINAL:state='searching'
        if job['state']=='failed':
            c.execute("UPDATE outbox SET sent_at=now() WHERE job_id=%s AND sent_at IS NULL AND payload->>'stage'='failed'",(jid,))
            c.execute("UPDATE requests SET status='accepted',updated_at=now() WHERE job_id=%s AND status='failed' AND archived_at IS NULL",(jid,))
        patch={'manual_run':True,'run_now':True,'run_now_requested_at':now}
        c.execute("UPDATE jobs SET state=%s,attempt=%s,last_error=%s,next_run=now(),context=context||%s,updated_at=now() WHERE id=%s",
                  (state,0 if resetting else job['attempt'],'' if resetting else job['last_error'],Jsonb(patch),jid))
        if job['context'].get('dian_feed_id'):
            fid=uuid.UUID(job['context']['dian_feed_id'])
            c.execute("""UPDATE feeds SET manual_requested=(config->>'intake_scan_complete' IS DISTINCT FROM 'true'),next_run=now()
                WHERE id=%s AND (lease_until IS NULL OR lease_until<now()) AND config->>'deleted' IS DISTINCT FROM 'true'""",(fid,))
            c.execute("""UPDATE feed_entries SET manual_run=true,next_run=now() WHERE feed_id=%s AND state IN ('pending','transferring')
                AND (lease_until IS NULL OR lease_until<now()) AND error IS DISTINCT FROM '已达到订阅日转存容量预算'""",(fid,))
        workflow.emit(c,job,state,job['progress'],'管理员已安排立即处理原任务，将等待播放空闲和下载来源可用')
        db.audit('manual_retry','已安排原任务立即处理，沿用原来源和传输记录',jid,conn=c)
    return {'ok':True,'message':'已安排立即处理原任务，播放与来源限流优先'}


class JobRetrySettings(BaseModel):
    minutes:int=Field(default=0,ge=0,le=10080)


@app.put('/api/jobs/{jid}/retry-policy',dependencies=[Depends(admin)])
def update_job_retry_policy(jid:uuid.UUID,body:JobRetrySettings):
    from . import task_retry
    with db.tx() as c:
        job=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(jid,)).fetchone()
        if not job:raise HTTPException(404,'任务不存在')
        if job['state'] in ('completed','cancelled') or job['cancel_requested'] or job['archived_at']:
            raise HTTPException(409,'已结束的任务无需设置自动复查')
        if body.minutes:
            job['policy']['retry_minutes']=body.minutes
        else:
            job['policy'].pop('retry_minutes',None)
        effective=task_retry.interval(job)
        c.execute('UPDATE jobs SET policy=%s WHERE id=%s',(Jsonb(job['policy']),jid))
        task_retry.reschedule(c,effective,jid)
    return {'ok':True,'minutes':effective,'message':'自动复查间隔已保存，继续遵守来源等待时间和次日预算恢复时间'}

@app.get('/api/requests',dependencies=[Depends(admin)])
def requests(page:int=1,q:str='',state:str='',archived:bool=False):
    page=max(1,min(page,100000))
    where="(r.archived_at IS NOT NULL)=%s AND (%s='' OR r.status=%s OR (%s='cancelled' AND coalesce(j.state,r.job_record_state)='cancelled') OR (%s='job_deleted' AND r.job_id IS NULL AND r.job_record_state<>'')) AND (r.payload->>'title' ILIKE %s OR r.require_key ILIKE %s)"
    args=(archived,state,state,state,state,'%'+q[:200]+'%','%'+q[:200]+'%')
    with db.tx() as c:
        rows=c.execute("SELECT r.require_key,r.job_id,r.revision,r.status,r.updated_at,r.archived_at,r.job_record_state,r.job_record_id,r.payload->>'title' AS title,r.payload->>'dispatch_note' AS dispatch_note,j.state AS task_state,j.archived_at AS task_archived_at,j.cancel_requested,coalesce(j.context->>'dispatch_hold','false')='true' AS awaiting_dispatch FROM requests r LEFT JOIN jobs j ON j.id=r.job_id WHERE "+where+' ORDER BY r.updated_at DESC LIMIT 30 OFFSET %s',args+((page-1)*30,)).fetchall()
        total=c.execute('SELECT count(*) AS n FROM requests r LEFT JOIN jobs j ON j.id=r.job_id WHERE '+where,args).fetchone()['n']
    return {'items':rows,'total':total,'page':page,'page_size':30}

@app.post('/api/requests/{key}/archive',dependencies=[Depends(admin)])
def archive_request_record(key:str):
    with db.tx() as c:
        row=c.execute('SELECT r.*,j.state AS task_state,j.cancel_requested FROM requests r LEFT JOIN jobs j ON j.id=r.job_id WHERE require_key=%s FOR UPDATE OF r',(key,)).fetchone()
        if not row:raise HTTPException(404,'求片同步记录不存在')
        if row['task_state'] and row['task_state'] not in workflow.TERMINAL:raise HTTPException(409,'请先取消或结束关联任务，再删除同步记录')
        if not row['task_state'] and row['status'] in ('accepted','downloading') and not row['job_record_state']:raise HTTPException(409,'该求片仍在活动队列，请先在Lite结束请求')
        c.execute('UPDATE requests SET archived_at=now() WHERE require_key=%s',(key,))
        db.audit('request_archive','已删除同步页记录；原用户求片、已入库媒体和执行回执保留，可恢复',key,conn=c)
    return {'ok':True}

@app.post('/api/requests/{key}/restore',dependencies=[Depends(admin)])
def restore_request_record(key:str):
    with db.tx() as c:
        if not c.execute('UPDATE requests SET archived_at=NULL WHERE require_key=%s RETURNING require_key',(key,)).fetchone():raise HTTPException(404,'求片同步记录不存在')
        db.audit('request_restore','已恢复求片同步记录，不重新下单',key,conn=c)
    return {'ok':True}

IMPORTED_RESOURCE="r.available AND r.verified_at IS NOT NULL AND r.emby_item_id<>'' AND NOT r.labels?'invalid_media' AND (r.expires_at IS NULL OR r.expires_at>now())"

@app.get('/api/resources',dependencies=[Depends(admin)])
def resources(page:int=1,status:str='all',category:str='',q:str=''):
    page=max(1,min(page,10000))
    filters={'all':'true','pending':"(r.emby_item_id='' OR r.labels?'invalid_media')",
             'unmatched':"NOT (r.identity ? 'media_id')",'imported':IMPORTED_RESOURCE}
    where="r.retired_at IS NULL AND "+filters.get(status,'false')
    args=[]
    if category:
        where+=" AND coalesce(r.identity->>'category',r.labels->>'category')=%s"
        args.append(category)
    if q:
        term=q[:200]
        # Plain Chinese has no case distinction. Keep ILIKE for general
        # patterns, including wildcards, mixed scripts and English names.
        op='LIKE' if all('\u4e00'<=ch<='\u9fff' for ch in term) else 'ILIKE'
        where+=f""" AND r.id IN (SELECT n.id FROM resource_search_names n
           WHERE n.path {op} %s OR n.identity_text {op} %s OR n.title {op} %s)"""
        args.extend(['%'+term+'%']*3)
    with db.tx() as c:
        total,ids=_page_ids(c,'resources r','updated_at',where,args,page,status!='all' or category or q)
        rows=c.execute(f"""SELECT r.*,c.name AS account,s.state AS subtitle_state,s.error AS subtitle_error,
            ({IMPORTED_RESOURCE}) AS imported FROM resources r LEFT JOIN connectors c ON c.id=r.connector_id
            LEFT JOIN subtitle_jobs s ON s.resource_id=r.id WHERE r.id=ANY(%s) AND r.retired_at IS NULL
            ORDER BY r.updated_at DESC,r.id DESC""",(ids,)).fetchall() if ids else []
    for row in rows:
        folder=row['labels'].get('metadata_path')
        if folder:
            try:
                path=local_path(Path(folder)/'artwork.json',[config.ROOT/'metadata'])
                if path.stat().st_size<64000:row['artwork']={k:v.get('source','') for k,v in json.loads(path.read_text()).items()}
            except (OSError,ValueError,GuardError):pass
    return {'items':rows,'total':total,'page':page,'page_size':30}

class ImportFile(BaseModel):
    path:str=Field(max_length=2048)
    identity:dict
    title:str=Field(min_length=1,max_length=250)

@app.post('/api/resources/import-local',dependencies=[Depends(admin)])
def import_local(body:ImportFile):
    p=local_path(body.path,[config.ROOT/'downloads',config.ROOT/'library',config.ROOT/'staging'])
    if p.suffix.lower() not in media.VIDEO or not p.is_file():
        raise HTTPException(400,'不是支持的视频文件')
    size=p.stat().st_size
    if size<=0:raise HTTPException(400,'媒体文件为空')
    with db.tx() as c:
        try:job=workflow.create_job(body.title,body.identity,{'mode':'local','delete_after_upload':False},conn=c)
        except (ValueError,TypeError):raise HTTPException(400,'请确认有效的作品和季集') from None
        files=[{'name':p.name,'path':str(p),'size':size}]
        if job['context'].get('manual_files')==files:return {'ok':True,'id':job['id'],'message':'此文件已提交，继续使用原任务'}
        row=c.execute("UPDATE jobs SET context=%s,state='searching',next_run=now(),last_error='' WHERE id=%s AND state='searching' AND context='{}' AND policy->>'mode'='local' AND NOT cancel_requested AND (lease_until IS NULL OR lease_until<now()) RETURNING id",(Jsonb({'manual_files':files,'manual_run':True}),job['id'])).fetchone()
        if not row:raise HTTPException(409,'同媒体已有任务，请等待或取消后重试')
    return {'ok':True,'id':job['id']}

class Match(BaseModel):
    identity:dict

@app.post('/api/resources/{rid}/match',dependencies=[Depends(admin)])
def match(rid:uuid.UUID,body:Match):
    if not media.valid_identity(body.identity):
        raise HTTPException(400,'请指定有效 TMDB/TVDB 编号')
    body.identity=media.normalize_identity(body.identity)
    with db.tx() as c:
        old=c.execute('SELECT * FROM resources WHERE id=%s FOR UPDATE',(rid,)).fetchone()
        if not old:raise HTTPException(404,'资源不存在')
        if old['identity']==body.identity and not old['labels'].get('content_changed'):return {'ok':True,'skipped':True}
        previous={'previous_identity':old['identity'],'previous_emby_item_id':old['emby_item_id'],'manual_identity_changed':True}
        c.execute("UPDATE resources SET identity=%s,asset_key=%s,emby_item_id='',emby_source_id='',verified_at=NULL,labels=(labels-'content_changed'-'automation_snapshot')||%s,mapping_version=mapping_version+1 WHERE id=%s",(Jsonb(body.identity),media.asset_key(body.identity),Jsonb(previous),rid))
        c.execute('DELETE FROM link_cache')
        db.audit('metadata_match','已手工纠正资源身份，旧映射已隔离；请继续刮削入库，原媒体文件保留',rid,conn=c)
    return {'ok':True}

class Rescrape(Job):
    force:bool=True

@app.post('/api/metadata/rescrape',dependencies=[Depends(admin)])
def rescrape(body:Rescrape):
    return rescrape_selected(body)


def rescrape_selected(body:Rescrape,resource_id=None):
    data=media.metadata(body.identity,body.title,force=body.force)
    with db.tx() as c:
        rows=c.execute("SELECT * FROM resources WHERE available AND retired_at IS NULL AND identity->>'source'=%s AND identity->>'media_id'=%s AND (%s::uuid IS NULL OR id=%s) ORDER BY updated_at DESC LIMIT 100",(body.identity['source'],str(body.identity['media_id']),resource_id,resource_id)).fetchall()
    changed=[];processed=[]
    for resource in rows:
        ident=resource['identity']
        if body.identity.get('media_type')=='tv' and int(ident.get('season') or 1)!=int(body.identity.get('season') or 1):continue
        if body.identity.get('episode') and int(ident.get('episode') or 0)!=int(body.identity['episode']):continue
        if 'metadata_links' in body.identity:
            ident=ident|{'metadata_links':body.identity['metadata_links']}
            with db.tx() as c:c.execute('UPDATE resources SET identity=%s WHERE id=%s',(Jsonb(ident),resource['id']))
            resource['identity']=ident
        entry=workflow.resource_entry(resource)
        entry['name']=media.entry_name(entry['name'],ident,data['_title'])
        changed.extend(media.organize({'id':resource['id'],'title':data['_title'],'identity':ident},[entry],data))
        processed.append(resource)
    if changed:
        rows_emby=db.connectors('emby')
        if rows_emby:
            client=adapter(rows_emby[0]);client.changed([p.replace(str(config.ROOT/'library'),'/media/jianwei') for p in changed])
            for rid in {r['emby_item_id'] for r in processed if r['emby_item_id']}:
                client.api('POST','/Items/'+rid+'/Refresh',params={'Recursive':'false','MetadataRefreshMode':'FullRefresh','ImageRefreshMode':'Default','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
            from . import artwork
            files=[workflow.resource_entry(r) for r in processed]
            for parent in client.find(body.identity|{'episode':None}):
                artwork.tracking(client,parent['Id'],body.identity,files,data,force=True)
    return {'ok':True,'title':data['_title'],'organized_files':len(changed)}

class Subscription(Job):
    enabled:bool=False
    interval_seconds:int=Field(default=900,ge=600,le=604800)

from . import subscription_dispatch
subscription_dispatch.install(app,admin)

@app.get('/api/subscriptions',dependencies=[Depends(admin)])
def subscriptions(page:int=1,q:str='',state:str='',archived:bool=False):
    page=max(1,min(page,100000));where="(archived_at IS NOT NULL)=%s AND (title ILIKE %s OR identity::text ILIKE %s) AND (%s='' OR enabled=%s)";args=(archived,'%'+q[:200]+'%','%'+q[:200]+'%',state,state=='enabled')
    with db.tx() as c:
        rows=c.execute('SELECT * FROM subscriptions WHERE '+where+' ORDER BY created_at DESC,id DESC LIMIT 30 OFFSET %s',args+((page-1)*30,)).fetchall()
        total=c.execute('SELECT count(*) AS n FROM subscriptions WHERE '+where,args).fetchone()['n']
        default=subscription_dispatch.policy(c)
        for row in rows:row['effective_execution_mode']=row['policy'].get('execution_mode') or default['mode']
        from . import subscription_plan
        subscription_plan.annotate_progress(c,rows,default['quality'])
    return {'items':rows,'total':total,'page':page,'page_size':30}

@app.put('/api/subscriptions/{sid}',dependencies=[Depends(admin)])
def subscription(sid:uuid.UUID,body:Subscription):
    from .operations import storage_policy,storage_summary
    body.policy=storage_policy(body.policy)
    from typing import get_args
    if body.policy.get('quality') is not None and body.policy['quality'] not in get_args(subscription_dispatch.Quality):
        raise HTTPException(400,'请选择有效的追新画质')
    from . import sources
    eligible_sources=sources.catalog()
    if any(source not in eligible_sources or eligible_sources[source]['config'].get('deleted')
           or eligible_sources[source]['config'].get('deleting') for source in body.policy['site_ids']):
        raise HTTPException(400,'所选下载来源已移除，请重新选择')
    first=body.policy.get('start_episode',1)
    if type(first) is not int or not 1<=first<=10000:
        raise HTTPException(400,'起始集数需为 1–10000 的整数')
    body.policy['start_episode']=first
    if body.policy.get('subscription_mode','episodes') not in ('episodes','collection'):
        raise HTTPException(400,'请选择逐集追新或指定合集')
    from . import subscription_windows
    try:window=subscription_windows.normalize(body.policy.pop('window',None),db.system().get('timezone','Asia/Shanghai'))
    except ValueError as error:raise HTTPException(400,str(error)) from None
    if window:body.policy['window']=window
    api_interval=body.policy.get('api_interval_seconds')
    if api_interval is not None and (type(api_interval) is not int or not 3600<=api_interval<=604800):
        raise HTTPException(400,'资料源刷新间隔支持1小时至7天')
    if body.identity.get('source') not in ('tmdb','tvdb') or body.identity.get('media_type') not in ('tv','series'):
        raise HTTPException(400,'自动追新使用 TMDB / TVDB 影视身份；辅助资料请先匹配影视编号')
    if int(body.identity.get('media_id',0))<=0 or not 0<=int(body.identity.get('season',0))<=1000:
        raise HTTPException(400,'请输入有效剧集编号，季数留空表示所有已播季')
    if body.policy.get('subscription_mode')=='collection':
        low=int(body.identity.get('episode_start') or 0);high=int(body.identity.get('episode_end') or 0)
        if not body.identity.get('season') or not 1<=low<=high<=10000 or high-low>=2000:raise HTTPException(400,'合集订阅需要明确季数及有效起止集数，一次最多2000集')
        body.policy['collection_only']=True
    else:
        body.policy.pop('collection_only',None)
        for key in ('episode','episode_start','episode_end'):body.identity.pop(key,None)
    with db.tx() as c:
        from .subscription_plan import save
        try:sid,state=save(c,sid,body.title,body.identity,body.policy,body.enabled,body.interval_seconds)
        except ValueError as error:raise HTTPException(409,str(error)) from None
        subscription_dispatch.reconcile(c,sid)
        saved=c.execute('SELECT policy,enabled FROM subscriptions WHERE id=%s',(sid,)).fetchone()
    message={'existing':'已有同范围追新，使用已有订阅','restored':'已恢复同范围追新','updated':'已更新追新','created':'已添加追新'}[state]
    if saved['enabled'] and state!='existing':message+='，已按时间窗口调度' if saved['policy'].get('window') else '，已排队检查缺集'
    return {'ok':True,'id':sid,'state':state,'storage':storage_summary(saved['policy']),'message':message}

@app.post('/api/subscriptions/{sid}/{operation}',dependencies=[Depends(admin)])
def subscription_action(sid:uuid.UUID,operation:str):
    with db.tx() as c:
        row=c.execute('SELECT * FROM subscriptions WHERE id=%s FOR UPDATE',(sid,)).fetchone()
        if not row:
            raise HTTPException(404,'订阅不存在')
        if row['archived_at'] and operation!='restore':raise HTTPException(409,'请先恢复回收站中的订阅')
        if operation=='check':
            c.execute('UPDATE subscriptions SET manual_requested=true,next_run=now() WHERE id=%s',(sid,))
        elif operation in ('pause','resume'):
            c.execute('UPDATE subscriptions SET enabled=%s,manual_requested=false,next_run=now(),revision=revision+1 WHERE id=%s',(operation=='resume',sid))
        elif operation in ('archive','restore'):
            c.execute('UPDATE subscriptions SET archived_at='+('now()' if operation=='archive' else 'NULL')+',enabled=false,manual_requested=false,revision=revision+1 WHERE id=%s',(sid,))
        else:
            raise HTTPException(400,'未知订阅操作')
        if operation in ('check','resume'):subscription_dispatch.reconcile(c,sid,include_disabled=operation=='check')
        db.audit('subscription','已提交订阅操作：'+operation,sid,conn=c)
    return {'ok':True,'message':{'check':'已排队立即检查。自动下载仍遵守全局调度','pause':'已关闭定时追新，可手动检查',
                                 'resume':'已开启定时追新','archive':'订阅已归档','restore':'订阅已恢复，定时检查保持关闭'}[operation]}



@app.get('/api/audit',dependencies=[Depends(admin)])
def audit(page:int=1,q:str=''):
    page=max(1,min(page,10000));pattern='%'+q[:200]+'%'
    with db.tx() as c:
        where='(category ILIKE %s OR message ILIKE %s)' if q else 'true'
        total,ids=_page_ids(c,'audit','id',where,(pattern,pattern) if q else (),page,q,50)
        rows=c.execute('SELECT * FROM audit WHERE id=ANY(%s) ORDER BY id DESC',(ids,)).fetchall() if ids else []
    return {'items':rows,'total':total,'page':page,'page_size':50}

@app.get('/api/settings',dependencies=[Depends(admin)])
def settings():
    return {'system':db.system(),'policy':config.DEFAULT_POLICY | db.setting('policy',{}),
            'domain':db.setting('domain',{'domain':'','enabled':False}),
            'gateway_bound':bool(db.setting('gateway_secret')),'sync_limits':db.setting('sync_limits',{})}

class Settings(BaseModel):
    system:dict|None=None
    policy:dict|None=None

@app.put('/api/settings',dependencies=[Depends(admin)])
def settings_save(body:Settings):
    if body.system is not None:
        allowed=set(config.DEFAULT_SYSTEM)
        if not set(body.system)<=allowed:
            raise HTTPException(400,'未知系统设置')
        if 'user_active_quota' in body.system and db.setting('sync_limits'):
            raise HTTPException(400,'用户求片限额由Lite统一设置，请在该系统调整')
        if not 30<=int(body.system.get('poll_seconds',60))<=3600 or not 1<=int(body.system.get('user_active_quota',5))<=100:
            raise HTTPException(400,'轮询或配额超出范围')
        if 'paused' in body.system and type(body.system['paused']) is not bool:
            raise HTTPException(400,'自动调度暂停状态必须为布尔值')
        was_paused=db.system()['paused'] if body.system.get('paused') is False else False
        if 'index_max_dirs' in body.system:
            from . import scan_schedule
            try:scan_schedule.validate_directory_limit(body.system['index_max_dirs'])
            except ValueError as error:raise HTTPException(400,str(error)) from None
            with db.tx() as conn:scan_schedule.save_system(conn,body.system)
        else:db.update_settings_object('system',body.system)
        if was_paused:
            from .automation import intake_wake
            intake_wake.set()
    if body.policy is not None:
        policy=config.DEFAULT_POLICY | db.setting('policy',{}) | body.policy
        if policy['mode'] not in ('local','cloud_direct','upload_then_delete'):
            raise HTTPException(400,'未知存储策略')
        if not all(isinstance(policy.get(k),bool) for k in ['seed_enabled','retain_seeding','delete_after_upload']):
            raise HTTPException(400,'保种、保留源与清理开关必须为布尔值')
        if policy['mode']=='upload_then_delete':policy['delete_after_upload']=True
        if not 1<=float(policy['max_size_gb'])<=10000 or not 5<=float(policy['min_free_gb'])<=100000:
            raise HTTPException(400,'容量设置超出范围')
        if not 1<=int(policy.get('max_active',1))<=4 or not 1<=float(policy.get('local_max_file_gb',100))<=10000:
            raise HTTPException(400,'本地任务并发支持1–4，单文件预算支持1–10000GB；实际仍受SSD准入限制')
        if policy.get('quality') not in ('2160p','1080p','720p','any') or any(type(policy[k]) is not int or not 1<=policy[k]<=1024*1024 for k in ('download_limit_kib','upload_limit_kib') if k in policy):
            raise HTTPException(400,'请选择支持的画质；限速必须为正整数 KiB/s')
        from .operations import storage_policy
        db.save_setting('policy',storage_policy(policy))
        from .automation import settings as automation_settings
        db.save_setting('automation',automation_settings()|{'max_downloads':int(policy['max_active'])})
    db.audit('config','系统调度与存储策略已保存')
    return {'ok':True}

def control(action,body=None):
    path=os.getenv('JW_CONTROL_SOCKET','/run/jianwei-lite/control.sock')
    key_path=Path('/run/jianwei-lite/control.key')
    if not key_path.exists():
        raise HTTPException(503,'主机管理通道缺少控制密钥，请检查主机服务启动与本机目录挂载')
    try:
        timeout=130 if action in ('browser_set','domain_apply','domain_disable','certificate_delete','certificate_cloudflare') else 30
        with httpx.Client(transport=httpx.HTTPTransport(uds=path),timeout=timeout) as client:
            response=client.post('http://localhost/action',headers={'X-Control-Key':key_path.read_text().strip()},json={'action':action,'body':body or {}})
            if response.status_code!=200:
                if action in ('browser_set','resources_set','domain_apply','domain_disable','certificate_delete','certificate_renew','certificate_cloudflare'):
                    message=response.json().get('error')
                    if isinstance(message,str) and message!='BlockingIOError':
                        raise HTTPException(400,message)
                    raise HTTPException(409,'本机正处理另一项维护操作，请稍后重试')
                raise HTTPException(400,'主机操作未完成，请查看系统更新状态')
            return response.json()
    except httpx.TransportError:
        raise HTTPException(503,'主机管理通道暂不可用，请检查主机服务与本机套接字挂载') from None

@app.get('/api/system/status',dependencies=[Depends(admin)])
def host_status():
    return control('status')

@app.get('/api/system/domain-check',dependencies=[Depends(admin)])
def domain_check():
    import http.client
    import ipaddress
    import socket
    import ssl
    settings=control('status')['domain']
    from concurrent.futures import ThreadPoolExecutor
    if not settings.get('enabled'):return {'items':[]}
    def verify(role,host):
        try:
            addresses=[ipaddress.ip_address(entry[4][0]) for entry in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)]
            if not addresses or not all(ip.is_global for ip in addresses):raise ValueError('需要公网地址')
            ip=next((address for address in addresses if address.version==4),addresses[0])
            ctx=ssl.create_default_context()
            def fetch(path, peek=False):
                # Use the verified DNS answer for the connection, while keeping
                # the requested host for TLS validation, SNI and HTTP routing.
                with socket.create_connection((str(ip),443),timeout=4) as raw:
                    with ctx.wrap_socket(raw,server_hostname=host) as tls:
                        tls.sendall(('GET '+path+' HTTP/1.1\r\nHost: '+host+'\r\nConnection: close\r\nAccept: application/json\r\n\r\n').encode('ascii'))
                        with http.client.HTTPResponse(tls) as reply:
                            reply.begin()
                            return (reply.status,reply.read(4096) if peek else b'',tls.getpeercert(),
                                    reply.getheader('CF-Ray'),reply.getheader('Alt-Svc',''))
            status,first,cert,edge,alt_svc=fetch('/health',True)
            healthy=status==200 and json.loads(first)=={'ok':True,'version':config.VERSION}
            root_status,root,_,_,_=fetch('/',role=='playback')
            if role=='playback':
                # Some reverse proxies expose Emby public info at / and some
                # return 404. The actual client API must respond on both.
                probe_status,body,_,_,_=fetch('/emby/System/Info/Public',True)
                public_info=json.loads(body) if probe_status==200 else {}
                root_info=json.loads(root) if root_status==200 else {}
                healthy=healthy and bool(public_info.get('Id')) and (root_status==404 or root_info.get('Id')==public_info['Id'])
            else:
                healthy=healthy and root_status==200
            return {'role':role,'domain':host,'ok':healthy,'connection':'cloudflare' if edge else 'origin',
                    'edge_location':edge.rpartition('-')[-1] if edge else '',
                    'http3_advertised':'h3=' in alt_svc,
                    'expires_epoch':int(ssl.cert_time_to_seconds(cert['notAfter'])),
                    'message':'证书受信任，入口响应通过' if healthy else '证书可用，入口路由响应不符'}
        except Exception:
            return {'role':role,'domain':host,'ok':False,'message':'未验证通过，请检查 DNS、证书和反代路由'}
    hosts=[('admin',settings.get('domain')),('playback',settings.get('playback'))]+[('playback',r['host']) for r in settings.get('playback_aliases',[])]
    with ThreadPoolExecutor(max_workers=3) as pool:
        return {'items':list(pool.map(lambda item:verify(*item),[item for item in hosts if item[1]]))}

class HostAction(BaseModel):
    action:str
    body:dict=Field(default_factory=dict)

@app.post('/api/system/action',dependencies=[Depends(admin)])
def host_action(body:HostAction):
    if body.action not in ('check','upgrade','backup','backup_policy','rollback','domain_apply','domain_disable','certificate_renew','certificate_delete','certificate_cloudflare','credentials','storage_policy','storage_cleanup','browser_set','resources_set'):
        raise HTTPException(400,'未开放的主机操作')
    if body.action=='domain_apply':
        active={row['key'] for row in db.setting('playback_lines',[]) if row['enabled']}
        aliases=body.body.get('playback_aliases') or []
        if not isinstance(aliases,list) or any(not isinstance(item,dict) or not isinstance(item.get('line',''),str) or item.get('line') and item['line'] not in active for item in aliases):
            raise HTTPException(400,'备用播放域名只能绑定到启用的线路')
    result=control(body.action,body.body)
    db.audit('host_action','已提交主机操作：'+body.action)
    if body.action=='domain_apply':
        db.save_setting('domain',result.get('domain') or {'domain':body.body.get('domain',''),'enabled':True})
    elif body.action=='domain_disable':
        value=db.setting('domain',{}) | {'enabled':False}
        db.save_setting('domain',value)
    return result

from . import management
management.install(app,admin)
from . import batch,recognition
batch.install(app,admin,subscription_action)
recognition.install(app,admin)

app.mount('/static',StaticFiles(directory=Path(__file__).with_name('static')),name='static')

@app.get('/')
def index():
    return FileResponse(Path(__file__).with_name('static')/'index.html')

from . import automation
automation.install(app,admin)
from . import scan_schedule
scan_schedule.install(app,admin)
from . import cloud_login,playback_settings,playback_lines,playback_regions
cloud_login.install(app,admin)
playback_settings.install(app,admin)
playback_edge.install(app,admin,control)
playback_lines.install(app,admin)
playback_regions.install(app,admin)
from . import drive_capabilities
drive_capabilities.install(app,admin)
from . import site_catalog
site_catalog.install(app,admin)
from . import request_dispatch
request_dispatch.install(app,admin)
from . import tv_playback
tv_playback.install(app,admin)

from .request_guard import BoundedBody
app.add_middleware(BoundedBody)

from . import storage_inspection
storage_inspection.install(app,admin)
from . import share_intake
share_intake.install(app,admin)

from . import recovery
recovery.install(app,admin)

from . import library_routes
library_routes.install(app,admin)

from . import account_pool
account_pool.install(app,admin)

from . import subtitles
subtitles.install(app,admin)

from . import share_mirrors
share_mirrors.install(app,admin)
from . import copy_capabilities
copy_capabilities.install(app,admin)

from . import standalone
standalone.install(app,admin)
from . import playback_entrances
playback_entrances.install(app,admin)
from . import gateway
app.mount('/media',gateway.app)
