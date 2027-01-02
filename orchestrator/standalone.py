"""Household login and request ownership, with legacy Lite-only accounts."""
import secrets
import time
import os
import uuid
from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb
from . import db, config, media, workflow, tracking
from .security import digest, password_hash, password_check, seal, unseal

SCHEMA = """
CREATE TABLE IF NOT EXISTS lite_users(
 username text PRIMARY KEY, password_hash text NOT NULL, enabled boolean NOT NULL DEFAULT true,
 recovery_hash text NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS lite_sessions(
 token_hash text PRIMARY KEY,username text NOT NULL REFERENCES lite_users(username) ON DELETE CASCADE,
 expires_at timestamptz NOT NULL);
"""


def bootstrap():
    with db.tx() as c:
        c.execute(SCHEMA)
    if not db.setting('gateway_secret'):
        db.save_setting('gateway_secret', seal({'token': secrets.token_urlsafe(48)}))
    db.save_setting('sync_worker_stages', ['waiting', 'cancelled'])
    if os.getenv('JW_CLOUD_ENABLED') == '1' and os.getenv('JW_OPENLIST_PASSWORD'):
        password = os.environ['JW_OPENLIST_PASSWORD']
        stored = unseal(db.setting('openlist_admin', ''))
        if stored.get('password') != password or not stored.get('token'):
            # Managed OpenList runs on tmpfs. Its stable API token must survive
            # either service restarting so existing mount credentials stay valid.
            db.save_setting('openlist_admin', seal({
                'password': password,
                'token': stored.get('token') or secrets.token_urlsafe(40),
            }))


def rate(key, limit=10):
    with db.tx() as c:
        r = c.execute("INSERT INTO rate_limits VALUES(%s,1,now()+interval '10 minutes') ON CONFLICT(key) DO UPDATE SET count=CASE WHEN rate_limits.reset_at<now() THEN 1 ELSE rate_limits.count+1 END,reset_at=CASE WHEN rate_limits.reset_at<now() THEN excluded.reset_at ELSE rate_limits.reset_at END RETURNING count", (key,)).fetchone()
    if r['count'] > limit:
        raise HTTPException(429, '操作过于频繁，请十分钟后重试')


def member(request: Request):
    token=request.cookies.get('jw_member','')
    if not token:raise HTTPException(401,'请登录')
    with db.tx() as c:
        row = c.execute('SELECT u.username FROM lite_sessions s JOIN lite_users u USING(username) WHERE s.token_hash=%s AND s.expires_at>now() AND u.enabled', (digest(token),)).fetchone()
    if row:return {'username':row['username'],'owner_key':row['username']}
    from .household_access import member as emby_member
    row=emby_member(token)
    if not row:
        raise HTTPException(401, '请登录')
    return row


REQUEST_REVIEW_COLUMNS="""CASE WHEN j.state NOT IN ('blocked','failed','completed','cancelled') AND NOT j.cancel_requested
    AND (j.last_error<>'' OR j.context ? 'range_status')
    THEN j.next_run END AS next_review_at, coalesce(j.lease_until>now(),false) AS worker_active,
    CASE WHEN j.state='searching' AND NOT j.cancel_requested THEN j.context->'range_status' END AS range_status,
    CASE WHEN j.state='searching' AND NOT j.cancel_requested THEN j.context->'range_children' END AS _children,
    CASE WHEN j.state='searching' AND NOT j.cancel_requested THEN j.context->'retry_schedule'->>'kind' END AS retry_kind,
    coalesce(j.cancel_requested,false) AS cancelling,coalesce(j.last_error=%s,false) AS share_issue,
    coalesce(j.last_error=%s,false) AS source_issue"""
REQUEST_REVIEW_ARGS=(workflow.WAITING_VERIFIED_SHARE,workflow.WAITING_SOURCE)


def request_review_fields(items,admin=False):
    for item in items:
        waiting=item['next_review_at'] is not None
        item['awaiting_share']=item.pop('share_issue') and waiting
        item['waiting_source']=item.pop('source_issue') and waiting
        active=item.pop('worker_active')
        cancelling=item.pop('cancelling')
        item['review_in_progress']=active and waiting
        item['can_retry']=admin and not active and not cancelling and not item['awaiting_dispatch'] and (waiting or item['state'] in ('blocked','failed'))


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)
    otp: str = Field(default='', max_length=10)


class User(Credentials):
    username: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_.@-]+$')
    password: str = Field(default='', max_length=200)
    enabled: bool = True


class Recover(BaseModel):
    username: str = Field(max_length=64)
    recovery_code: str = Field(max_length=200)
    new_password: str = Field(min_length=12, max_length=200)
    otp: str = Field(default='',max_length=10)


class StorageBudget(BaseModel):
    metadata_budget_mib:int=Field(default=0,ge=0,le=32768)
    image_cache_mib:int=Field(default=128,ge=16,le=1024)


class ArtworkQuality(BaseModel):
    profile: str = Field(pattern=r'^(compact|tv|large|ultra)$')
    refresh_existing: bool = False
    compress_existing: bool = False


class Require(BaseModel):
    title: str = Field(min_length=1, max_length=250)
    source: str = Field(default='tmdb', pattern=r'^(tmdb|tvdb)$')
    media_id: int = Field(gt=0, le=2147483647)
    media_type: str = Field(default='movie', pattern=r'^(movie|tv)$')
    season: int | str | None = None
    episode: int | None = Field(default=None, ge=1, le=10000)
    episode_start: int | None = Field(default=None, ge=1, le=10000)
    episode_end: int | None = Field(default=None, ge=1, le=10000)
    year: int | None = Field(default=None, ge=1888, le=2200)
    metadata_links: dict[str,str] | None = Field(default=None,max_length=2)
    idempotency_key: uuid.UUID
    storage_mode: str | None = Field(default=None,pattern=r'^(local|cloud_direct|upload_then_delete)$')
    source_mode: str | None = Field(default=None,pattern=r'^(auto|prefer|only)$')
    site_ids: list[uuid.UUID] = Field(default_factory=list,max_length=100)


def create_request(body, username, allow_source_override=False, dispatch_mode=None):
    ident = body.model_dump(exclude={'title','idempotency_key','storage_mode','source_mode','site_ids'}, exclude_none=True)
    if any(source not in ('bangumi','tvmaze') or not str(mid).isascii() or not str(mid).isdigit() or not 0<int(mid)<=2147483647
           or source=='tvmaze' and body.media_type!='tv' for source,mid in (body.metadata_links or {}).items()):
        raise HTTPException(400,'请使用适合当前媒体类型的辅助资料编号')
    try:
        ident=media.season_scope(ident)
    except ValueError as error:
        raise HTTPException(400,str(error)) from None
    storage={'mode':body.storage_mode} if body.storage_mode else {}
    if not allow_source_override and storage:raise HTTPException(403,'求片存储方式由管理员设置')
    selection={}
    if body.source_mode or body.site_ids:
        if not allow_source_override:raise HTTPException(403,'求片下载来源由管理员设置')
        from . import sources
        selection=sources.normalize({'source_mode':body.source_mode,'site_ids':body.site_ids})
        catalog=sources.catalog()
        if any(key not in catalog or catalog[key]['config'].get('deleting') or catalog[key]['config'].get('deleted') for key in selection['site_ids']):
            raise HTTPException(400,'所选下载来源已移除，请重新选择')
    if body.episode and (body.episode_start or body.episode_end):
        raise HTTPException(400, '单集和合集范围只能选择一种')
    if body.episode_start and (not body.episode_end or body.episode_end==body.episode_start):
        ident.pop('episode_end',None)
        ident['episode']=ident.pop('episode_start')
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, username + ':' + str(body.idempotency_key)))
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', ('lite-request:' + username,))
        old = c.execute('SELECT * FROM requests WHERE require_key=%s', (key,)).fetchone()
        if old:
            previous = old['payload'].get('identity')
            if (previous!=ident or old['payload'].get('title')!=body.title or old['payload'].get('storage_mode')!=body.storage_mode
                    or old['payload'].get('source_selection',{})!=selection):
                raise HTTPException(409, '同一提交编号已用于其他内容，请刷新后重新提交')
            return {'ok': True, 'key': key, 'job_id': old['job_id'], 'duplicate': True}
        active = c.execute("SELECT count(*) AS n FROM requests WHERE requester=%s AND status IN ('accepted','downloading')", (username,)).fetchone()['n']
        if active >= db.system()['user_active_quota']:
            raise HTTPException(409, '活动求片已达配额，请等待前序任务结束')
        dispatch=tracking.dispatch_policy()
        storage=tracking.request_storage(dispatch)|storage
        mode=dispatch_mode or dispatch['mode']
        try:
            job = workflow.create_job(body.title, ident, {'_request_origin': True, 'execution_mode': 'auto',
                'quality':dispatch['quality'],'_prefer_large_release':True,
                **{k: dispatch[k] for k in ('source_mode', 'site_ids')},**selection,**storage}, conn=c, hold_for_dispatch=mode=='manual',
                recheck_completed=True,context={'manual_run':True} if mode=='auto' else None,
                adopt_held_follow=mode=='auto' and bool(ident.get('episode')))
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        if dispatch_mode=='auto' and job['state']=='blocked' and job['context'].get('dispatch_hold'):
            state=job['context'].get('_resume_state','searching')
            if selection and any(job['policy'].get(k)!=v for k,v in selection.items()):
                if state!='searching' or any(job['context'].get(k) for k in ('candidate','selected_candidate','dian_feed_id','torrent_hash')):
                    raise HTTPException(409,'这条任务已绑定来源，请在求片详情继续原任务')
                c.execute('UPDATE jobs SET policy=policy||%s WHERE id=%s',(Jsonb(selection),job['id']))
            job=c.execute("""UPDATE jobs SET state=%s,next_run=now(),context=context||'{"dispatch_hold":false,"manual_run":true,"execution_confirmed":true}'::jsonb
                WHERE id=%s RETURNING *""",(state,job['id'])).fetchone()
        state = 'completed' if job['state'] == 'completed' else 'accepted'
        c.execute('INSERT INTO requests(require_key,job_id,requester,status,payload,completed_at) VALUES(%s,%s,%s,%s,%s,CASE WHEN %s=\'completed\' THEN now() END)',
                  (key, job['id'], username, state, Jsonb({'title':body.title,'identity':ident,'storage_mode':body.storage_mode,'source_selection':selection}),state))
        workflow.emit(c, job, job['state'] if job['state'] != 'blocked' else 'searching', job['progress'], '求片已接收，先查现库，等待管理员确认执行' if job['context'].get('dispatch_hold') else '求片已接收，先查现库')
        db.audit('request', '已提交独立求片', key, {'username': username}, conn=c)
    from .operations import storage_summary
    return {'ok':True,'key':key,'job_id':job['id'],'storage':storage_summary({'mode':job['policy']['mode']}),
            'message':'求片已接收，等待管理员确认' if job['state']=='blocked' else '已提交入库任务' if dispatch_mode=='auto' else '求片已接收，可在求片列表查看进度'}


def install(app, admin):
    @app.post('/api/lite/login')
    def login(body: Credentials, request: Request, response: Response):
        from .admin_accounts import credential
        if credential(body.username):
            from .api import login as admin_login, Login
            result = admin_login(Login(**body.model_dump()), request, response)
            response.delete_cookie('jw_member')
            return result | {'role': 'admin'}
        rate('lite-login:' + request.client.host)
        rate('lite-login-user:'+digest(body.username.casefold()),12)
        with db.tx() as c:
            user=c.execute('SELECT * FROM lite_users WHERE lower(username)=lower(%s) ORDER BY username=%s DESC LIMIT 1',(body.username,body.username)).fetchone()
        if user:
            if not password_check(body.password,user['password_hash']) or not user['enabled']:raise HTTPException(401,'账号或密码不正确')
            token=secrets.token_urlsafe(40)
            with db.tx() as c:c.execute("INSERT INTO lite_sessions VALUES(%s,%s,now()+interval '8 hours')",(digest(token),user['username']))
        else:
            from .household_access import sign_in
            token=sign_in(body.username.strip(),body.password)
        response.delete_cookie('jw_admin')
        response.set_cookie('jw_member', token, httponly=True, secure=request.url.scheme == 'https' or request.headers.get('x-forwarded-proto') == 'https', samesite='strict', max_age=28800)
        return {'ok': True, 'role': 'member'}

    @app.get('/api/lite/me')
    def me(request: Request):
        try:
            admin(request)
            from .admin_accounts import current_name
            return {'role': 'admin', 'username': current_name(request), 'version': config.VERSION,
                    'dashboard_thumbnails':db.setting('automation',{}).get('dashboard_thumbnails',True)}
        except HTTPException as error:
            if error.status_code != 401:
                raise
        try:
            viewer=member(request)
        except HTTPException as error:
            if error.status_code!=401:raise
            raise HTTPException(401,'请登录',headers={'X-JW-Session':'expired'}) from None
        return {'role':'member','version':config.VERSION,
                'dashboard_thumbnails':db.setting('automation',{}).get('dashboard_thumbnails',True)}|viewer

    @app.post('/api/lite/logout')
    def logout(request: Request, response: Response):
        with db.tx() as c:
            c.execute('DELETE FROM lite_sessions WHERE token_hash=%s', (digest(request.cookies.get('jw_member', '')),))
            c.execute('DELETE FROM lite_emby_member_sessions WHERE token_hash=%s',(digest(request.cookies.get('jw_member','')),))
            c.execute('DELETE FROM sessions WHERE token_hash=%s', (digest(request.cookies.get('jw_admin', '')),))
        response.delete_cookie('jw_admin')
        response.delete_cookie('jw_member')
        return {'ok': True}

    @app.get('/api/lite/users', dependencies=[Depends(admin)])
    def users():
        with db.tx() as c:
            return {'items': c.execute('SELECT username,enabled,created_at FROM lite_users ORDER BY username').fetchall()}

    @app.put('/api/lite/users', dependencies=[Depends(admin)])
    def save_user(body: User):
        from .admin_accounts import credential
        if credential(body.username):
            raise HTTPException(409, '与管理员账号重名')
        if not body.password:
            with db.tx() as c:
                changed=c.execute('UPDATE lite_users SET enabled=%s WHERE username=%s RETURNING username',(body.enabled,body.username)).fetchone()
                if not changed:raise HTTPException(400,'新账号必须设置至少12位的密码')
                if not body.enabled:c.execute('DELETE FROM lite_sessions WHERE username=%s',(body.username,))
            return {'ok':True,'message':'求片账号状态已更新'}
        if len(body.password)<12:raise HTTPException(400,'密码至少12位')
        with db.tx() as c:
            c.execute('INSERT INTO lite_users(username,password_hash,enabled,recovery_hash) VALUES(%s,%s,%s,%s) ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash,enabled=excluded.enabled,recovery_hash=excluded.recovery_hash',
                      (body.username, password_hash(body.password), body.enabled, ''))
            from .account_recovery import rotate
            recovery=rotate(c,'legacy',body.username)
            c.execute('DELETE FROM lite_member_saved_passwords WHERE username=%s',(body.username,))
            c.execute('DELETE FROM lite_sessions WHERE username=%s', (body.username,))
        return {'ok': True, 'recovery_code': recovery, 'message': '恢复码仅显示本次，请交给账号本人保管'}

    @app.post('/api/lite/recover')
    def recover(body: Recover, request: Request):
        rate('lite-recover:' + request.client.host, 5)
        from . import account_recovery
        rate('lite-recover-user:'+digest(body.username.casefold()),5)
        result=account_recovery.reset(body)
        if result:return result
        with db.tx() as c:
            user = c.execute('SELECT * FROM lite_users WHERE username=%s FOR UPDATE', (body.username,)).fetchone()
            if not user or not user['enabled'] or not secrets.compare_digest(user['recovery_hash'], digest(body.recovery_code)):
                raise HTTPException(400, '账号或恢复码不正确')
            new_code=account_recovery.rotate(c,'legacy',body.username)
            c.execute('UPDATE lite_users SET password_hash=%s WHERE username=%s', (password_hash(body.new_password), body.username))
            c.execute('DELETE FROM lite_member_saved_passwords WHERE username=%s',(body.username,))
            c.execute('DELETE FROM lite_sessions WHERE username=%s', (body.username,))
        return {'ok': True, 'recovery_code': new_code}

    from . import account_recovery
    account_recovery.install(app,me)

    def submit_for_viewer(body,request, *, discovery=False):
        info=me(request);administrator=info['role']=='admin'
        mode=('auto' if administrator else 'manual') if discovery else None
        result=create_request(body,info.get('owner_key',info['username']),allow_source_override=administrator,dispatch_mode=mode)
        if not administrator:result.pop('storage',None)
        return result

    @app.post('/api/lite/requests')
    def require(body: Require, request: Request):
        return submit_for_viewer(body,request)

    @app.get('/api/lite/storage-policy',dependencies=[Depends(admin)])
    def effective_storage():
        from .operations import storage_summary
        return storage_summary()

    @app.get('/api/lite/requests')
    def requests(request: Request, page: int = 1, q: str = '', status: str = ''):
        info = me(request)
        if status not in ('','accepted','downloading','completed','failed','cancelled'):raise HTTPException(400,'未知求片状态')
        page=max(1,min(10000,page))
        where=" WHERE r.archived_at IS NULL"
        args=()
        if info['role']!='admin':
            where+=" AND r.requester=%s"
            args+=(info.get('owner_key',info['username']),)
        if q:
            where+=" AND r.payload->>'title' ILIKE %s"
            args+=('%'+q[:100]+'%',)
        if status:
            where+=" AND r.status=%s"
            args+=(status,)
        with db.tx() as c:
            items=c.execute(f"""SELECT r.require_key,coalesce(m.username,r.requester) AS requester,r.status,r.payload,r.job_id,
                greatest(r.updated_at,j.updated_at) AS updated_at,r.completed_at,j.state,CASE WHEN r.status='completed' THEN 100 ELSE j.progress END AS progress,j.last_error,j.policy->>'mode' AS storage_mode,
                coalesce(j.context->>'dispatch_hold','false')='true' AS awaiting_dispatch,{REQUEST_REVIEW_COLUMNS}
                FROM requests r LEFT JOIN jobs j ON j.id=r.job_id LEFT JOIN lite_emby_members m ON m.owner_key=r.requester
                {where} ORDER BY greatest(r.updated_at,j.updated_at) DESC,r.require_key LIMIT 30 OFFSET %s""",
                REQUEST_REVIEW_ARGS+args+((page-1)*30,)).fetchall()
            total=c.execute('SELECT count(*) AS n FROM requests r'+where,args).fetchone()['n']
            from . import episode_groups
            episode_groups.present(c,items)
        request_review_fields(items,admin=info['role']=='admin')
        if info['role']!='admin':
            for item in items:
                item.pop('storage_mode',None);item.pop('last_error',None)
                allowed=('title','identity')
                item['payload']={key:item['payload'][key] for key in allowed if key in item['payload']}
        return {'items':items,'total':total,'page':page,'page_size':30}

    @app.get('/api/lite/household')
    def household_overview(request:Request):
        from .discovery import library_total,recent
        info=me(request);key=info.get('owner_key',info['username'])
        with db.tx() as c:
            totals=c.execute('SELECT status,count(*) AS n FROM requests WHERE requester=%s AND archived_at IS NULL GROUP BY status',(key,)).fetchall()
            latest=c.execute(f"""SELECT r.payload->>'title' AS title,r.payload->'identity' AS identity,r.status,r.completed_at,j.state,CASE WHEN r.status='completed' THEN 100 ELSE j.progress END AS progress,
                coalesce(j.context->>'dispatch_hold','false')='true' AS awaiting_dispatch,greatest(r.updated_at,j.updated_at) AS updated_at,
                {REQUEST_REVIEW_COLUMNS}
                FROM requests r LEFT JOIN jobs j ON j.id=r.job_id WHERE r.requester=%s AND r.archived_at IS NULL
                ORDER BY greatest(r.updated_at,j.updated_at) DESC LIMIT 8""",(*REQUEST_REVIEW_ARGS,key)).fetchall()
            from . import episode_groups
            episode_groups.present(c,latest)
        request_review_fields(latest)
        return {'requests':latest,'counts':{x['status']:x['n'] for x in totals},'recent':recent(info),'library_total':library_total(info)}

    @app.get('/api/lite/metadata-search')
    def metadata_search(request:Request,q:str='',kind:str='movie',source:str='auto'):
        info=me(request)
        rate('metadata-search:'+info['username'],30)
        if kind not in ('movie','tv') or not 1<=len(q.strip())<=100:raise HTTPException(400,'请输入作品名和正确类型')
        from .catalog import selection_search
        return selection_search(q.strip(),kind,source)

    @app.get('/api/lite/metadata-sources')
    def metadata_sources(request:Request):
        me(request)
        from .catalog import selection_sources
        return {'items':selection_sources()}

    class AuxiliarySelection(BaseModel):
        source:str=Field(pattern=r'^(bangumi|tvmaze)$')
        media_id:int=Field(gt=0,le=2147483647)
        kind:str=Field(pattern=r'^(movie|tv)$')
        canonical_source:str|None=Field(default=None,pattern=r'^(tmdb|tvdb)$')

    @app.post('/api/lite/metadata-resolve')
    def metadata_resolve(body:AuxiliarySelection,request:Request):
        info=me(request);rate('metadata-search:'+info['username'],30)
        if body.source=='tvmaze' and body.kind!='tv':raise HTTPException(400,'TVmaze 仅支持剧集')
        from .catalog import resolve_aux
        return resolve_aux(body.source,body.media_id,body.kind,**({'canonical_source':body.canonical_source} if body.canonical_source else {}))

    @app.get('/api/lite/thumbnail/{source}/{kind}/{mid}')
    def thumbnail(request:Request,source:str,kind:str,mid:int,season:int=0,episode:int=0,
                  episode_start:int=0,episode_end:int=0,poster:str=''):
        info=me(request)
        if source not in ('tmdb','tvdb') or kind not in ('movie','tv') or not 0<mid<=2147483647:
            raise HTTPException(400,'无效封面资料编号')
        if not 0<=season<=999 or not all(0<=number<=10000 for number in (episode,episode_start,episode_end)) or len(poster)>155:
            raise HTTPException(400,'无效封面范围')
        from . import thumbnails
        identity={'source':source,'media_type':kind,'media_id':mid}
        if kind=='tv':
            identity['season']=season
            if episode:identity['episode']=episode
            elif episode_start and episode_end:identity.update(episode_start=episode_start,episode_end=episode_end)
        if not info['dashboard_thumbnails']:return Response(status_code=404)
        rate('thumbnail:'+info['username'],240)
        data=thumbnails.lookup(identity,poster.lstrip('/'))
        if not data:return Response(status_code=404)
        return Response(data,media_type='image/jpeg',headers={'Cache-Control':'private, max-age=1800'})

    @app.get('/api/lite/discovery')
    def discover(request:Request,q:str='',kind:str='all',source:str='auto'):
        from .discovery import titles
        info=me(request)
        rate('title-discovery:'+info.get('owner_key',info['username']),30)
        if source not in ('auto','tmdb','tvdb','bangumi','tvmaze'):raise HTTPException(400,'请选择支持影视的资料源')
        return titles(q.strip(),kind,info,source=source) if source!='auto' else titles(q.strip(),kind,info)

    @app.post('/api/lite/discovery/request')
    def discover_request(body:Require,request:Request):
        return submit_for_viewer(body,request,discovery=True)

    @app.post('/api/lite/requests/{key}/cancel')
    def cancel(key: uuid.UUID, request: Request):
        info = me(request)
        with db.tx() as c:
            row = c.execute('SELECT * FROM requests WHERE require_key=%s FOR UPDATE', (str(key),)).fetchone()
            if not row or info['role'] != 'admin' and row['requester'] != info.get('owner_key',info['username']):
                raise HTTPException(404, '求片不存在')
            c.execute("UPDATE requests SET status='cancelled',updated_at=now() WHERE require_key=%s", (str(key),))
            if row['job_id']:
                stopped=c.execute("""UPDATE jobs SET cancel_requested=true,next_run=least(next_run,now())
                    WHERE id=%s AND policy->>'_request_origin'='true' AND NOT(policy ? '_subscription_id')
                    AND state NOT IN ('completed','failed','cancelled')
                    AND NOT EXISTS(SELECT 1 FROM requests WHERE job_id=%s AND status IN ('accepted','downloading'))
                    AND NOT EXISTS(SELECT 1 FROM job_workset w JOIN jobs p ON p.id=w.id
                       WHERE w.state='searching' AND p.archived_at IS NULL AND NOT p.cancel_requested
                       AND p.context->'range_children' ? jobs.id::text)
                    RETURNING context->'range_children' AS refs""",(row['job_id'],row['job_id'])).fetchone()
                if stopped and isinstance(stopped['refs'],dict):
                    from . import episode_groups
                    episode_groups.cancel_unshared(c,row['job_id'],stopped['refs'])
        return {'ok': True}

    @app.post('/api/lite/requests/{key}/archive')
    def archive(key:uuid.UUID,request:Request):
        info=me(request)
        with db.tx() as c:
            row=c.execute('SELECT * FROM requests WHERE require_key=%s FOR UPDATE',(str(key),)).fetchone()
            if not row or info['role']!='admin' and row['requester']!=info.get('owner_key',info['username']):raise HTTPException(404,'求片不存在')
            if row['status'] not in ('completed','failed','cancelled'):raise HTTPException(409,'只能归档已结束求片')
            c.execute('UPDATE requests SET archived_at=now() WHERE require_key=%s',(str(key),))
        return {'ok':True}

    @app.get('/api/lite/status', dependencies=[Depends(admin)])
    def status():
        from .capacity import status as disk
        from .resource_budget import snapshot
        return {'version': config.VERSION, 'worker_seen': db.setting('worker_seen', 0), 'disk': disk(),
            'resource_budget':snapshot(),
            'worker': 'single persistent serial lane', 'database': 'PostgreSQL',
            'target_hardware_verified': False, 'source': 'https://github.com/czy-code-923/jianwei-media-lite'}

    @app.get('/api/lite/storage',dependencies=[Depends(admin)])
    def storage_budget():return StorageBudget().model_dump()|db.setting('lite_storage',{})

    @app.get('/api/lite/storage-usage',dependencies=[Depends(admin)])
    def storage_usage():
        from .storage_meter import snapshot
        return snapshot() or {'incremental':False}

    @app.put('/api/lite/storage',dependencies=[Depends(admin)])
    def storage_budget_save(body:StorageBudget):
        from .lite_storage import wake_metadata_waits
        previous=StorageBudget().model_dump()|db.setting('lite_storage',{})
        if 0<body.metadata_budget_mib<64:raise HTTPException(400,'手动预算至少 64 MiB；0 表示自动按磁盘余量')
        db.save_setting('lite_storage',body.model_dump())
        if previous['metadata_budget_mib'] and (not body.metadata_budget_mib or body.metadata_budget_mib>previous['metadata_budget_mib']):
            with db.tx() as c:wake_metadata_waits(c)
        db.audit('storage_budget','SSD元数据与可再生图片缓存预算已保存')
        return {'ok':True}

    @app.get('/api/lite/artwork-quality',dependencies=[Depends(admin)])
    def artwork_quality_view(summary:bool=False):
        from . import artwork_quality
        return artwork_quality.summary() if summary else artwork_quality.overview(display=True)

    @app.put('/api/lite/artwork-quality',dependencies=[Depends(admin)])
    def artwork_quality_save(body:ArtworkQuality):
        from . import artwork_quality,artwork_refresh
        if body.refresh_existing:
            estimate=artwork_quality.overview(display=True)
            if estimate.get('pending_initial') or estimate.get('failed') or estimate.get('checking') or estimate.get('pending'):
                raise HTTPException(409,'正在核对空间占用，请稍后再更新已有图片。新入库的档次可单独保存。')
            if not estimate['profiles'][body.profile]['fits_current_library']:
                raise HTTPException(409,'更新现有图片预计超过本机磁盘预算，请选择占用更少的档次。')
        return {'ok':True}|artwork_refresh.configure(body.profile,body.refresh_existing,
                                                    body.refresh_existing and body.compress_existing)

    from . import lite_emby
    lite_emby.install(app, admin)
