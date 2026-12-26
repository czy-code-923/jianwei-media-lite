"""Publish client URLs to household members without changing playback authorization."""
from html import escape
import re
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID,uuid4

from fastapi import Depends,HTTPException,Request
from fastapi.responses import HTMLResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel,Field

from . import db,household_access,lite_emby,playback_address,playback_lines,standalone
from .adapters import Deferred,UpstreamError


HOST=re.compile(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?',re.I)
PATH=re.compile(r'(?:/[A-Za-z0-9._~-]+)*/?')
MEMBER=re.compile(r'(?:emby:[a-f0-9-]{36}:[A-Za-z0-9_-]{1,100}|lite:[^\x00-\x1f\x7f]{1,100})')
PUBLIC={'mode':'all','members':[]}


class Visibility(BaseModel):
    mode:Literal['all','admin','allow','exclude']='all'
    members:list[str]=Field(default_factory=list,max_length=100)

    def stored(self):
        members=list(dict.fromkeys(self.members)) if self.mode in ('allow','exclude') else []
        if any(not MEMBER.fullmatch(key) for key in members):raise HTTPException(400,'请选择有效的家庭账号')
        return {'mode':self.mode,'members':members}


class ExternalEntry(BaseModel):
    id:UUID|None=None
    name:str=Field(min_length=1,max_length=60)
    url:str=Field(min_length=10,max_length=600)
    probe_path:str=Field(default='',max_length=400)
    visibility:Visibility=Field(default_factory=Visibility)


def safe_path(value):
    if not PATH.fullmatch(value) or any(part in ('.','..') for part in value.split('/')):
        raise HTTPException(400,'请输入有效的 HTTPS 播放地址和检测路径')
    return value.rstrip('/')


def external_url(value):
    if re.search(r'[\x00-\x20\\\x7f]',value.strip()) or any(c in value for c in '?#'):
        raise HTTPException(400,'播放地址须使用 HTTPS，且不含参数或登录信息')
    try:
        parsed=urlsplit(value.strip())
        host=parsed.hostname or ''
        port=parsed.port
    except ValueError:
        raise HTTPException(400,'请输入有效的 HTTPS 播放地址') from None
    if (parsed.scheme!='https' or not HOST.fullmatch(host) or parsed.username is not None
            or parsed.password is not None or port==0 or host.endswith(('.local','.localhost','.internal'))):
        raise HTTPException(400,'请输入带有效公网域名的 HTTPS 播放地址')
    origin='https://'+host+(f':{port}' if port not in (None,443) else '')
    return origin,safe_path(parsed.path)


def default_probe(path):
    return path+'/route-status' if re.search(r'(?:^|/)emby(?:/line/[a-z0-9-]+)?$',path) else path+'/emby/route-status'


def audience(visibility,key):
    mode=visibility['mode']
    return (mode=='all' or (mode=='allow' and key in visibility['members'])
            or (mode=='exclude' and key not in visibility['members']))


def member_key(value):
    return value['owner_key'] if value['owner_key'].startswith('emby:') else 'lite:'+value['username'].casefold()


def entries(cfg=None,routing=None):
    cfg=db.setting('playback_entrances',{}) if cfg is None else cfg
    routing=playback_lines.routing_settings(with_address=True) if routing is None else routing
    domain=routing.get('domain',{})
    records=[]
    if domain.get('enabled'):
        policies=playback_address.policies(routing)
        primary=domain.get('playback')
        hosts=([{'host':primary,'line':'','name':'主播放域名'}] if primary else [])+[
            {**alias,'name':'独立播放域名'} for alias in domain.get('playback_aliases',[])]
        named=[line for line in routing.get('playback_lines',[]) if line['enabled']]
        for item in hosts:
            host=item['host']
            if not HOST.fullmatch(host):continue
            key='host:'+host
            setting=cfg.get('domains',{}).get(host,PUBLIC)
            origin='https://'+host
            for label,title,path,kind in [(key,item['name'],'','domain')]+[
                    ('line:'+host+':'+line['key'],line['name'],'/emby/line/'+line['key'],'line')
                    for line in named if not item['line'] or line['key']==item['line']]:
                override=cfg.get('lines',{}).get(label) if kind=='line' else None
                records.append({'id':label,'name':title,'kind':kind,'url':origin+path,'address_policy':policies[host],
                    'probe':origin+default_probe(path),'visibility':setting if override is None else override,
                    'audience_id':label if override is not None else key,'inherits_visibility':kind=='line' and override is None})
    for item in cfg.get('external',[]):
        origin,path=external_url(item['url'])
        probe=item.get('probe_path') or default_probe(path)
        records.append(item|{'kind':'external','probe':origin+probe,'audience_id':item['id']})
    return records


def permitted(request,admin):
    try:admin(request)
    except HTTPException as error:
        if error.status_code!=401:raise
        return False,member_key(standalone.member(request))
    return True,''


def visible(request,admin):
    is_admin,key=permitted(request,admin)
    rows=entries()
    if is_admin:return rows
    return [{k:item[k] for k in ('id','name','url','kind','address_policy') if k in item}
            for item in rows if audience(item['visibility'],key)]


def edit(update):
    with db.tx() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(67922221)')
        row=conn.execute("SELECT value FROM settings WHERE key='playback_entrances' FOR UPDATE").fetchone()
        cfg={'external':[],'domains':{},'lines':{}}|(row['value'] if row else {})
        update(cfg)
        conn.execute("""INSERT INTO settings(key,value) VALUES('playback_entrances',%s)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""",(Jsonb(cfg),))
        db.audit('playback_entrances','已更新可见播放地址',conn=conn)


def install(app,admin):
    @app.get('/api/lite/playback-entrances')
    def view(request:Request):return {'items':visible(request,admin)}

    @app.get('/api/playback/entrance-members',dependencies=[Depends(admin)])
    def members():
        with db.tx() as conn:
            result=[{'id':'lite:'+row['username'].casefold(),'name':row['username']} for row in conn.execute(
                'SELECT username FROM lite_users WHERE enabled ORDER BY lower(username)').fetchall()]
        accounts=db.connectors('emby')
        partial=False
        if len(accounts)==1:
            account=accounts[0]
            try:users=lite_emby.HouseholdEmby(account).api('GET','/Users').json()
            except (Deferred,UpstreamError):users=[];partial=True
            for user in users:
                if household_access.valid_user(user):
                    result.append({'id':household_access.owner(account['id'],user['Id']),'name':user['Name']})
        return {'items':result,'partial':partial}

    @app.put('/api/playback/entrances/domain/{host}',dependencies=[Depends(admin)])
    def save_domain(host:str,body:Visibility):
        if not any(item['id']=='host:'+host for item in entries()):raise HTTPException(404,'播放域名已移除')
        def update(cfg):cfg['domains'][host]=body.stored()
        edit(update)
        return {'ok':True,'message':'家庭可见范围已保存'}

    @app.put('/api/playback/entrances/line/{host}/{line}',dependencies=[Depends(admin)])
    def save_line(host:str,line:str,body:Visibility|None=None):
        key=f'line:{host}:{line}'
        valid={entry['id'] for entry in entries() if entry['kind']=='line'}
        if key not in valid:raise HTTPException(404,'此规则线路未启用或已移除')
        def update(cfg):
            overrides={k:v for k,v in cfg['lines'].items() if k in valid and k!=key}
            if body is not None:overrides[key]=body.stored()
            cfg['lines']=overrides
        edit(update)
        return {'ok':True,'message':'此播放地址已恢复继承域名设置' if body is None else '此播放地址的可见范围已保存'}

    @app.put('/api/playback/entrances/external',dependencies=[Depends(admin)])
    def save_external(body:ExternalEntry):
        origin,path=external_url(body.url)
        name=body.name.strip()
        if not name:raise HTTPException(400,'请输入播放线路名称')
        probe=safe_path(body.probe_path) if body.probe_path else ''
        if body.probe_path and not probe:raise HTTPException(400,'检测路径须指向有效的线路接口')
        if any(row['url']==origin+path and row['kind']!='external' for row in entries()):
            raise HTTPException(409,'此地址已由 Lite 管理，请在域名列表配置')
        item={'id':'external:'+str(body.id or uuid4()),'name':name,'url':origin+path,'probe_path':probe,'visibility':body.visibility.stored()}
        def update(cfg):
            old=[x for x in cfg['external'] if x['id']!=item['id']]
            if body.id and len(old)==len(cfg['external']):raise HTTPException(404,'这条外部线路已移除')
            if len(old)>=40 or any(x['url']==item['url'] for x in old):raise HTTPException(409,'播放地址重复或已达到 40 条外部线路上限')
            cfg['external']=old+[item]
        edit(update)
        return {'ok':True,'message':'外部播放地址已保存'}

    @app.delete('/api/playback/entrances/external/{uid}',dependencies=[Depends(admin)])
    def remove_external(uid:UUID):
        def update(cfg):cfg['external']=[item for item in cfg['external'] if item['id']!='external:'+str(uid)]
        edit(update)
        return {'ok':True,'message':'已移除后台展示的外部线路'}

    @app.put('/api/playback/entrances/external/{uid}/visibility',dependencies=[Depends(admin)])
    def save_external_visibility(uid:UUID,body:Visibility):
        def update(cfg):
            row=next((item for item in cfg['external'] if item['id']=='external:'+str(uid)),None)
            if not row:raise HTTPException(404,'这条外部线路已移除')
            row['visibility']=body.stored()
        edit(update)
        return {'ok':True,'message':'家庭可见范围已保存'}

    @app.get('/playback-check/{entry_id}')
    def check(request:Request,entry_id:str):
        is_admin,key=permitted(request,admin)
        row=next((row for row in entries() if row['id']==entry_id and (is_admin or audience(row['visibility'],key))),None)
        if not row:raise HTTPException(404,'播放线路未开放或已移除')
        origin,_=external_url(row['probe'])
        probe=escape(row['probe']);name=escape(row['name']);url=escape(row['url'])
        return HTMLResponse(f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1"><title>播放线路检测</title>
        <link rel="stylesheet" href="/static/playback-check.css">
        <main id="playback-check" data-probe="{probe}"><h1>{name}</h1><p class="address">{url}</p>
        <p id="check-result" role="status">正在从当前设备检测 HTTPS 和地区规则…</p><dl id="check-fields" hidden></dl>
        <div class="controls"><button type="button" id="check-retry">重新检测</button>
        <a href="{probe}" target="_blank" rel="noopener noreferrer">打开线路诊断</a></div></main>
        <script src="/static/playback-check.js" defer></script></html>''',headers={
            'Content-Security-Policy':"default-src 'none'; script-src 'self'; style-src 'self'; connect-src "+origin+"; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"})
