"""Self-service account recovery with reauthentication and single-use rotation."""
import hmac
import re
import secrets
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from . import admin_accounts,db,household_access
from .security import digest,password_hash,password_check,seal,unseal


class Access(BaseModel):
    password: str=Field(min_length=1,max_length=200)
    otp: str=Field(default='',max_length=10)
    custom_code: str=Field(default='',max_length=64)


class PasswordChange(BaseModel):
    password: str=Field(min_length=1,max_length=200)
    new_password: str=Field(min_length=12,max_length=200)
    save_password: bool=False


def code_fingerprint(code):
    token=unseal(db.setting('gateway_secret','')).get('token','')
    if not token:raise HTTPException(503,'恢复服务暂未初始化')
    return hmac.digest(token.encode(),b'account-recovery\0'+code.encode(),'sha256').hex()


def custom_code(value,password):
    if not re.fullmatch(r'[A-Za-z0-9_\-.]{20,64}',value) or sum(bool(re.search(p,value)) for p in (r'[A-Z]',r'[a-z]',r'[0-9]',r'[_\-.]'))<3:
        raise HTTPException(400,'恢复码需为 20–64 位，使用英文字母、数字或 _ - .，且至少包含其中三类（大写、小写、数字、符号）')
    if value.casefold()==password.casefold():raise HTTPException(400,'恢复码须与账号密码不同')
    return value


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
        return connector,user


def rotate(c,kind,key,code=''):
    chosen=bool(code)
    code=code or secrets.token_urlsafe(32)
    fingerprint=code_fingerprint(code) if chosen else digest(code)
    c.execute('''INSERT INTO account_recovery_keys(kind,owner_key,code_hash,encrypted) VALUES(%s,%s,%s,%s)
      ON CONFLICT(kind,owner_key) DO UPDATE SET code_hash=excluded.code_hash,encrypted=excluded.encrypted,updated_at=now()''',
      (kind,key,fingerprint,seal({'code':code})))
    if kind=='legacy':c.execute('UPDATE lite_users SET recovery_hash=%s WHERE username=%s',(fingerprint,key))
    return code


def reset(body):
    """Return None only for an old Lite-only code handled by its legacy route."""
    name=body.username.strip()
    invalid=HTTPException(400,'账号、恢复码或动态验证码不正确')
    signatures=(digest(body.recovery_code),code_fingerprint(body.recovery_code))
    admin=admin_accounts.credential(name)
    with db.tx() as c:
        if admin:
            kind,key='admin','primary' if admin.get('primary') else 'backup:'+name
            if key=='primary':
                from . import admin_password_sync
                if not c.execute('SELECT pg_try_advisory_xact_lock(%s) AS acquired',
                                 (admin_password_sync.LOCK,)).fetchone()['acquired']:
                    raise HTTPException(409,'另一项管理员密码操作正在进行，请稍后再试')
                if admin_password_sync.read(c,'admin_username','admin')!=name:
                    raise invalid
        else:
            legacy=c.execute('SELECT username FROM lite_users WHERE lower(username)=lower(%s) AND enabled',(name,)).fetchone()
            if legacy:kind,key='legacy',legacy['username']
            else:
                found=c.execute("SELECT owner_key FROM account_recovery_keys WHERE kind='emby' AND code_hash=ANY(%s)",(list(signatures),)).fetchone()
                if not found:raise invalid
                kind,key='emby',found['owner_key']
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('recovery-key:'+kind+':'+key,))
        row=c.execute('SELECT * FROM account_recovery_keys WHERE kind=%s AND owner_key=%s FOR UPDATE',(kind,key)).fetchone()
        if not row and kind=='legacy':return None
        if not row or not any(secrets.compare_digest(row['code_hash'],value) for value in signatures):raise invalid
        if kind=='admin':
            from .management import verify_otp
            otp=db.setting('admin_totp' if key=='primary' else 'admin_totp:'+name,'')
            if otp and not verify_otp(unseal(otp)['secret'],body.otp):raise invalid
            hashed=password_hash(body.new_password)
            if key=='primary':
                c.execute("UPDATE settings SET value=%s,updated_at=now() WHERE key='admin_hash'",(Jsonb(hashed),))
                # Recovery authenticates via a recovery code. The old Emby
                # password is not available for a verified self-service change.
                c.execute('DELETE FROM settings WHERE key=%s',(admin_password_sync.SETTING,))
            else:c.execute('UPDATE administrators SET password_hash=%s WHERE username=%s AND enabled',(hashed,name))
            c.execute("DELETE FROM sessions WHERE username=%s OR (%s AND coalesce(username,'')='')",(name,key=='primary'))
        elif kind=='legacy':
            c.execute('UPDATE lite_users SET password_hash=%s WHERE username=%s AND enabled',(password_hash(body.new_password),key))
            c.execute('DELETE FROM lite_sessions WHERE username=%s',(key,))
            c.execute('UPDATE lite_member_saved_passwords SET encrypted=%s WHERE username=%s',(seal({'password':body.new_password}),key))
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
    def member_info(request):
        info=me(request)
        if info['role']!='member':raise HTTPException(403,'管理员请使用管理员账号设置')
        return info,account(info)

    def saved_password(c,kind,key):
        if kind=='legacy':return c.execute('SELECT encrypted FROM lite_member_saved_passwords WHERE username=%s',(key,)).fetchone()
        return c.execute('''SELECT p.encrypted FROM lite_emby_members m JOIN lite_emby_saved_passwords p USING(connector_id,user_id)
            WHERE m.owner_key=%s''',(key,)).fetchone()

    def store_password(c,kind,key,native,value):
        if kind=='legacy':
            if value:c.execute('INSERT INTO lite_member_saved_passwords VALUES(%s,%s) ON CONFLICT(username) DO UPDATE SET encrypted=excluded.encrypted',(key,seal({'password':value})))
            else:c.execute('DELETE FROM lite_member_saved_passwords WHERE username=%s',(key,))
        else:
            connector,user=native
            if value:c.execute('INSERT INTO lite_emby_saved_passwords VALUES(%s,%s,%s) ON CONFLICT(connector_id,user_id) DO UPDATE SET encrypted=excluded.encrypted',(connector['id'],user['Id'],seal({'password':value})))
            else:c.execute('DELETE FROM lite_emby_saved_passwords WHERE connector_id=%s AND user_id=%s',(connector['id'],user['Id']))

    @app.get('/api/lite/member-password')
    def password_status(request:Request):
        _,(kind,key)=member_info(request)
        with db.tx() as c:return {'saved':bool(saved_password(c,kind,key)),'shared':kind=='emby'}

    @app.post('/api/lite/member-password/view')
    def password_view(body:Access,request:Request):
        from .standalone import rate
        info,(kind,key)=member_info(request)
        rate('member-password:'+digest(key),8)
        reauthenticate(request,info,body)
        with db.tx() as c:
            row=saved_password(c,kind,key)
            if not row:raise HTTPException(404,'未开启密码保存，可在修改密码时选择开启')
            saved=unseal(row['encrypted'])['password']
            if not secrets.compare_digest(saved.encode(),body.password.encode()):raise HTTPException(409,'已保存密码与当前密码不一致，可在修改密码时重新保存')
            db.audit('member_password','家庭账号本人查看了已保存的密码',key,conn=c)
        return {'family_password':saved,'verified_current':True}

    @app.post('/api/lite/member-password/storage')
    def password_storage(body:Access,request:Request,save:bool=True):
        from .standalone import rate
        info,(kind,key)=member_info(request)
        rate('member-password:'+digest(key),8)
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('recovery-key:'+kind+':'+key,))
            native=reauthenticate(request,info,body)
            store_password(c,kind,key,native,body.password if save else '')
            db.audit('member_password','家庭账号本人已'+('开启' if save else '关闭')+'密码保存',key,conn=c)
        return {'ok':True,'message':'已加密保存当前密码' if save else '已移除保存的密码'}

    @app.put('/api/lite/member-password')
    def password_change(body:PasswordChange,request:Request):
        from .standalone import rate
        from .lite_emby import HouseholdEmby
        info,(kind,key)=member_info(request)
        rate('member-password:'+digest(key),8)
        if body.password==body.new_password:raise HTTPException(400,'新密码须与当前密码不同')
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('recovery-key:'+kind+':'+key,))
            native=reauthenticate(request,info,body)
            current=c.execute('SELECT encrypted FROM account_recovery_keys WHERE kind=%s AND owner_key=%s',(kind,key)).fetchone()
            if current and unseal(current['encrypted'])['code'].casefold()==body.new_password.casefold():
                raise HTTPException(400,'新密码须与恢复码不同')
            if kind=='legacy':
                c.execute('UPDATE lite_users SET password_hash=%s WHERE username=%s AND enabled',(password_hash(body.new_password),key))
                c.execute('DELETE FROM lite_sessions WHERE username=%s',(key,))
            else:
                connector,user=native
                uid=user['Id'];cid=connector['id']
                HouseholdEmby(connector).api('POST','/Users/'+uid+'/Password',json={'CurrentPw':body.password,'NewPw':body.new_password})
                household_access.revoke(c,cid,uid)
                for table in ('emby_playback_sessions','emby_active_devices'):
                    c.execute('DELETE FROM '+table+' WHERE connector_id=%s AND user_id=%s',(cid,uid))
            store_password(c,kind,key,native,body.new_password if body.save_password else '')
            db.audit('member_password','家庭账号本人已修改密码，旧会话已撤销',key,conn=c)
        return {'ok':True,'sign_in_again':True,'message':'密码已修改，请用新密码登录'}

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
        try:
            with db.tx() as c:
                c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('recovery-key:'+kind+':'+key,))
                reauthenticate(request,info,body)
                if operation=='rotate':
                    chosen=custom_code(body.custom_code,body.password) if body.custom_code else ''
                    code=rotate(c,kind,key,chosen)
                    db.audit('account_recovery','账号本人已更新恢复码',key,conn=c)
                else:
                    row=c.execute('SELECT encrypted FROM account_recovery_keys WHERE kind=%s AND owner_key=%s',(kind,key)).fetchone()
                    if not row:raise HTTPException(404,'请先生成恢复码，旧版一次性显示的恢复码无法再次查看')
                    code=unseal(row['encrypted'])['code']
        except UniqueViolation:raise HTTPException(409,'该恢复码不可用，请使用其他恢复码') from None
        return {'ok':True,'recovery_code':code,'recovery_view':operation=='view'}
