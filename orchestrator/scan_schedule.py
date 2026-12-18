"""Persistent per-account page budgets; no force-refresh and no catch-up bursts."""
import time,uuid
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from . import db,automation
from .security import account_path,GuardError

page_active=ContextVar('bounded_directory_page',default=False)


def page_wait(config):return min(15,max(4,int(config.get('interval_seconds',5))+1))


@contextmanager
def page_turn(account):
    # One page per existing account budget, not a second API concurrency slot.
    # Give that admitted page a short fair turn amongst bulk/manual tasks;
    # actual playback and native pressure-copy requests still take precedence.
    lease=uuid.uuid4();token=page_active.set(True)
    try:
        with db.tx() as c:c.execute("INSERT INTO account_leases(id,connector_id,scope,expires_at) VALUES(%s,%s,'scan-priority',now()+%s*interval '1 second')",(lease,account['id'],max(8,page_wait(account['config'])+2)))
        yield
    finally:
        page_active.reset(token)
        with db.tx() as c:c.execute('DELETE FROM account_leases WHERE id=%s',(lease,))

class Limits(BaseModel):
    enabled:bool=True
    spacing_seconds:int|None=Field(default=None,ge=15,le=3600)
    pages_per_hour:int|None=Field(default=None,ge=1,le=120)
    revisit_hours:int|None=Field(default=None,ge=1,le=168)


class Scan(BaseModel):
    account_id:uuid.UUID|None=None
    path:str=Field(default='',max_length=2048)


def limits(row,cfg):
    saved=row['config'].get('index_limits') or {}
    seconds=max(cfg['scan_spacing_seconds'],int(row['config'].get('interval_seconds',5)),saved.get('spacing_seconds') or 0)
    return {'enabled':saved.get('enabled',True),'spacing_seconds':seconds,
            'pages_per_hour':min(cfg['scan_pages_per_hour'],saved.get('pages_per_hour') or 120),
            'revisit_seconds':max(cfg['scan_seconds'],(saved.get('revisit_hours') or 0)*3600)}


def accounts():
    rows=db.connectors('openlist');drivers={r['config'].get('driver') for r in rows}
    helpers={'UCTV':'UC','QuarkTV':'Quark'}
    return [r for r in rows if not r['config'].get('playback_helper_for') and helpers.get(r['config'].get('driver'),'') not in drivers]

def opening(moment,cfg,zone):
    local=datetime.fromtimestamp(moment,zone)
    if automation.in_window(cfg,local.hour):return moment
    start=cfg['scan_window_start']
    start_today=local.replace(hour=start,minute=0,second=0,microsecond=0)
    return (start_today if start_today>local else start_today+timedelta(days=1)).timestamp()


def estimate(account,cfg,gate,cursor,now,paused,zone):
    rule=limits(account,cfg)
    turns=recent(gate,now)
    if not cfg['scan_enabled'] or not rule['enabled']:return None,'disabled'
    if cursor.get('running'):return None,'running'
    def stamp(value):return value.timestamp() if value else 0
    budget=max(now,gate.get('next',0),turns[-1]+rule['spacing_seconds'] if turns else 0,
               turns[-rule['pages_per_hour']]+3600 if len(turns)>=rule['pages_per_hour'] else 0,
               stamp(account.get('circuit_until')),stamp(account.get('next_allowed')))
    manual=max(budget,stamp(cursor.get('manual_at'))) if cursor.get('manual_at') else None
    if manual and manual>=stamp(cursor.get('manual_until')):manual=None
    if paused:return (int(manual*1000),'scheduled') if manual else (None,'paused')
    # Unseen accounts receive a root cursor on the next eligible worker pass.
    due=opening(max(budget,stamp(cursor.get('next_at'))),cfg,zone)
    if manual is not None:due=min(manual,due)
    return int(due*1000),'scheduled'


def queue_directory(conn,account,path,manual_until=None,*,allow_new=True):
    if allow_new and conn.execute("""INSERT INTO index_cursors(connector_id,path,manual_until)
        VALUES(%s,%s,%s) ON CONFLICT DO NOTHING""",(account,path,manual_until)).rowcount:
        return 1
    if manual_until is not None:
        conn.execute("""UPDATE index_cursors SET manual_until=greatest(manual_until,%s),
            next_run=CASE WHEN failures=0 AND last_error='' AND page=1
                AND (manual_until IS NULL OR manual_until<now()) AND (lease_until IS NULL OR lease_until<now())
                THEN least(next_run,now()) ELSE next_run END
            WHERE connector_id=%s AND path=%s AND %s>now()""",(manual_until,account,path,manual_until))
    return 0


def install(app,admin):
    @app.get('/api/resources/scan-settings',dependencies=[Depends(admin)])
    def view():
        from .background_budget import playback_active
        cfg=automation.settings();gates=db.setting('scan_account_budget',{});now=time.time()
        system=db.system();zone=ZoneInfo(system['timezone']);rows=accounts();items=[]
        with db.tx() as c:
            outcomes=c.execute("""SELECT connector_id,min(greatest(next_run,lease_until)) AS next_at,
              bool_or(lease_until>now()) AS running,
              min(greatest(next_run,lease_until)) FILTER (WHERE manual_until>greatest(now(),next_run,lease_until)) AS manual_at,
              max(manual_until) FILTER (WHERE manual_until>greatest(now(),next_run,lease_until)) AS manual_until
              FROM index_cursors WHERE connector_id=ANY(%s::uuid[]) AND path NOT LIKE '%%/见微副本/%%' AND path NOT LIKE '%%/见微副本'
              GROUP BY connector_id""",([row['id'] for row in rows],)).fetchall()
        cursors={row['connector_id']:row for row in outcomes}
        for row in rows:
            gate=gates.get(str(row['id']),{})
            next_at,state=estimate(row,cfg,gate,cursors.get(row['id'],{}),now,system['paused'],zone)
            items.append({'id':row['id'],'name':row['name'],'root':row['config'].get('root','/'),'limits':row['config'].get('index_limits',{}),
                          'effective':limits(row,cfg),'used':len(recent(gate,now)),'next_at':next_at,'state':state})
        return {'enabled':cfg['scan_enabled'],'paused':system['paused'],'playback_active':playback_active(),'now':int(now*1000),'timezone':zone.key,'items':items}

    @app.put('/api/resources/scan-settings/{cid}',dependencies=[Depends(admin)])
    def save(cid:uuid.UUID,body:Limits):
        if not any(row['id']==cid for row in accounts()):raise HTTPException(404,'网盘主连接不存在或已停用')
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922156)')
            c.execute("UPDATE connectors SET config=config||%s WHERE id=%s AND enabled",(Jsonb({'index_limits':body.model_dump()}),cid))
            db.audit('scan_settings','已调整网盘目录限流；保留当前退避和小时额度',cid,conn=c)
        return {'ok':True}

    @app.post('/api/resources/scan',dependencies=[Depends(admin)])
    def request_scan(body:Scan|None=None):
        body=body or Scan();cfg=automation.settings()
        if not cfg['scan_enabled']:raise HTTPException(409,'目录扫描总开关已关闭，请先在自动化中开启')
        rows=[r for r in accounts() if limits(r,cfg)['enabled'] and (body.account_id is None or body.account_id==r['id'])]
        if not rows:raise HTTPException(409,'请选择允许目录扫描的网盘')
        if body.path and not body.account_id:raise HTTPException(400,'指定目录前请先选择网盘')
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922156)')
            deadline=c.execute("SELECT now()+interval '2 hours' AS deadline").fetchone()['deadline']
            for row in rows:
                root=row['config'].get('root','/')
                try:path=account_path(body.path,root) if body.path else root
                except GuardError as error:raise HTTPException(400,str(error)) from None
                if '/见微副本/' in path or path.endswith('/见微副本'):raise HTTPException(400,'副本保留目录不参与扫描')
                queue_directory(c,row['id'],path,deadline)
            db.audit('scan_requested','已预约所选网盘目录的限速扫描',details={'accounts':len(rows)},conn=c)
        return {'ok':True,'message':'已预约所选目录。扫描继续遵守网盘间隔、滑动小时额度和失败退避。'}


def recent(gate,now):
    if 'turns' in gate:return [int(stamp) for stamp in gate['turns'] if 0<=now-int(stamp)<3600]
    # Keep the remaining quota of an upgrade that landed mid-window.
    old=int(gate.get('window',0));count=max(0,min(120,int(gate.get('pages',0))))
    return [old]*count if 0<=now-old<3600 else []


def claim(manual_only=False):
    from .background_budget import busy,playback_active
    if busy():return None
    cfg=automation.settings()
    if not cfg['scan_enabled']:return None
    manual_only=manual_only or not automation.in_window(cfg)
    rows=accounts()
    if not rows:return None
    now=int(time.time())
    with db.tx() as c:
        if playback_active(c):return None
        c.execute('SELECT pg_advisory_xact_lock(67922156)')
        gates=c.execute("SELECT value FROM settings WHERE key='scan_account_budget'").fetchone()
        active_keys={str(r['id']) for r in rows}
        gates={k:v for k,v in gates['value'].items() if k in active_keys} if gates else {}
        for account in sorted(rows,key=lambda row:gates.get(str(row['id']),{}).get('next',0)):
            key=str(account['id']);gate=gates.get(key,{});rule=limits(account,cfg);turns=recent(gate,now)
            if not rule['enabled'] or gate.get('next',0)>now or turns and turns[-1]+rule['spacing_seconds']>now or len(turns)>=rule['pages_per_hour']:continue
            if account.get('circuit_until') and account['circuit_until'].timestamp()>time.time():continue
            if not manual_only:c.execute('INSERT INTO index_cursors(connector_id,path) VALUES(%s,%s) ON CONFLICT DO NOTHING',(account['id'],account['config'].get('root','/')))
            cursor=c.execute("""SELECT * FROM index_cursors WHERE connector_id=%s AND next_run<=now()
                AND (lease_until IS NULL OR lease_until<now()) AND (NOT %s OR manual_until>now())
                AND path NOT LIKE '%%/见微副本/%%' AND path NOT LIKE '%%/见微副本'
                ORDER BY (manual_until>now()) DESC NULLS LAST,(page>1) DESC,next_run,path LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (account['id'],manual_only)).fetchone()
            if not cursor:continue
            # Admission failures do not discover a page. Avoid spending the
            # entire hourly scan budget on requests known to be blocked before
            # I/O. The account_slot lock still rechecks races before sending.
            blocked=c.execute("""SELECT
              EXISTS(SELECT 1 FROM account_waiters WHERE connector_id=%s AND expires_at>now()) OR
              EXISTS(SELECT 1 FROM playback_demands WHERE connector_id=%s AND expires_at>now()) OR
              EXISTS(SELECT 1 FROM account_leases WHERE connector_id=%s AND expires_at>now() AND scope IN ('link','mirror-priority')) AS blocked""",(account['id'],)*3).fetchone()['blocked']
            if blocked:continue
            gates[key]={'turns':[*turns,now],'next':now+rule['spacing_seconds']}
            c.execute("INSERT INTO settings(key,value) VALUES('scan_account_budget',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(Jsonb(gates),))
            # Crash recovery retries after this lease; account budgets survive restarts.
            c.execute("UPDATE index_cursors SET lease_until=now()+interval '5 minutes' WHERE connector_id=%s AND path=%s",(cursor['connector_id'],cursor['path']))
            return account,cursor
    return None
