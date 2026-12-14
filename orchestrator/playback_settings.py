"""Native Emby policy, confirmed with Lite administrator credentials."""
from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field
from . import db, stream_proxy

class Relay(BaseModel):
    local_enabled: bool = False
    max_transfers: int = Field(default=1, ge=1, le=2)
    limit_kib: int = Field(default=4096, ge=256, le=1220704)

class Server(BaseModel):
    video: bool = False
    audio: bool = False
    remux: bool = False
    hardware: bool = False
    password: str = Field(min_length=1, max_length=200)

def install(app, admin):
    @app.get('/api/playback/relay', dependencies=[Depends(admin)])
    def relay(): return stream_proxy.settings()

    @app.put('/api/playback/relay', dependencies=[Depends(admin)])
    def save_relay(body: Relay):
        db.save_setting('stream_proxy', body.model_dump())
        return {'ok': True}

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
