"""Persistent per-account page budgets and bounded directory rechecks."""
import math,time,uuid
from pathlib import PurePosixPath
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field,AfterValidator
from typing import Annotated
from psycopg.types.json import Jsonb
from . import db,automation,config
from .security import account_path,GuardError

page_active=ContextVar('bounded_directory_page',default=False)


def validate_directory_limit(value):
    if type(value) is not int or value!=0 and not config.INDEX_DIRECTORY_MIN<=value<=config.INDEX_DIRECTORY_MAX:
        raise ValueError('目录上限可设为 0（不限）或 100–100000')
    return value


DirectoryLimit=Annotated[int,Field(strict=True),AfterValidator(validate_directory_limit)]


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
    page_size:int|None=Field(default=None,ge=automation.SCAN_PAGE_MIN,le=automation.SCAN_PAGE_MAX)
    directory_limit:DirectoryLimit|None=None
    revisit_hours:int|None=Field(default=None,ge=1,le=168)
    media_revisit_minutes:int|None=Field(default=None,ge=30,le=1440)


class Scan(BaseModel):
    account_id:uuid.UUID|None=None
    path:str=Field(default='',max_length=2048)


def limits(row,cfg,system=None):
    saved=row['config'].get('index_limits') or {}
    seconds=max(cfg['scan_spacing_seconds'],int(row['config'].get('interval_seconds',5)),saved.get('spacing_seconds') or 0)
    revisit=max(cfg['scan_seconds'],(saved.get('revisit_hours') or 0)*3600)
    directory_limit=saved.get('directory_limit')
    if directory_limit is None:
        directory_limit=(db.system() if system is None else system)['index_max_dirs']
    return {'enabled':saved.get('enabled',True),'spacing_seconds':seconds,
            'pages_per_hour':min(cfg['scan_pages_per_hour'],saved.get('pages_per_hour') or 120),
            'page_size':saved.get('page_size') or cfg.get('scan_page_size',automation.SCAN_PAGE_DEFAULT),
            'directory_limit':directory_limit,
            'revisit_seconds':revisit,'media_revisit_seconds':max(seconds,min(revisit,(saved.get('media_revisit_minutes') or 60)*60))}


def page_size(cursor, rule):
    # The provider uses page-number offsets. A new size applies only when a
    # directory starts again, including when resuming an older 100-item cursor.
    if cursor['page']>1:
        return (cursor.get('scan_state') or {}).get('page_size',automation.SCAN_PAGE_DEFAULT)
    return rule['page_size']


def media_roots(account):
    root=account['config'].get('root','/').rstrip('/')+'/'
    saved=db.setting('cloud_folders:'+str(account['id']),{})
    paused=set(db.setting('paused_library_ids',[]))
    paths=[path for lid,path in saved.items() if lid not in paused]
    paths.extend(rule['path'] for rule in db.setting('library_folder_routes',[])
                 if rule['account_id']==str(account['id']) and rule.get('enabled',True) and rule['library_id'] not in paused)
    return sorted({path for path in paths if isinstance(path,str) and path.startswith(root) and path!=root and not is_replica(path)})


def discovery_paths(root,roots):
    """Check anchors regularly even when a large old directory backlog is due."""
    root=PurePosixPath(root)
    anchors={root}
    for path in map(PurePosixPath,roots):
        anchors.update(parent for parent in (path,*path.parents) if parent.is_relative_to(root))
    return sorted(str(path) for path in anchors)


def reopened(old,new):
    return bool(old and (not new or new>old))


def wake_directory_capacity(conn,account=None):
    conn.execute("""UPDATE index_cursors SET next_run=least(next_run,now()) WHERE capacity_blocked
        AND page=1 AND failures=0 AND last_error='' AND coalesce(lease_until,'-infinity')<=now()
        AND (connector_id=%s OR (%s::uuid IS NULL AND EXISTS(SELECT 1 FROM connectors WHERE id=connector_id
            AND config->'index_limits'->>'directory_limit' IS NULL)))""",(account,account))


def save_system(conn,changes):
    if 'index_max_dirs' in changes:
        conn.execute('SELECT pg_advisory_xact_lock(67922156)')
        saved=conn.execute("SELECT value FROM settings WHERE key='system'").fetchone()
        old=(saved['value'] if saved else {}).get('index_max_dirs',config.INDEX_DIRECTORY_DEFAULT)
        if reopened(old,changes['index_max_dirs']):wake_directory_capacity(conn)
    db.update_settings_object('system',changes,conn=conn)


def queue_children(conn,account,entries,limit,manual_until):
    if not entries:return 0
    current={row['path'] for row in conn.execute('SELECT path FROM index_cursors WHERE connector_id=%s AND path=ANY(%s)',
                                               (account,list(entries))).fetchall()}
    available=len(entries)
    if limit and len(current)<len(entries):
        # Serialize capacity checks only for competing writes to this drive.
        conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,67922156))',(str(account),))
        current={row['path'] for row in conn.execute('SELECT path FROM index_cursors WHERE connector_id=%s AND path=ANY(%s)',
                                                   (account,list(entries))).fetchall()}
        count=conn.execute('SELECT count(*) AS n FROM index_cursors WHERE connector_id=%s',(account,)).fetchone()['n']
        available=max(0,limit-count)
    skipped=0
    for path,modified in entries.items():
        existing=path in current
        if not existing and not available:
            skipped+=1
            continue
        inserted=queue_directory(conn,account,path,manual_until,allow_new=not existing,modified=modified)
        available-=inserted
    return skipped


def is_replica(path):
    return '见微副本' in path.split('/')


MEDIA_DUE="""CASE WHEN page=1 AND failures=0 AND last_error='' AND last_success IS NOT NULL
    AND EXISTS(SELECT 1 FROM unnest(%s::text[]) prefix(folder) WHERE path=folder OR starts_with(path,folder||'/'))
    THEN least(next_run,last_success+%s*interval '1 second') ELSE next_run END"""


def modified_at(value):
    if not isinstance(value,str) or len(value)>64:return None
    try:stamp=datetime.fromisoformat(value)
    except ValueError:return None
    if stamp.tzinfo is None or stamp.year<1970:return None
    return stamp.astimezone(timezone.utc)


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


def queue_directory(conn,account,path,manual_until=None,*,allow_new=True,modified=None):
    if allow_new and conn.execute("""INSERT INTO index_cursors(connector_id,path,manual_until,provider_modified)
        VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING""",(account,path,manual_until,modified)).rowcount:
        return 1
    if manual_until is not None:
        conn.execute("""UPDATE index_cursors SET manual_until=greatest(manual_until,%s),
            next_run=CASE WHEN failures=0 AND last_error='' AND page=1
                AND (manual_until IS NULL OR manual_until<now()) AND (lease_until IS NULL OR lease_until<now())
                THEN least(next_run,now()) ELSE next_run END
            WHERE connector_id=%s AND path=%s AND %s>now()""",(manual_until,account,path,manual_until))
    if modified is not None:
        conn.execute("""UPDATE index_cursors SET provider_modified=%s,
            next_run=CASE WHEN provider_modified IS NOT NULL AND provider_modified<%s
                AND last_success<%s AND failures=0 AND last_error='' AND page=1 AND (lease_until IS NULL OR lease_until<now())
                THEN least(next_run,now()) ELSE next_run END
            WHERE connector_id=%s AND path=%s AND (provider_modified IS NULL OR provider_modified<%s)""",
            (modified,modified,modified,account,path,modified))
    return 0


def install(app,admin):
    @app.get('/api/resources/scan-settings',dependencies=[Depends(admin)])
    def view():
        from .background_budget import busy,playback_active
        cfg=automation.settings();gates=db.setting('scan_account_budget',{});now=time.time()
        system=db.system();zone=ZoneInfo(system['timezone']);rows=accounts();items=[]
        for row in rows:
            gate=gates.get(str(row['id']),{})
            rule=limits(row,cfg,system);roots=media_roots(row)
            with db.tx() as c:
                cursor=c.execute(f"""WITH folders AS MATERIALIZED (
                    SELECT path,page,last_error,lease_until,manual_until,capacity_blocked,greatest({MEDIA_DUE},lease_until) AS due
                    FROM index_cursors WHERE connector_id=%s AND NOT ('见微副本'=ANY(string_to_array(path,'/')))
                ), newest AS (
                    SELECT path,last_success,scan_state->'last_page' AS last_page FROM index_cursors WHERE connector_id=%s
                      AND last_success IS NOT NULL AND NOT ('见微副本'=ANY(string_to_array(path,'/')))
                    ORDER BY last_success DESC LIMIT 1
                ), summary AS (SELECT min(due) AS next_at,bool_or(lease_until>now()) AS running,
                    min(due) FILTER (WHERE manual_until>greatest(now(),due)) AS manual_at,
                    max(manual_until) FILTER (WHERE manual_until>greatest(now(),due)) AS manual_until,
                    count(*) AS directories,count(*) FILTER (WHERE due<=now()) AS due_count,
                    count(*) FILTER (WHERE capacity_blocked) AS capacity_blocked,
                    count(*) FILTER (WHERE last_error<>'') AS errors FROM folders)
                SELECT summary.*,newest.path AS last_path,newest.last_success AS last_scan,newest.last_page,
                    (SELECT path FROM folders ORDER BY CASE WHEN due<=now() AND manual_until>now() THEN 0
                        WHEN due<=now() AND page>1 THEN 1 ELSE 2 END,due,path LIMIT 1) AS next_path,
                    (SELECT path FROM folders WHERE manual_until>greatest(now(),due) ORDER BY due,path LIMIT 1) AS manual_path,
                    (SELECT path FROM folders WHERE lease_until>now() ORDER BY lease_until LIMIT 1) AS running_path
                FROM summary LEFT JOIN newest ON true""",(roots,rule['media_revisit_seconds'],row['id'],row['id'])).fetchone()
            next_at,state=estimate(row,cfg,gate,cursor,now,system['paused'],zone)
            items.append({'id':row['id'],'name':row['name'],'root':row['config'].get('root','/'),'limits':row['config'].get('index_limits',{}),
                          'effective':rule,'used':len(recent(gate,now)),'next_at':next_at,'state':state,'media_roots':roots,
                          'next_path':cursor['running_path'] or (cursor['manual_path'] if system['paused'] else cursor['next_path']) or row['config'].get('root','/'),
                          **{key:cursor[key] for key in ('last_scan','last_path','last_page','directories','due_count','errors','capacity_blocked')}})
        return {'enabled':cfg['scan_enabled'],'paused':system['paused'],'playback_active':playback_active(),
                'host_busy':busy(memory_floor_mib=48,reclaim_clean_cache=True),'auto_import':cfg['auto_import'],'now':int(now*1000),'timezone':zone.key,'items':items}

    @app.put('/api/resources/scan-settings/{cid}',dependencies=[Depends(admin)])
    def save(cid:uuid.UUID,body:Limits):
        if not any(row['id']==cid for row in accounts()):raise HTTPException(404,'网盘主连接不存在或已停用')
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922156)')
            row=c.execute('SELECT config FROM connectors WHERE id=%s AND enabled FOR UPDATE',(cid,)).fetchone()
            if not row:raise HTTPException(404,'网盘主连接不存在或已停用')
            default=db.system()['index_max_dirs'];old=(row['config'].get('index_limits') or {}).get('directory_limit')
            if reopened(default if old is None else old,default if body.directory_limit is None else body.directory_limit):
                wake_directory_capacity(c,cid)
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
                if is_replica(path):raise HTTPException(400,'副本保留目录不参与扫描')
                c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,67922156))',(str(row['id']),))
                queue_directory(c,row['id'],path,deadline)
                if body.path:
                    c.execute("""UPDATE index_cursors SET refresh_requested_at=now()
                        WHERE connector_id=%s AND path=%s AND (refresh_requested_at IS NULL OR refresh_requested_at<now()-interval '60 seconds')""",
                        (row['id'],path))
            db.audit('scan_requested','已预约所选网盘目录的限速扫描',details={'accounts':len(rows)},conn=c)
        return {'ok':True,'message':'已预约所选目录。指定目录会限速刷新首个列表，子目录继续按原有额度增量扫描。'}


def recent(gate,now):
    # An admitted page can be reserved up to one short API interval ahead.
    if 'turns' in gate:return [int(stamp) for stamp in gate['turns'] if -15<=now-int(stamp)<3600]
    # Keep the remaining quota of an upgrade that landed mid-window.
    old=int(gate.get('window',0));count=max(0,min(120,int(gate.get('pages',0))))
    return [old]*count if 0<=now-old<3600 else []


def ready_cursor(conn,account,roots,revisit,manual_only,prefer_discovery):
    active="""connector_id=%s AND coalesce(lease_until,'-infinity')<=now()
              AND NOT ('见微副本'=ANY(string_to_array(path,'/')))"""
    select=f'SELECT * FROM index_cursors WHERE {active}'
    lock='LIMIT 1 FOR UPDATE SKIP LOCKED'
    cid=account['id']
    media_args=(roots,revisit)
    cursor=conn.execute(f"""{select} AND manual_until>now() AND ({MEDIA_DUE})<=now()
        ORDER BY (page>1) DESC,({MEDIA_DUE}),path {lock}""",(cid,*media_args,*media_args)).fetchone()
    if cursor or manual_only:return cursor,False
    cursor=conn.execute(f'{select} AND page>1 AND next_run<=now() ORDER BY next_run,path {lock}',(cid,)).fetchone()
    if cursor:return cursor,False
    if prefer_discovery:
        cursor=conn.execute(f"""{select} AND refresh_requested_at IS NOT NULL AND page=1 AND next_run<=now()
            ORDER BY refresh_requested_at,path {lock}""",(cid,)).fetchone()
        if cursor:return cursor,True
    if prefer_discovery:
        anchors=discovery_paths(account['config'].get('root','/'),roots)
        cursor=conn.execute(f"""{select} AND path=ANY(%s) AND ({MEDIA_DUE})<=now()
          ORDER BY last_success NULLS FIRST,next_run,path {lock}""",(cid,anchors,*media_args)).fetchone()
        if not cursor:
            cursor=conn.execute(f"""{select} AND capacity_blocked AND next_run<=now()
                ORDER BY next_run,path {lock}""",(cid,)).fetchone()
        if not cursor:
            cursor=conn.execute(f"""{select} AND last_success IS NULL AND failures=0 AND last_error='' AND page=1
                AND next_run<=now() ORDER BY next_run DESC,path {lock}""",(cid,)).fetchone()
        if cursor:return cursor,True
    # Each arm uses a matching time index and yields one row. This avoids sorting
    # every overdue directory on each page while preserving the shorter media revisit.
    cursor=conn.execute(f"""WITH normal AS (
            SELECT path,next_run AS due FROM index_cursors WHERE {active} AND next_run<=now()
            ORDER BY next_run,path LIMIT 1
        ), media AS (
            SELECT path,last_success+%s*interval '1 second' AS due FROM index_cursors WHERE {active}
              AND page=1 AND failures=0 AND last_error='' AND last_success<=now()-%s*interval '1 second'
              AND EXISTS(SELECT 1 FROM unnest(%s::text[]) prefix(folder) WHERE path=folder OR starts_with(path,folder||'/'))
            ORDER BY last_success,path LIMIT 1
        ), picked AS (SELECT path FROM (SELECT * FROM normal UNION ALL SELECT * FROM media) candidates
            ORDER BY due,path LIMIT 1)
        {select} AND path=(SELECT path FROM picked) {lock}""",(cid,revisit,cid,revisit,roots,cid)).fetchone()
    return cursor,False


def claim(manual_only=False):
    from .background_budget import busy,playback_active
    if busy(memory_floor_mib=48,reclaim_clean_cache=True):return None
    cfg=automation.settings()
    if not cfg['scan_enabled']:return None
    manual_only=manual_only or not automation.in_window(cfg)
    system=db.system()
    rows=accounts()
    if not rows:return None
    roots={row['id']:media_roots(row) for row in rows}
    now=int(time.time())
    with db.tx() as c:
        if playback_active(c):return None
        from .task_priority import follow_active
        manual_only=manual_only or follow_active(c)
        c.execute('SELECT pg_advisory_xact_lock(67922156)')
        gates=c.execute("SELECT value FROM settings WHERE key='scan_account_budget'").fetchone()
        active_keys={str(r['id']) for r in rows}
        gates={k:v for k,v in gates['value'].items() if k in active_keys} if gates else {}
        for account in sorted(rows,key=lambda row:gates.get(str(row['id']),{}).get('next',0)):
            key=str(account['id']);gate=gates.get(key,{});rule=limits(account,cfg,system);turns=recent(gate,now)
            if not rule['enabled'] or gate.get('next',0)>now or turns and turns[-1]+rule['spacing_seconds']>now or len(turns)>=rule['pages_per_hour']:continue
            if account.get('circuit_until') and account['circuit_until'].timestamp()>time.time():continue
            # Busy verification queues can consume every slot before the scan
            # tick. Reserve one due page during normal pacing, never a cooldown.
            # account_slot still locks and rechecks playback, spacing and leases.
            turn=now
            if account.get('next_allowed'):
                earliest=account['next_allowed'].timestamp()
                horizon=min(int(account['config'].get('interval_seconds',5)),page_wait(account['config'])-.25)
                if earliest>time.time()+horizon:continue
                turn=max(now,math.ceil(earliest))
            if not manual_only:c.execute('INSERT INTO index_cursors(connector_id,path) VALUES(%s,%s) ON CONFLICT DO NOTHING',(account['id'],account['config'].get('root','/')))
            streak=min(2,int(gate.get('discovery_streak',0)))
            cursor,favored=ready_cursor(c,account,roots[account['id']],rule['media_revisit_seconds'],manual_only,streak<2)
            if not cursor and not manual_only and streak>=2:
                cursor,favored=ready_cursor(c,account,roots[account['id']],rule['media_revisit_seconds'],False,True)
            if not cursor:continue
            # Admission failures do not discover a page. Avoid spending the
            # entire hourly scan budget on requests known to be blocked before
            # I/O. The account_slot lock still rechecks races before sending.
            blocked=c.execute("""SELECT
              EXISTS(SELECT 1 FROM account_waiters WHERE connector_id=%s AND expires_at>now()) OR
              EXISTS(SELECT 1 FROM playback_demands WHERE connector_id=%s AND expires_at>now()) OR
              EXISTS(SELECT 1 FROM account_leases WHERE connector_id=%s AND expires_at>now() AND scope IN ('link','mirror-priority')) AS blocked""",(account['id'],)*3).fetchone()['blocked']
            if blocked:continue
            gates[key]={'turns':[*turns,turn],'next':turn+rule['spacing_seconds'],'discovery_streak':streak+1 if favored else 0}
            c.execute("INSERT INTO settings(key,value) VALUES('scan_account_budget',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(Jsonb(gates),))
            # Crash recovery retries after this lease; account budgets survive restarts.
            c.execute("UPDATE index_cursors SET lease_until=now()+interval '5 minutes' WHERE connector_id=%s AND path=%s",(cursor['connector_id'],cursor['path']))
            return account,cursor
    return None
