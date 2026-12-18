"""Keep authenticated playback private at the edge and manage a scoped bypass."""
import re
import time

import httpx
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr
from starlette.datastructures import MutableHeaders

from . import db

PHASE='http_request_cache_settings'
API='https://api.cloudflare.com/client/v4'


class PrivatePlaybackCache:
    def __init__(self, app):
        self.app=app

    async def __call__(self, scope, receive, send):
        if scope['type']!='http' or not scope['path'].lower().startswith('/emby/'):
            return await self.app(scope,receive,send)

        async def private(message):
            if message['type']=='http.response.start':
                headers=MutableHeaders(scope=message)
                headers['Cache-Control']='private, no-store'
                headers['Cloudflare-CDN-Cache-Control']='no-store'
                headers['CDN-Cache-Control']='no-store'
            await send(message)

        await self.app(scope,receive,private)


class Rule(BaseModel):
    host: str = Field(pattern=r'^[a-z0-9.-]{3,253}$')
    zone_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    token: SecretStr = Field(min_length=15,max_length=250)


def configured_hosts():
    domain=db.setting('domain',{})
    hosts=[domain.get('playback'),*(a.get('host') for a in domain.get('playback_aliases',[]))]
    return [x for x in hosts if domain.get('enabled') and x and re.fullmatch(r'[a-z0-9.-]{3,253}',x)]


def update(body, apply=False):
    if body.host not in configured_hosts():
        raise HTTPException(400,'只能管理 Lite 已配置的播放域名')
    base=f'/zones/{body.zone_id}'
    ref='jianwei_lite_playback_'+body.host.replace('.','_').replace('-','_')
    rule={'ref':ref,'description':'Jianwei Lite private playback '+body.host,'enabled':True,
          'expression':f'(http.host eq "{body.host}")','action':'set_cache_settings',
          'action_parameters':{'cache':False}}
    with httpx.Client(base_url=API,headers={'Authorization':'Bearer '+body.token.get_secret_value()},
                      timeout=12,trust_env=False,follow_redirects=False) as client:
        def call(method,path,payload=None):
            try:response=client.request(method,path,**({'json':payload} if payload is not None else {}))
            except httpx.HTTPError:raise HTTPException(502,'Cloudflare API 暂不可用') from None
            if response.status_code in (401,403):
                raise HTTPException(403,'Cloudflare 拒绝访问，请使用该区域的 Cache Rules 编辑令牌')
            if method=='GET' and response.status_code==404:return {}
            try:
                data=response.json()
                if response.is_success and data.get('success'):return data['result']
            except (ValueError,KeyError):pass
            raise HTTPException(502,f'Cloudflare 未接受规则请求（HTTP {response.status_code}）')

        endpoint=base+'/rulesets/phases/'+PHASE+'/entrypoint'
        ruleset=call('GET',endpoint)
        def matches(entry):
            return (entry and all(entry.get(k)==rule[k] for k in ('enabled','expression','action'))
                    and entry.get('action_parameters',{}).get('cache') is False)

        existing=next((x for x in reversed(ruleset.get('rules',[])) if x.get('ref')==ref or matches(x)),None)
        current=matches(existing)
        # Cloudflare applies the last matching setting. Keep our exact-host
        # rule last without replacing other rules or their settings.
        if apply and (not current or ruleset.get('rules',[])[-1]['id']!=existing['id']):
            if not ruleset:
                ruleset=call('POST',base+'/rulesets',{'name':'Lite playback cache settings','kind':'zone','phase':PHASE,'rules':[rule]})
            elif existing:
                position={'after':ruleset['rules'][-1]['id']} if existing['id']!=ruleset['rules'][-1]['id'] else {}
                ruleset=call('PATCH',base+'/rulesets/'+ruleset['id']+'/rules/'+existing['id'],rule|({'position':position} if position else {}))
            else:
                ruleset=call('POST',base+'/rulesets/'+ruleset['id']+'/rules',rule)
            existing=next((x for x in ruleset.get('rules',[]) if x.get('ref')==ref),None)
            current=bool(matches(existing))
            if not current:raise HTTPException(502,'Cloudflare 返回后仍未确认规则生效')
    return {'host':body.host,'configured':bool(current),'last':bool(existing and ruleset['rules'][-1]['id']==existing['id'])}


def install(app,admin,control=None):
    def register_host_config():
        # An externally proxied installation can be set up from the host CLI,
        # before the web application's domain settings have been initialized.
        if control is None or db.setting('domain',None) is not None:return
        try:domain=control('status').get('domain') or {}
        except HTTPException:return
        if domain.get('enabled') and domain.get('mode') in ('external','managed'):
            from psycopg.types.json import Jsonb
            with db.tx() as c:
                c.execute("INSERT INTO settings(key,value) VALUES('domain',%s) ON CONFLICT(key) DO NOTHING",(Jsonb(domain),))

    @app.get('/api/playback/cloudflare',dependencies=[Depends(admin)])
    def settings():
        register_host_config()
        hosts=configured_hosts()
        return {'hosts':hosts,'origin_protected':True,'checks':{host:db.setting('playback_edge:'+host,{}) for host in hosts}}

    @app.post('/api/playback/cloudflare/check',dependencies=[Depends(admin)])
    def check(body:Rule):
        register_host_config()
        result=update(body)|{'checked_at':int(time.time())}
        db.save_setting('playback_edge:'+body.host,result)
        return result

    @app.post('/api/playback/cloudflare/apply',dependencies=[Depends(admin)])
    def apply(body:Rule):
        register_host_config()
        result=update(body,True)|{'checked_at':int(time.time())}
        db.save_setting('playback_edge:'+body.host,result)
        db.audit('playback_edge','已更新指定播放域名的 Cloudflare 缓存旁路',body.host)
        return result
