"""Small public Lite identity and opt-in changes to a single native Emby server."""
import base64
import io
import json
import re
import unicodedata
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, HTTPException, Response
from fastapi.responses import FileResponse
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from . import db, lite_emby
from .adapters import UpstreamError, account_slot
from .security import GuardError, digest

DEFAULT_NAME = '见微 · 媒体管家 Lite'
DEFAULT_ICON = '/static/jianwei-icon.svg'
SETTING = 'lite_branding'
ROOT = '/api/lite/branding'
MAX_B64 = 120 * 1024  # Stay below the global 128 KiB JSON body limit.
CONFIG = '/System/Configuration'
WEB = CONFIG + '/branding'
START = '/* jianwei-media-lite icon begin */'
END = '/* jianwei-media-lite icon end */'
DATA = 'data:image/png;base64,'


class Branding(BaseModel, extra='forbid'):
    name: str | None = Field(None, max_length=40)
    icon: str | None = Field(None, max_length=MAX_B64)


class EmbyBranding(Branding):
    revision: str = Field(pattern='^[a-f0-9]{64}$')


class CssPreview(BaseModel, extra='forbid'):
    icon: str = Field(min_length=1, max_length=MAX_B64)


def display_name(value):
    text = unicodedata.normalize('NFC', value).strip()
    if not text or len(text) > 40 or any(
        ch in '<>' or unicodedata.category(ch) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for ch in value
    ):
        raise HTTPException(422, '名称限 1 至 40 个字符，不可包含换行、隐藏控制符或尖括号')
    return text


def normalize_icon(encoded):
    """Only canonical, static PNG pixels can reach a public URL or CSS."""
    try:
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(raw), formats=('PNG', 'JPEG', 'WEBP')) as source:
            if max(source.size) > 1024 or getattr(source, 'is_animated', False):
                raise ValueError()
            pixels = ImageOps.exif_transpose(source).convert('RGBA')
            pixels.thumbnail((128, 128), Image.Resampling.LANCZOS)
            if not pixels.getbbox():
                raise ValueError()
            canvas = Image.new('RGBA', (128, 128))
            canvas.paste(pixels, ((128 - pixels.width) // 2, (128 - pixels.height) // 2))
            out = io.BytesIO()
            canvas.save(out, 'PNG')
            return base64.b64encode(out.getvalue()).decode('ascii')
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(422, '请使用有效的静态 PNG、JPEG 或 WebP 图标') from None


def public_identity():
    saved = db.setting(SETTING, {})
    icon = saved.get('icon')
    return {'name': saved.get('name') or DEFAULT_NAME, 'custom_icon': bool(icon),
            'icon_url': ROOT + '/icon?v=' + digest(icon)[:16] if icon else DEFAULT_ICON}


def icon_css(icon):
    return (START + '\n:root .pageTitleWithDefaultLogo, :root .navDrawerLogo {'
            f'background-image:url("{DATA}{icon}")!important;'
            'background-position:left center!important;background-size:contain!important;'
            'background-repeat:no-repeat!important;}\n' + END)


def split_css(css):
    """Only remove the exact block we generated. Preserve all other CSS."""
    if START not in css and END not in css:
        return css, ''
    before, _, rest = css.partition(START)
    content, _, after = rest.partition(END)
    match = re.search(re.escape(DATA) + r'([a-zA-Z0-9+/=]{1,122880})"', content)
    if (css.count(START) != 1 or css.count(END) != 1 or not match or
            icon_css(match[1]) != START + content.replace('\r\n', '\n') + END):
        raise HTTPException(409, 'Emby 中的 Lite 图标样式已被手动编辑，请先在原生设置中核对，未覆盖原样式')
    return before + after, match[1]


class Native:
    def __init__(self, client):
        self.server = lite_emby.HouseholdEmby(lite_emby.connection())
        self.client = client
        self.token = self.server.secret.get('token')
        if not self.token:
            raise HTTPException(409, '请先配置 Emby 管理密钥')

    def request(self, path, body=None):
        # The named configuration is optional. Its absence or restricted ACL
        # must not put an otherwise working playback account into a circuit break.
        with account_slot(self.server.row):
            result = self.client.request('GET' if body is None else 'POST', self.server.base + path,
                                         headers={'X-Emby-Token': self.token}, json=body)
            if not result.is_success:
                raise HTTPException(502, 'Emby 未接受此配置请求，请检查版本和管理权限')
            return result

    def read(self, target):
        path = CONFIG if target == 'name' else WEB
        data = self.request(path).json()
        if not isinstance(data, dict):
            raise HTTPException(502, 'Emby 配置格式不正确')
        revision = digest(json.dumps([str(self.server.row['id']), self.server.base, path, data], sort_keys=True))
        if target == 'name':
            if 'ServerName' not in data and 'HttpServerPortNumber' not in data:
                raise HTTPException(409, '此 Emby 版本未提供服务器名称设置')
            return data, {'revision': revision, 'name': data.get('ServerName') or ''}
        css = data.get('CustomCss') or ''
        if not isinstance(css, str):
            raise HTTPException(502, '无法识别 Emby 网页样式')
        original, icon = split_css(css)
        supported = 'CustomCss' in data
        if not supported:
            # A fresh install may omit all unset fields. Never overwrite an
            # existing style if it was not returned by the configuration API.
            try:
                probe = self.request('/Branding/Css')
                supported = probe.headers.get('content-type', '').split(';')[0].lower() == 'text/css' and not probe.text.strip()
            except HTTPException:
                supported = False
        return data, {'revision': revision, 'can_write': supported,
                      'icon_url': DATA + icon if icon else '', 'has_other_css': bool(original.strip())}

    def update(self, body, conn):
        if (body.name is None) == (body.icon is None):
            raise HTTPException(422, '请单独修改服务器名称或网页图标')
        target = 'icon' if body.icon is not None else 'name'
        value = display_name(body.name) if target == 'name' else (normalize_icon(body.icon) if body.icon else '')
        current, summary = self.read(target)
        if body.revision != summary['revision']:
            raise HTTPException(409, 'Emby 配置已变化，请重新打开设置后再保存')
        if target == 'icon':
            if not summary['can_write']:
                raise HTTPException(409, '未确认此 Emby 支持自定义 CSS，未写入')
            original, _ = split_css(current.get('CustomCss') or '')
            path, key = WEB, 'CustomCss'
            value = original + (icon_css(value) if value else '')
            message = '已核对 Emby 网页样式。请刷新自托管的网页查看效果。'
        else:
            path, key = CONFIG, 'ServerName'
            message = '已核对 Emby 服务器名称。客户端可能需要重新连接。'
        if (current.get(key) or '') == value:
            return {'message': '配置未变化'}
        self.request(path, current | {key: value})
        saved = self.request(path).json()
        if not isinstance(saved, dict) or (saved.get(key) or '') != value:
            raise HTTPException(502, '已提交，但回读结果与预期不符，请核对 Emby 原生设置')
        db.audit('branding', '已修改 Emby ' + ('网页图标' if target == 'icon' else '服务器名称'),
                 self.server.row['id'], conn=conn)
        return {'message': message}


def native_request(target, body=None):
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            native = Native(client)
            if body is None:
                return native.read(target)[1]
            with db.tx() as conn:
                if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtext('lite_emby_branding')) AS ok").fetchone()['ok']:
                    raise HTTPException(409, '其他管理员正在修改 Emby 显示设置，请稍后重试')
                return native.update(body, conn)
    except (UpstreamError, GuardError, httpx.HTTPError, ValueError):
        raise HTTPException(502, '未能核实 Emby 配置，请检查连接并重新读取原生设置') from None


def install(app, admin):
    @app.get(ROOT)
    def identity():
        return public_identity()

    @app.get(ROOT + '/icon')
    @app.get('/favicon.ico')
    def icon():
        saved = db.setting(SETTING, {}).get('icon')
        if not saved:
            return FileResponse(Path(__file__).with_name('static') / 'jianwei-icon.svg', media_type='image/svg+xml')
        return Response(base64.b64decode(saved, validate=True), media_type='image/png')

    @app.put(ROOT, dependencies=[Depends(admin)])
    def save(body: Branding):
        changes = {}
        if body.name is not None:
            changes['name'] = display_name(body.name)
        if body.icon is not None:
            changes['icon'] = normalize_icon(body.icon) if body.icon else ''
        if not changes:
            raise HTTPException(422, '请提供名称或图标')
        with db.tx() as conn:
            db.update_settings_object(SETTING, changes, conn)
            db.audit('branding', '已修改 Lite 显示设置', details={'fields': list(changes)}, conn=conn)
        return public_identity()

    @app.get(ROOT + '/emby', dependencies=[Depends(admin)])
    def read_emby(target: Literal['name', 'icon'] = 'name'):
        return native_request(target)

    @app.put(ROOT + '/emby', dependencies=[Depends(admin)])
    def save_emby(body: EmbyBranding):
        return native_request(None, body)

    @app.post(ROOT + '/emby/css', dependencies=[Depends(admin)])
    def preview_css(body: CssPreview):
        return {'css': icon_css(normalize_icon(body.icon))}
