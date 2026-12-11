"""Authenticated Emby API front door with checked resource ownership and 302 delivery."""
import re
import hashlib
from urllib.parse import urlencode
import httpx
from fastapi import HTTPException, Request, Depends
from pydantic import BaseModel, Field
from fastapi.responses import Response, RedirectResponse
from . import db, gateway, stream_proxy
from .adapters import Emby


def connection():
    rows = db.connectors('emby')
    if len(rows) != 1:
        raise HTTPException(409, '请配置并启用一个 Emby 连接')
    return rows[0]


def apply_policy(values):
    emby = Emby(connection())
    for user in emby.api('GET', '/Users').json():
        policy = user.get('Policy', {}) | {
            'EnableVideoPlaybackTranscoding': bool(values.get('video', False)),
            'EnableAudioPlaybackTranscoding': bool(values.get('audio', False)),
            'EnablePlaybackRemuxing': bool(values.get('remux', False)),
        }
        emby.api('POST', '/Users/' + user['Id'] + '/Policy', json=policy)
    db.save_setting('server_playback', {k: bool(values.get(k, False)) for k in ('video', 'audio', 'remux')} | {'hardware': False})
    return {'ok': True, 'hardware': False}


class HouseholdUser(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    password: str = Field(default='', max_length=200)
    enabled: bool = True
    all_libraries: bool = False
    libraries: list[str] = Field(default_factory=list, max_length=100)


def install(app, admin):
    @app.get('/api/lite/emby/users', dependencies=[Depends(admin)])
    def users():
        emby=Emby(connection())
        return {'items': [{'id':u['Id'],'name':u['Name'],'enabled':not u.get('Policy',{}).get('IsDisabled'),
            'administrator':u.get('Policy',{}).get('IsAdministrator',False),'all_libraries':u.get('Policy',{}).get('EnableAllFolders',False),
            'libraries':u.get('Policy',{}).get('EnabledFolders',[])} for u in emby.api('GET','/Users').json()]}

    @app.put('/api/lite/emby/users/{uid}', dependencies=[Depends(admin)])
    def user_save(uid: str, body: HouseholdUser):
        if uid!='new' and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',uid):raise HTTPException(400,'无效用户编号')
        emby=Emby(connection())
        if body.password and len(body.password)<12:raise HTTPException(400,'密码至少12位')
        native=emby.api('GET','/Users').json()
        user=next((u for u in native if u['Id']==uid),None)
        if uid=='new':
            if not body.password:raise HTTPException(400,'新账号必须设置密码')
            if any(u['Name'].casefold()==body.name.casefold() for u in native):raise HTTPException(409,'Emby账号已存在')
            user=emby.api('POST','/Users/New',json={'Name':body.name}).json()
            uid=user['Id']
        if not user:raise HTTPException(404,'Emby用户不存在')
        if user.get('Policy',{}).get('IsAdministrator'):raise HTTPException(403,'原生管理员请在Emby管理界面维护')
        policy=user.get('Policy',{})|{'IsDisabled':True}
        emby.api('POST','/Users/'+uid+'/Policy',json=policy)
        # Password reset has an intermediate empty-password state. Keep the
        # account disabled until both steps succeed; failure leaves it disabled.
        if body.password:
            emby.api('POST','/Users/'+uid+'/Password',json={'ResetPassword':True})
            emby.api('POST','/Users/'+uid+'/Password',json={'CurrentPw':'','NewPw':body.password})
        if not all(re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(x)) for x in body.libraries):raise HTTPException(400,'媒体库编号无效')
        policy.update(IsDisabled=not body.enabled,EnableAllFolders=body.all_libraries,EnabledFolders=body.libraries,
            EnableVideoPlaybackTranscoding=False,EnableAudioPlaybackTranscoding=False,EnablePlaybackRemuxing=False)
        emby.api('POST','/Users/'+uid+'/Policy',json=policy)
        db.audit('emby_user','Emby家庭账号已维护',uid)
        return {'ok':True,'id':uid}

    @app.api_route('/emby/{path:path}', methods=['GET', 'HEAD', 'POST', 'DELETE'])
    async def front(path: str, request: Request):
        if '..' in path.split('/') or '\\' in path or not path or path.startswith('/'):
            raise HTTPException(400, '无效 Emby 路径')
        row = connection()
        base = row['config']['url'].rstrip('/')
        token = request.headers.get('x-emby-token') or request.query_params.get('api_key') or request.query_params.get('X-Emby-Token')
        authorization = request.headers.get('x-emby-authorization') or request.headers.get('authorization', '')
        if not token:
            match = re.search(r'Token="([^"\r\n]+)"', authorization, re.I)
            token = match[1] if match else ''
        public = path.lower() in ('users/authenticatebyname', 'system/info/public')
        headers = {k: v for k, v in request.headers.items() if k.lower() in ('content-type', 'accept', 'user-agent', 'x-emby-authorization', 'authorization', 'x-emby-client', 'x-emby-device-id', 'x-emby-device-name', 'x-emby-client-version')}
        headers['X-Emby-Token'] = token or ''
        params = [(k, v) for k, v in request.query_params.multi_items() if k.lower() not in ('api_key', 'x-emby-token')]
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
            user = None
            if not public:
                if not token:
                    raise HTTPException(401, '需要 Emby 用户授权')
                verified = await client.get(base + '/Users/Me', headers=headers)
                if verified.status_code != 200:
                    raise HTTPException(401, 'Emby 用户授权无效')
                user = verified.json()
                if not user.get('Id') or user.get('Policy', {}).get('IsDisabled'):
                    raise HTTPException(403, 'Emby 账号已停用')
            elif request.method == 'POST':
                from .standalone import rate
                rate('emby-login:' + request.client.host)
            viewer = ('emby:' + user['Id'] + ':' + hashlib.sha256((token + request.headers.get('x-emby-device-id', request.query_params.get('DeviceId', ''))).encode()).hexdigest()[:24]) if user else ''
            media = re.fullmatch(r'(?:Videos/([^/]+)/stream(?:\.[A-Za-z0-9]+)?|Items/([^/]+)/Download)', path, re.I)
            if media:
                item_id = media[1] or media[2]
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', item_id):
                    raise HTTPException(400, '无效资源编号')
                item_response = await client.get(base + '/Users/' + user['Id'] + '/Items/' + item_id, headers=headers)
                if item_response.status_code != 200:
                    raise HTTPException(403, '无权访问此资源')
                item = item_response.json()
                source_id = request.query_params.get('MediaSourceId', '')
                if source_id and source_id not in {str(s.get('Id')) for s in item.get('MediaSources', [])}:
                    raise HTTPException(403, '播放版本不属于此资源')
                with db.tx() as c:
                    mapped = c.execute('SELECT 1 FROM resources WHERE emby_item_id=%s AND available AND retired_at IS NULL LIMIT 1', (item_id,)).fetchone()
                if not mapped:
                    raise HTTPException(409, '该资源尚无 Lite 映射，请完成入库后播放')
                from starlette.concurrency import run_in_threadpool
                result = await run_in_threadpool(gateway.choose, item_id, request.headers.get('user-agent', ''), request.client.host,
                    viewer=viewer, enforce=True, media_source_id=source_id, delivery=True, method=request.method)
                if result['mode'] == 'proxy':
                    return stream_proxy.response(stream_proxy.Request(ticket=result['ticket'], method=request.method,
                        range=request.headers.get('range', ''), if_range=request.headers.get('if-range', ''),
                        viewer=viewer, ua=request.headers.get('user-agent', ''), ip=request.client.host))
                return RedirectResponse(result['url'], 302, headers={'Cache-Control': 'no-store'})
            if re.search(r'(?i)(?:\.m3u8|\.ts|/hls|/transcode|/universal)', path):
                raise HTTPException(409, 'Lite 入口仅提供原文件播放，请使用支持302的客户端')
            async with client.stream(request.method, base + '/' + path, params=params, headers=headers, content=await request.body()) as upstream:
                kind = upstream.headers.get('content-type', '')
                if kind.startswith(('video/', 'audio/')) or 'application/octet-stream' in kind:
                    raise HTTPException(409, '媒体字节必须通过已授权的播放映射')
                body = bytearray()
                async for chunk in upstream.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 16 * 1024 * 1024:
                        raise HTTPException(413, 'Emby 响应超过16MiB限制')
                if path.lower().endswith('/playbackinfo') and upstream.status_code == 200:
                    import json
                    data = json.loads(body)
                    for source in data.get('MediaSources', []):
                        source.pop('TranscodingUrl', None)
                        source['SupportsTranscoding'] = False
                        source['SupportsDirectPlay'] = False
                        source['SupportsDirectStream'] = True
                        source['DirectStreamUrl'] = '/emby/Videos/' + path.split('/')[1] + '/stream?' + urlencode({'MediaSourceId': source.get('Id', ''), 'api_key': token})
                    return Response(json.dumps(data).encode(), media_type='application/json')
                if path.lower().startswith('sessions/playing') and upstream.status_code < 300 and user:
                    import json
                    event = json.loads(await request.body())
                    item_id = str(event.get('ItemId', ''))
                    with db.tx() as c:
                        if path.lower().endswith('/stopped'):
                            c.execute('DELETE FROM playback_leases WHERE viewer=%s AND item_id=%s', (viewer, item_id))
                        else:
                            c.execute("UPDATE playback_leases SET state='playing',updated_at=now(),expires_at=now()+interval '120 seconds' WHERE viewer=%s AND item_id=%s", (viewer, item_id))
                return Response(bytes(body), status_code=upstream.status_code, media_type=kind or 'application/json')
