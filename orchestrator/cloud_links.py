"""115 stable-ID resolution without walking an uncached OpenList directory.

The provider response is still bound to the account, file ID, name and size;
anonymous Range verification is mandatory before any URL reaches a player.
"""
import json,os,posixpath,re,time
from contextlib import nullcontext
import httpx
from cryptography.fernet import InvalidToken
from psycopg.types.json import Jsonb
from . import config, db
from .adapters import UpstreamError,CloudObjectMissing,DirectFileDenied,account_slot,anonymous_media_link
from .security import digest,seal,unseal

PROOF_HOURS=6
REFRESH_AHEAD_SECONDS=45*60
PENDING='native_playback_pending'
REFRESH_DUE='native_playback_hint_refresh'


def cache_key(resource,account):
    signature=[str(account['id']),resource['path'],resource['size'],resource['provider_hash'],str(resource.get('provider_file_id',''))]
    return 'native-file:'+digest(json.dumps(signature)),signature


def signing_timeout(bounded):
    # The optional native signer shares the startup budget with the exact
    # byte check. HTTPX timeouts are per phase, not a total elapsed timeout.
    return httpx.Timeout(connect=min(1.5,bounded.connect),read=min(2.4,bounded.read),
                         write=min(1,bounded.write),pool=min(.4,bounded.pool))


def download(account,file_id,pickcode,name,size,ua,priority=False, *, relay=False,tunnel=None):
    from p115cipher import rsa_encrypt,rsa_decrypt
    from .feeds import Share115
    from .network_pool import provider_client
    from .security import endpoint
    from .play_deadline import record,timeout
    from .mirror_runtime import urgent
    if not str(file_id).isdigit() or not re.fullmatch(r'[a-zA-Z0-9]{10,30}',str(pickcode)):
        raise UpstreamError('115文件编号或取源凭证无效',permanent=True)
    key=os.urandom(16);payload=rsa_encrypt(json.dumps({'pickcode':pickcode}).encode(),key).decode()
    endpoint('https://proapi.115.com/app/chrome/downurl')
    started=time.monotonic()
    with account_slot(account,'link' if priority else 'api'),(nullcontext(tunnel) if tunnel is not None else provider_client()) as client:
        record('115-wait',started)
        bounded=timeout()
        if bounded is not None and priority and tunnel is None:
            bounded=signing_timeout(bounded)
        kwargs={'timeout':bounded} if bounded is not None else {'timeout':httpx.Timeout(6,connect=3,write=6,pool=2)} if urgent.get() else {}
        started=time.monotonic()
        try:
            r=client.post('https://proapi.115.com/app/chrome/downurl',params={'t':int(time.time())},data={'data':payload},headers={'Cookie':Share115(account).cookie,'User-Agent':ua},**kwargs)
        finally:record('115-sign',started)
        if r.status_code!=200:raise UpstreamError('115稳定编号取源暂未完成',r.status_code,120)
        if len(r.content)>131072:raise UpstreamError('115取源响应超过安全预算',permanent=True)
        try:
            data=r.json()
            if data.get('state') is not True:
                code=int(data.get('errno') or 0)
                if code==990001:
                    from .adapters import CloudAuthorizationExpired
                    raise CloudAuthorizationExpired()
                if code in (20018,31001):raise CloudObjectMissing()
                raise UpstreamError('115未确认此文件的下载权限',code,120)
            values=json.loads(rsa_decrypt(data['data'].encode(),key))
        except (ValueError,TypeError,KeyError):raise UpstreamError('115取源响应未通过校验') from None
    value=values.get(str(file_id)) if isinstance(values,dict) else None
    if not isinstance(value,dict) or value.get('file_name')!=name or int(value.get('file_size',-1))!=size:
        raise UpstreamError('115取源身份与原资源不一致，未下发直链',permanent=True)
    url=value.get('url')
    if not isinstance(url,dict) or not url.get('url'):raise DirectFileDenied()
    if relay:
        # The relay validates the real requested Range before emitting headers.
        # This signed upstream URL never travels to the player.
        from urllib.parse import urlsplit
        if urlsplit(url['url']).scheme!='https':raise DirectFileDenied()
        return endpoint(url['url'])
    started=time.monotonic()
    try:link=anonymous_media_link(url['url'],ua,tunnel=tunnel) if tunnel is not None else anonymous_media_link(url['url'],ua)
    finally:record('115-verify',started)
    if link.verified_total_size!=size:raise UpstreamError('115原文件大小校验不符，未下发直链',permanent=True)
    return link


def resolve(resource,account,ua,priority=True):
    from .cloud_mirrors import file_info
    if account['config'].get('driver')!='115 Cloud' or not resource.get('provider_hash'):
        return None
    key,signature=cache_key(resource,account)
    cached=unseal(db.setting(key,''))
    if cached.get('signature')==signature and 0<=time.time()-cached.get('at',0)<120:
        fid,pc=cached['fid'],cached['pc']
    else:
        api,fid,value=file_info(resource,account,details=True,priority=priority)
        pc=value.get('pc') or value.get('pick_code') or value.get('pickcode')
        if not pc:return None
        db.save_setting(key,seal({'signature':signature,'fid':fid,'pc':pc,'at':time.time()}))
    return download(account,fid,pc,posixpath.basename(resource['path']),resource['size'],ua,priority=priority)


def hint_scope(resource,account):
    return digest(json.dumps([str(account['id']),str(resource['id']),resource['path'],resource['size'],
        resource['provider_hash'],resource['mapping_version'],account['config'].get('root'),account.get('secret','')]))


def prepared(resource,account,ua,priority=True, *, relay=False,local_proxy=''):
    if (account['config'].get('driver')!='115 Cloud' or not resource.get('provider_hash')
            or str(resource.get('connector_id',account['id']))!=str(account['id'])):
        return None
    scope=hint_scope(resource,account)
    with db.tx() as c:
        cached=c.execute('SELECT value FROM source_search_cache WHERE key=%s AND expires_at>now()',
            ('native-proof:'+scope,)).fetchone()
    try:hint=unseal(cached['value']) if cached else {}
    except (InvalidToken,ValueError):return None
    # Older encrypted hints are still usable under their original scoped key.
    if (not isinstance(hint,dict) or hint.get('scope',scope)!=scope
            or not hint.get('file') or str(resource.get('provider_file_id') or '')!=hint['file']
            or not hint.get('pickcode')):
        return None
    args=account,hint['file'],hint['pickcode'],posixpath.basename(resource['path']),resource['size'],ua
    if local_proxy and not relay:
        from .local_signing import attempt
        target=attempt(local_proxy,lambda client:download(*args,priority=priority,tunnel=client))
        if target is not None:return target
    return download(*args,priority=priority,relay=relay)


def queue_hint(resource,account, *, invalidate=False):
    changes=Jsonb({PENDING:int(time.time())})
    with db.tx() as c:
        if invalidate:
            c.execute('DELETE FROM source_search_cache WHERE key=%s',('native-proof:'+hint_scope(resource,account),))
        c.execute("""UPDATE resources SET labels=labels||%s
            WHERE id=%s AND mapping_version=%s AND available AND retired_at IS NULL""",
            (changes,resource['id'],resource['mapping_version']))


def prepare_hint(resource,account):
    from .cloud_mirrors import file_info
    _,file_id,value=file_info(resource,account,details=True)
    pickcode=value.get('pc') or value.get('pick_code') or value.get('pickcode')
    with db.tx() as c:
        return save_hint(c,resource,account,file_id,pickcode)


def save_hint(c,resource,account,file_id,pickcode):
    """Store an already verified 115 identity with its exact resource mapping."""
    if (account['config'].get('driver')!='115 Cloud' or not resource.get('provider_hash')
            or not isinstance(file_id,str) or not file_id.isdigit()
            or not isinstance(pickcode,str) or not re.fullmatch(r'[a-zA-Z0-9]{10,30}',pickcode)):
        return False
    due=int(time.time())+PROOF_HOURS*3600-REFRESH_AHEAD_SECONDS
    matched=c.execute("""UPDATE resources SET labels=(labels-%s)||%s
        WHERE id=%s AND mapping_version=%s AND available AND retired_at IS NULL AND path=%s
            AND size=%s AND provider_hash=%s AND provider_file_id=%s AND connector_id=%s
            AND (expires_at IS NULL OR expires_at>now()) RETURNING id""",
        (PENDING,Jsonb({REFRESH_DUE:due}),resource['id'],resource['mapping_version'],resource['path'],
         resource['size'],resource['provider_hash'],file_id,account['id'])).fetchone()
    if not matched:return False
    scope=hint_scope(resource,account)
    hint=seal({'file':file_id,'pickcode':pickcode,'scope':scope})
    c.execute("""INSERT INTO source_search_cache(key,value,expires_at) VALUES(%s,%s,now()+%s*interval '1 hour')
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at""",
        ('native-proof:'+scope,hint,PROOF_HOURS))
    return True


def prepare_one():
    from .background_budget import busy
    if not db.setting('playback_startup',{}).get('warm_links',True) or busy():return
    with db.tx() as c:
        resource=c.execute("""WITH recent AS MATERIALIZED (
                SELECT connector_id,item_id FROM playback_starts
                    WHERE created_at>now()-%(lookback)s*interval '1 day'
                    GROUP BY connector_id,item_id ORDER BY max(created_at) DESC LIMIT 12
            ) SELECT r.*,a.secret,a.config,a.enabled,a.kind FROM resources r
            JOIN connectors a ON a.id=r.connector_id
            WHERE r.available AND r.verified_at IS NOT NULL AND r.retired_at IS NULL
                AND (r.expires_at IS NULL OR r.expires_at>now()) AND r.provider_hash<>''
                AND a.enabled AND a.config->>'driver'='115 Cloud' AND a.config->>'native_id_links'='true'
                AND a.config->>'deleting' IS DISTINCT FROM 'true' AND a.config->>'playback_enabled' IS DISTINCT FROM 'false'
                AND (a.circuit_until IS NULL OR a.circuit_until<now()) AND a.next_allowed<=now()
                AND NOT EXISTS (SELECT 1 FROM playback_leases p WHERE p.connector_id=a.id AND p.expires_at>now())
                AND (CASE WHEN r.labels ? %(pending)s
                    THEN (r.labels->>%(pending)s)::bigint<extract(epoch FROM now()-interval '45 seconds')
                    ELSE coalesce((r.labels->>%(due)s)::bigint,0)<=extract(epoch FROM now())
                        AND (a.id,r.emby_item_id) IN (SELECT connector_id,item_id FROM recent) END)
            ORDER BY (r.labels ? %(pending)s) DESC,coalesce((r.labels->>%(pending)s)::bigint,(r.labels->>%(due)s)::bigint,0)
            LIMIT 1""",{'pending':PENDING,'due':REFRESH_DUE,'lookback':config.PLAYBACK_HINT_LOOKBACK_DAYS}).fetchone()
    if not resource:return
    account={**resource,'id':resource['connector_id']}
    # Existing valid receipts can be scheduled without another provider call.
    # The normal worker interval and account slot still bound real refreshes.
    if PENDING not in resource['labels'] and REFRESH_DUE not in resource['labels']:
        with db.tx() as c:
            proof=c.execute('SELECT expires_at FROM source_search_cache WHERE key=%s AND expires_at>now()',
                            ('native-proof:'+hint_scope(resource,account),)).fetchone()
            if proof and (due:=int(proof['expires_at'].timestamp())-REFRESH_AHEAD_SECONDS)>time.time():
                c.execute("""UPDATE resources SET labels=labels||%s WHERE id=%s AND mapping_version=%s
                    AND NOT (labels ? %s) AND NOT (labels ? %s)""",
                    (Jsonb({REFRESH_DUE:due}),resource['id'],resource['mapping_version'],PENDING,REFRESH_DUE))
                return
    try:
        if prepare_hint(resource,account):return
    except (UpstreamError,httpx.TransportError):
        pass
    # A failed optional lookup can retry later and never changes availability.
    with db.tx() as c:
        original=resource['labels'].get(PENDING)
        due=resource['labels'].get(REFRESH_DUE)
        c.execute("""UPDATE resources SET labels=labels||%s WHERE id=%s AND mapping_version=%s
            AND (labels->>%s) IS NOT DISTINCT FROM %s AND (labels->>%s) IS NOT DISTINCT FROM %s""",
            (Jsonb({PENDING:int(time.time())+1800}),resource['id'],resource['mapping_version'],
             PENDING,str(original) if original is not None else None,REFRESH_DUE,str(due) if due is not None else None))
