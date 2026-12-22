"""Self-service account recovery with reauthentication and single-use rotation."""
import secrets
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb
from . import admin_accounts,db,household_access
from .security import digest,password_hash,password_check,seal,unseal


class Access(BaseModel):
    password: str=Field(min_length=1,max_length=200)
    otp: str=Field(default='',max_length=10)


def account(info):
    name=info['username']
    if info['role']=='admin':return 'admin','primary' if name==admin_accounts.primary() else 'backup:'+name
    key=info.get('owner_key',name)
    return ('emby',key) if key.startswith('emby:') else ('legacy',key)


def reauthenticate(request,info,body):
    kind,key=account(info)
    if kind=='admin':
        from .recovery import reauth
        reauth(request,body.password,body.otp)
    elif kind=='legacy':
        with db.tx() as c:row=c.execute('SELECT password_hash FROM lite_users WHERE username=%s AND enabled',(key,)).fetchone()
        if not row or not password_check(body.password,row['password_hash']):raise HTTPException(403,'当前密码不正确')
    else:
        connector,user=household_access.authenticate(info['username'],body.password)
        if household_access.owner(connector['id'],user['Id'])!=key:raise HTTPException(403,'账号身份已变化，请重新登录')
    return kind,key


def rotate(c,kind,key):
    code=secrets.token_urlsafe(32)
    c.execute('''INSERT INTO account_recovery_keys(kind,owner_key,code_hash,encrypted) VALUES(%s,%s,%s,%s)
      ON CONFLICT(kind,owner_key) DO UPDATE SET code_hash=excluded.code_hash,encrypted=excluded.encrypted,updated_at=now()''',
      (kind,key,digest(code),seal({'code':code})))
    if kind=='legacy':c.execute('UPDATE lite_users SET recovery_hash=%s WHERE username=%s',(digest(code),key))
    return code


def reset(body):
    """Return None only for an old Lite-only code handled by its legacy route."""
    name=body.username.strip()
    invalid=HTTPException(400,'账号、恢复码或动态验证码不正确')
    admin=admin_accounts.credential(name)
    with db.tx() as c:
        if admin:
            kind,key='admin','primary' if admin.get('primary') else 'backup:'+name
        else:
            legacy=c.execute('SELECT username FROM lite_users WHERE lower(username)=lower(%s) AND enabled',(name,)).fetchone()
            if legacy:kind,key='legacy',legacy['username']
            else:
                found=c.execute("SELECT owner_key FROM account_recovery_keys WHERE kind='emby' AND code_hash=%s",(digest(body.recovery_code),)).fetchone()
                if not found:raise invalid
                kind,key='emby',found['owner_key']
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('recovery-key:'+kind+':'+key,))
        row=c.execute('SELECT * FROM account_recovery_keys WHERE kind=%s AND owner_key=%s FOR UPDATE',(kind,key)).fetchone()
        if not row and kind=='legacy':return None
        if not row or not secrets.compare_digest(row['code_hash'],digest(body.recovery_code)):raise invalid
        if kind=='admin':
            from .management import verify_otp
            otp=db.setting('admin_totp' if key=='primary' else 'admin_totp:'+name,'')
            if otp and not verify_otp(unseal(otp)['secret'],body.otp):raise invalid
            hashed=password_hash(body.new_password)
            if key=='primary':c.execute("UPDATE settings SET value=%s,updated_at=now() WHERE key='admin_hash'",(Jsonb(hashed),))
            else:c.execute('UPDATE administrators SET password_hash=%s WHERE username=%s AND enabled',(hashed,name))
            c.execute("DELETE FROM sessions WHERE username=%s OR (%s AND coalesce(username,'')='')",(name,key=='primary'))
        elif kind=='legacy':
            c.execute('UPDATE lite_users SET password_hash=%s WHERE username=%s AND enabled',(password_hash(body.new_password),key))
            c.execute('DELETE FROM lite_sessions WHERE username=%s',(key,))
        else:
            from .lite_emby import HouseholdEmby,connection
            connector=connection()
            member=c.execute('SELECT user_id FROM lite_emby_members WHERE owner_key=%s AND connector_id=%s',(key,connector['id'])).fetchone()
            if not member:raise invalid
            uid=member['user_id'];emby=HouseholdEmby(connector)
            user=emby.api('GET','/Users/'+uid).json()
            if not household_access.valid_user(user) or user['Id']!=uid or user['Name'].casefold()!=name.casefold():raise invalid
            policy=user['Policy']
            # The native two-step reset must never leave a passwordless enabled account.
            emby.api('POST','/Users/'+uid+'/Policy',json=policy|{'IsDisabled':True})
            emby.api('POST','/Users/'+uid+'/Password',json={'ResetPassword':True})
            emby.api('POST','/Users/'+uid+'/Password',json={'CurrentPw':'','NewPw':body.new_password})
            emby.api('POST','/Users/'+uid+'/Policy',json=policy)
            c.execute('DELETE FROM lite_emby_member_sessions WHERE owner_key=%s',(key,))
            for table in ('emby_playback_sessions','emby_active_devices'):
                c.execute('DELETE FROM '+table+' WHERE connector_id=%s AND user_id=%s',(connector['id'],uid))
            c.execute('UPDATE lite_emby_saved_passwords SET encrypted=%s WHERE connector_id=%s AND user_id=%s',(seal({'password':body.new_password}),connector['id'],uid))
        code=rotate(c,kind,key)
        db.audit('password_recovered','已验证独立恢复码并更新密码，旧会话已撤销',key,conn=c)
    return {'ok':True,'recovery_code':code,'message':'密码已恢复，请保存新的恢复码并重新登录'}


def install(app,me):
    @app.get('/api/lite/account-recovery')
    def status(request:Request):
        info=me(request);kind,key=account(info)
        with db.tx() as c:row=c.execute('SELECT updated_at FROM account_recovery_keys WHERE kind=%s AND owner_key=%s',(kind,key)).fetchone()
        return {'configured':bool(row),'updated_at':row['updated_at'] if row else None,'username':info['username']}

    @app.post('/api/lite/account-recovery/{operation}')
    def access(operation:str,body:Access,request:Request):
        from .standalone import rate
        if operation not in ('view','rotate'):raise HTTPException(404,'未知恢复码操作')
        info=me(request);kind,key=account(info)
        rate('recovery-code:'+digest(kind+':'+key),6)
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('recovery-key:'+kind+':'+key,))
            reauthenticate(request,info,body)
            if operation=='rotate':
                code=rotate(c,kind,key)
                db.audit('account_recovery','账号本人已生成新恢复码',key,conn=c)
            else:
                row=c.execute('SELECT encrypted FROM account_recovery_keys WHERE kind=%s AND owner_key=%s',(kind,key)).fetchone()
                if not row:raise HTTPException(404,'请先生成恢复码，旧版一次性显示的恢复码无法再次查看')
                code=unseal(row['encrypted'])['code']
        return {'ok':True,'recovery_code':code,'recovery_view':operation=='view'}
