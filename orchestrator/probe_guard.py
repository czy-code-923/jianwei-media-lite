"""Only explicit, bounded import probes may follow a private STRM source."""
import uuid
from contextvars import ContextVar
from contextlib import contextmanager
from fastapi import HTTPException
from . import db
from .adapters import Deferred

active=ContextVar('controlled_probe_resolution',default=False)
job_id=ContextVar('probe_job_id',default=None)
_target=ContextVar('probe_target',default=None)
PROBE_KEYS=('probe:global','probe:global:2','probe:global:3')


@contextmanager
def target(resource):
    token=_target.set(resource)
    try:yield
    finally:_target.reset(token)

@contextmanager
def resolving(resource):
    require_permission(resource)
    token=active.set(True)
    try:yield
    finally:active.reset(token)

@contextmanager
def permission(item_id):
    from . import background_budget,queue_capacity
    key='probe:'+str(item_id)
    if key in PROBE_KEYS:raise Deferred('探测条目无效',retry_after=60)
    owner=(f'job:{job_id.get()}:' if job_id.get() else '')+str(uuid.uuid4())
    resource=_target.get()
    with db.tx() as c:
        # Only the admission transaction is serialized. Lowering a limit
        # counts every live slot, including those above the new ceiling.
        c.execute('SELECT pg_advisory_xact_lock(67922241)')
        used={r['key'] for r in c.execute('SELECT key FROM operation_leases WHERE key=ANY(%s) AND expires_at>now()',(list(PROBE_KEYS),))}
        cfg=c.execute("SELECT value FROM settings WHERE key='automation'").fetchone()
        cfg=cfg['value'] if cfg else {}
        limit=1
        if cfg.get('codec_concurrency',1)>1:
            limit=queue_capacity.decision(cfg,conn=c)['stage_limits']['codec_concurrency']
        if len(used)>=limit:raise Deferred('已有后台媒体探测在执行或可用额度不足，稍后重试',retry_after=10)
        slot=next(k for k in PROBE_KEYS if k not in used)
        for name in (slot,key):
            row=c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,%s,now()+interval '3 minutes')
                ON CONFLICT(key) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at
                WHERE operation_leases.expires_at<now() RETURNING owner""",(name,owner)).fetchone()
            if not row:raise Deferred('同一媒体正在探测，稍后重试',retry_after=30)
        if resource and resource.get('connector_id'):
            if str(resource['emby_item_id'])!=str(item_id):raise Deferred('探测版本已变化，稍后核对',retry_after=30)
            if background_budget.playback_active(c):raise Deferred('播放优先，稍后继续编码核验',retry_after=30)
            try:_reserve(c,key,resource['connector_id'])
            except HTTPException as error:raise Deferred(error.detail,retry_after=15) from None
    try:yield
    finally:
        with db.tx() as c:
            if c.execute('DELETE FROM operation_leases WHERE key=%s AND owner=%s RETURNING key',(key,owner)).fetchone():
                c.execute('DELETE FROM account_leases WHERE scope=%s',(key,))
            c.execute('DELETE FROM operation_leases WHERE key=%s AND owner=%s',(slot,owner))

def require_permission(resource):
    scope='probe:'+resource['emby_item_id'];cid=resource['connector_id']
    with db.tx() as c:
        if scope in PROBE_KEYS or not c.execute('SELECT 1 FROM operation_leases WHERE key=%s AND expires_at>now() FOR SHARE',(scope,)).fetchone():raise HTTPException(429,'自动回源探测已阻止，请通过媒体管家执行受控资料探测',headers={'Retry-After':'30'})
        _reserve(c,scope,cid)


def _reserve(c,scope,cid):
    row=c.execute('SELECT config,enabled FROM connectors WHERE id=%s FOR UPDATE',(cid,)).fetchone()
    if not row or not row['enabled']:raise HTTPException(503,'探测账号不可用')
    if c.execute('SELECT 1 FROM playback_demands WHERE connector_id=%s AND expires_at>now()',(cid,)).fetchone():raise HTTPException(429,'前台请求优先，资料探测稍后重试',headers={'Retry-After':'10'})
    if c.execute('SELECT 1 FROM account_leases WHERE connector_id=%s AND scope=%s AND expires_at>now()',(cid,scope)).fetchone():return
    if c.execute("SELECT 1 FROM operation_leases WHERE key=%s AND expires_at>now()",('codec-backoff:'+str(cid),)).fetchone():
        raise HTTPException(429,'本盘编码取流暂缓，播放通道保留',headers={'Retry-After':'15'})
    from . import play_capacity
    cfg=row['config'];used=play_capacity.usage(c,cid)
    if used['probes']>=play_capacity.probe_limit(cfg) or not play_capacity.background_allowed(cfg,used):raise HTTPException(429,'资料探测已达账号或共享后台预算，自动等待空闲槽位；播放优先',headers={'Retry-After':'10'})
    c.execute("INSERT INTO account_leases(id,connector_id,scope,expires_at) VALUES(%s,%s,%s,now()+interval '3 minutes')",(uuid.uuid4(),cid,scope))
