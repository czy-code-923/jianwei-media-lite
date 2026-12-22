"""Emby is the password authority for shared household members."""
import re
import secrets
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from . import db
from .adapters import Emby,UpstreamError,Deferred
from .security import digest,endpoint


def valid_user(user):
    policy=user.get('Policy') or {}
    return (re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(user.get('Id',''))) and user.get('Name')
            and not policy.get('IsAdministrator') and not policy.get('IsDisabled')
            and user.get('HasConfiguredPassword',user.get('HasPassword')) is not False)


def owner(connector,uid):return 'emby:'+str(connector)+':'+uid


def authenticate(username,password):
    accounts=db.connectors('emby')
    if len(accounts)!=1:raise HTTPException(401,'账号或密码不正确')
    row=accounts[0];base=row['config']['url'].rstrip('/')
    host=urlsplit(base).hostname
    headers={'X-Emby-Authorization':'Emby Client="Jianwei Lite", Device="Lite sign in", DeviceId="jw-household-'+digest(username.casefold())[:22]+'", Version="1"'}
    try:
        endpoint(base,bool(row['config'].get('allow_private')),{host})
        with httpx.Client(timeout=8,trust_env=False,follow_redirects=False) as client:
            response=client.post(base+'/Users/AuthenticateByName',headers=headers,json={'Username':username,'Pw':password})
            if response.status_code in (400,401,403,404):raise HTTPException(401,'账号或密码不正确')
            if response.status_code!=200:raise HTTPException(503,'Emby 登录暂不可用')
            result=response.json();token=result.get('AccessToken');user=result.get('User') or {}
            if token:
                try:client.post(base+'/Sessions/Logout',headers=headers|{'X-Emby-Token':token})
                except httpx.HTTPError:pass
    except HTTPException:raise
    except (RuntimeError,httpx.HTTPError,ValueError):raise HTTPException(503,'Emby 登录暂不可用') from None
    if not token or not valid_user(user) or user['Name'].casefold()!=username.casefold():raise HTTPException(401,'账号或密码不正确')
    return row,user


def sign_in(username,password):
    row,user=authenticate(username,password)
    key=owner(row['id'],user['Id']);session=secrets.token_urlsafe(40)
    with db.tx() as c:
        c.execute('INSERT INTO lite_emby_members(owner_key,connector_id,user_id,username) VALUES(%s,%s,%s,%s) ON CONFLICT(owner_key) DO UPDATE SET username=excluded.username',
                  (key,row['id'],user['Id'],user['Name']))
        c.execute("INSERT INTO lite_emby_member_sessions(token_hash,owner_key,expires_at) VALUES(%s,%s,now()+interval '8 hours')",(digest(session),key))
    return session


def member(token):
    with db.tx() as c:
        result=c.execute("""SELECT user_id,username,owner_key,connector_id,checked_at<now()-interval '60 seconds' AS stale
          FROM lite_emby_member_sessions s JOIN lite_emby_members m USING(owner_key)
          JOIN connectors a ON a.id=m.connector_id AND a.enabled
          WHERE s.token_hash=%s AND s.expires_at>now() AND a.config->>'deleted' IS DISTINCT FROM 'true'""",(digest(token),)).fetchone()
    if not result:return None
    if result['stale']:
        row=next((row for row in db.connectors('emby') if row['id']==result['connector_id']),None)
        if not row:return None
        try:user=Emby(row).api('GET','/Users/'+result['user_id']).json()
        except Deferred:raise HTTPException(503,'Emby 登录状态稍后可查，请重试') from None
        except UpstreamError as error:
            if error.status==404:return None
            raise HTTPException(503,'Emby 登录状态暂时无法核实') from None
        if not valid_user(user) or user['Id']!=result['user_id']:return None
        result['username']=user['Name']
        with db.tx() as c:
            c.execute('UPDATE lite_emby_members SET username=%s WHERE owner_key=%s',(user['Name'],result['owner_key']))
            if not c.execute('UPDATE lite_emby_member_sessions SET checked_at=now() WHERE token_hash=%s RETURNING token_hash',(digest(token),)).fetchone():return None
    return {'username':result['username'],'owner_key':result['owner_key']}


def revoke(c,connector,uid,name=None):
    key=owner(connector,uid)
    c.execute('DELETE FROM lite_emby_member_sessions WHERE owner_key=%s',(key,))
    if name:c.execute('UPDATE lite_emby_members SET username=%s WHERE owner_key=%s',(name,key))
