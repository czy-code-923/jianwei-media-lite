"""Native Emby policy, confirmed with Lite administrator credentials."""
from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field
from . import db, local_signing, playback_regions, stream_proxy

class Relay(BaseModel):
    local_enabled: bool = False
    max_transfers: int = Field(default=1, ge=1, le=64)
    limit_kib: int = Field(default=4096, ge=256, le=1220704)
    seek_wait_seconds: int = Field(default=4, ge=0, le=10)
    range_cache_mib: int = Field(default=4, ge=0, le=16)
    range_cache_seconds: int = Field(default=180, ge=15, le=900)
    native_cdn_auto: bool = True

class Startup(BaseModel):
    warm_links: bool = True
    warm_on_details: bool = True
    warm_seconds: int = Field(default=8, ge=2, le=12)
    default_line: str = Field(default='',pattern=r'^(?:[a-z][a-z0-9-]{1,29})?$')
    sichuan_signing: bool = False
    sichuan_signing_proxy: str = Field(default='',max_length=96)
    sichuan_signing_ip: str = Field(default='',max_length=15)

class SimilarItems(BaseModel):
    enabled: bool

class Server(BaseModel):
    video: bool = False
    audio: bool = False
    remux: bool = False
    hardware: bool = False
    password: str = Field(min_length=1, max_length=200)

def install(app, admin):
    @app.get('/api/playback/relay', dependencies=[Depends(admin)])
    def relay():
        from .native_cdn import router
        return stream_proxy.settings()|{'native_cdn_peers':router.snapshot()}

    @app.put('/api/playback/relay', dependencies=[Depends(admin)])
    def save_relay(body: Relay):
        db.save_setting('stream_proxy', body.model_dump())
        from . import playback_ranges
        playback_ranges.get(None,body.range_cache_mib*1024**2)
        return {'ok': True}

    @app.get('/api/playback/startup', dependencies=[Depends(admin)])
    def startup():
        values=Startup().model_dump()|db.setting('playback_startup',{})
        return values|{
            'similar_items_enabled':db.setting('playback_similar_items',True),
            'sichuan_signing_status':local_signing.snapshot(values['sichuan_signing_proxy']),
        }

    @app.put('/api/playback/similar-items',dependencies=[Depends(admin)])
    def similar_items(body: SimilarItems):
        db.save_setting('playback_similar_items',body.enabled)
        message='已开启详情页类似作品' if body.enabled else '已关闭详情页类似作品'
        db.audit('playback_similar_items',message)
        return {'ok':True,'message':message}

    @app.put('/api/playback/startup', dependencies=[Depends(admin)])
    def save_startup(body: Startup):
        original=db.setting('playback_startup',{})
        changes=body.model_dump(exclude_unset=True)
        values=Startup.model_validate(original|changes).model_dump()
        if 'default_line' in changes and values['default_line'] and not any(
                line['key']==values['default_line'] and line['enabled'] for line in db.setting('playback_lines',[])):
            raise HTTPException(400,'默认入口只能绑定已启用的线路')
        proxy=local_signing.private_proxy(values['sichuan_signing_proxy'].strip())
        ip=playback_regions.public_address(values['sichuan_signing_ip'].strip())
        if values['sichuan_signing'] and (not proxy or not ip or ip.version!=4 or playback_regions.identify(str(ip))!='四川'):
            raise HTTPException(400,'请填写可由 Lite 访问的私网取链节点，以及该节点和播放器共用的四川公网 IPv4')
        if (values['sichuan_signing_proxy'] and not proxy) or (values['sichuan_signing_ip'] and (not ip or ip.version!=4)):
            raise HTTPException(400,'取链地址须为私网 HTTP 地址，出口须为公网 IPv4')
        values['sichuan_signing_proxy']=proxy
        values['sichuan_signing_ip']=str(ip) if ip else ''
        db.save_setting('playback_startup',values)
        return {'ok':True}

    @app.get('/api/playback/server', dependencies=[Depends(admin)])
    def server(): return db.setting('server_playback', {'video': False, 'audio': False, 'remux': False, 'hardware': False})

    @app.put('/api/playback/server', dependencies=[Depends(admin)])
    def save_server(body: Server, request: Request):
        from .admin_accounts import check
        if not check(request, body.password): raise HTTPException(403, '当前 Lite 管理员密码不正确')
        if body.hardware: raise HTTPException(400, 'Lite 不启用硬件编码')
        from .lite_emby import apply_policy
        result = apply_policy(body.model_dump())
        db.audit('server_playback', '已将转码/remux策略应用到现有Emby用户')
        return result
