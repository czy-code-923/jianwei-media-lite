"""Synchronize only the bound native Emby administrator."""
from contextlib import contextmanager, suppress
import ipaddress
import re
import socket
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from . import db, lite_emby
from .security import endpoint, password_check

TARGET = 'rn-media-admin'
SETTING = 'emby_admin_password_sync'
LOCK = 67922180


def read(conn, key, default=None):
    row = conn.execute('SELECT value FROM settings WHERE key=%s', (key,)).fetchone()
    return row['value'] if row else default


def write(conn, key, value):
    conn.execute('''INSERT INTO settings(key,value) VALUES(%s,%s)
      ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()''', (key,Jsonb(value)))


@contextmanager
def serialized():
    with db.pool().connection() as conn:
        locked = conn.execute('SELECT pg_try_advisory_lock(%s) AS acquired', (LOCK,)).fetchone()['acquired']
        try:
            conn.commit()
            if not locked:
                raise HTTPException(409,'另一项管理员密码操作正在进行，请稍后再试')
            yield conn
        finally:
            if locked:
                conn.rollback()
                conn.execute('SELECT pg_advisory_unlock(%s)', (LOCK,))
                conn.commit()


def summary(state):
    return {'enabled':bool(state.get('binding')), 'pending':bool(state.get('pending')), 'target':TARGET}


def unavailable():
    return HTTPException(503,'Emby 管理接口暂不可用，Lite 密码尚未更新，请稍后重试')


class NativeAdmin:
    def __init__(self, client, row):
        self.client = client
        self.connector_id = str(row['id'])
        base = row['config']['url'].rstrip('/')
        parts = urlsplit(base)
        private = bool(row['config'].get('allow_private'))
        self.base = endpoint(base, private, {parts.hostname})
        if parts.scheme != 'https':
            addresses={ipaddress.ip_address(value[4][0]) for value in socket.getaddrinfo(parts.hostname,parts.port or 80)}
            if not private or not addresses or any(not (ip.is_private or ip.is_loopback) for ip in addresses):
                raise HTTPException(409,'同步密码要求 HTTPS 或已配置的私网 Emby 连接')
        self.headers = {'X-Emby-Authorization':
                        f'Emby Client="Jianwei Lite", Device="Password sync", DeviceId="{uuid4().hex}", Version="1"'}
        self.tokens = []
        self.management_token = lite_emby.HouseholdEmby(row).secret.get('token','')
        server = self.request('GET','/System/Info/Public').json().get('Id')
        if not isinstance(server,str) or not server:
            raise unavailable()
        self.server = server

    def request(self, method, path, *, token='', **kwargs):
        headers = self.headers | ({'X-Emby-Token':token} if token else {})
        return self.client.request(method,self.base+path,headers=headers,**kwargs)

    def login(self, password):
        response = self.request('POST','/Users/AuthenticateByName',json={'Username':TARGET,'Pw':password})
        if response.status_code in (400,401,403):
            return None
        if response.status_code!=200:
            raise unavailable()
        result = response.json()
        token, user = result.get('AccessToken'), result.get('User') or {}
        policy = user.get('Policy') or {}
        uid = user.get('Id','')
        if isinstance(token,str) and token:
            self.tokens.append(token)
        if (not isinstance(token,str) or not token or user.get('Name')!=TARGET or not policy.get('IsAdministrator') or policy.get('IsDisabled')
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',uid)
                or result.get('ServerId',self.server)!=self.server):
            raise HTTPException(409,'原生 Emby 管理员身份不符合绑定要求')
        return {'connector':self.connector_id,'server':self.server,'user':uid},token

    def ensure_idle(self, conn, binding):
        uid = binding['user']
        active = conn.execute('''SELECT 1 FROM emby_active_devices
             WHERE connector_id=%s AND user_id=%s AND expires_at>now() LIMIT 1''',
                              (self.connector_id,uid)).fetchone()
        response = self.request('GET','/Sessions',token=self.management_token)
        if not response.is_success:
            raise unavailable()
        if active or any(str(session.get('UserId'))==uid and session.get('NowPlayingItem')
                         for session in response.json()):
            raise HTTPException(409,'原生 Emby 管理员正在播放，结束该账号的播放后再同步密码')

    def close(self):
        for token in self.tokens:
            with suppress(httpx.HTTPError):
                self.request('POST','/Sessions/Logout',token=token,timeout=1)


@contextmanager
def native_admin():
    try:
        row = lite_emby.connection()
        with httpx.Client(timeout=httpx.Timeout(5,connect=2),trust_env=False,follow_redirects=False) as client:
            remote = NativeAdmin(client,row)
            try:
                yield remote
            finally:
                remote.close()
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError):
        raise unavailable() from None


def configure(conn, enable, current):
    state = read(conn,SETTING,{})
    if state.get('pending'):
        raise HTTPException(409,'上次密码同步结果待确认，请在修改密码中用同一个新密码重试')
    if not enable:
        write(conn,SETTING,{})
        return
    with native_admin() as remote:
        session = remote.login(current)
        if session is None:
            raise HTTPException(409,'请先使 Lite 与 rn-media-admin 的当前密码一致，再开启同步')
        write(conn,SETTING,{'binding':session[0]})


def matched(session, binding):
    if session is not None and session[0]!=binding:
        raise HTTPException(409,'Emby 管理员或服务器绑定已变化，请检查当前连接')
    return session


def synchronize(conn, state, account, new_hash):
    binding, pending = state['binding'], state.get('pending')
    if pending and (pending['username']!=account.username or not password_check(account.new_password,pending['hash'])):
        raise HTTPException(409,'请用上一次的相同新密码及账号重试待确认的同步')
    with native_admin() as remote:
        if (remote.connector_id,remote.server)!=(binding['connector'],binding['server']):
            raise HTTPException(409,'Emby 服务器绑定已变化，请检查当前连接')
        if pending and matched(remote.login(account.new_password),binding):
            return
        previous = matched(remote.login(account.password),binding)
        if previous is None:
            raise HTTPException(409,'Emby 不接受当前 Lite 密码，Lite 密码尚未更新')
        remote.ensure_idle(conn,binding)
        if not pending:
            # Only a password hash is kept. If the request dies after Emby
            # commits, submitting the same change can finish it without a reset.
            write(conn,SETTING,state|{'pending':{'username':account.username,'hash':new_hash}})
            conn.commit()
        try:
            remote.request('POST','/Users/'+binding['user']+'/Password',token=previous[1],
                           json={'CurrentPw':account.password,'NewPw':account.new_password})
        except httpx.TransportError:
            pass  # A timed-out write may already have taken effect.
        if not matched(remote.login(account.new_password),binding):
            if matched(remote.login(account.password),binding):
                write(conn,SETTING,{'binding':binding})
                conn.commit()
                raise HTTPException(409,'Emby 未接受新密码，两边仍保留原密码')
            raise HTTPException(503,'Emby 密码结果待确认，Lite 密码尚未更新，请用同一个新密码重试')
