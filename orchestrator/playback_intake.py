"""One paced lane for existing, indexed files. Never relax playback_active()."""
from contextvars import ContextVar
import os
from . import background_budget, db, play_capacity, queue_capacity, resource_budget


active = ContextVar('paced_intake', default='')
PACE_KEY = 'intake:playback'
MIB = 1024**2


def _state(mode, reason='', retry=0):
    return dict(mode=mode, reason=reason, retry_seconds=max(0, int(retry)),
                interval_seconds={'direct': 30, 'proxy': 60}.get(mode, 0))


def _pressure(queue):
    # The API lives in another container. Use the worker's latest sample
    # there, but always take a fresh measurement when admitting actual work.
    if queue is not None:
        worker = queue.get('activity', {}).get('playback', {})
        if worker.get('mode') == 'hold':
            return worker['reason']
        return ''
    shared = resource_budget.snapshot()
    if os.getenv('JW_RESOURCE_SHARED') == '1' and not shared.get('shared_ready'):
        return '等待共享资源监测恢复'
    if background_budget.busy() or shared.get('host_cpu_busy') or background_budget.io_pressure():
        return '播放优先，主机负载较高或可用内存不足'
    memory = queue_capacity.worker_memory()
    if (memory.get('stall_avg10', 0) >= 2 or memory.get('limit_bytes') and
            memory['working_set_bytes'] > .85 * memory['limit_bytes']):
        return '播放优先，工作容器内存紧张'
    host = queue_capacity.host()
    if (host.get('memory_total_mib') and host['memory_available_mib'] < 256 or
            any(shared.get(k) is not None and shared[k] < floor * MIB for k, floor in
                [('available_bytes', 96), ('shared_available_bytes', 128), ('emby_available_bytes', 96)])):
        return '播放优先，主机、服务组或 Emby 内存余量不足'
    return ''


def decision(c, *, queue=None, running=False):
    if not background_budget.playback_active(c):
        return _state('idle')
    # Neither device-only sessions nor an unconfirmed redirect prove that
    # the player has buffered its first frames. Ordinary progress is safe.
    flags = c.execute("""WITH live AS (SELECT * FROM playback_leases WHERE expires_at>now())
        SELECT EXISTS(SELECT 1 FROM playback_demands WHERE expires_at>now())
           OR EXISTS(SELECT 1 FROM account_waiters WHERE expires_at>now())
           OR EXISTS(SELECT 1 FROM account_task_waiters WHERE expires_at>now())
           OR EXISTS(SELECT 1 FROM account_leases WHERE scope IN ('link','mirror-priority','scan-priority')
                     AND expires_at>now()) AS waiting,
        NOT EXISTS(SELECT 1 FROM live) OR EXISTS(SELECT 1 FROM live WHERE
           state<>'playing' OR delivery NOT IN ('direct','proxy') OR created_at>now()-interval '45 seconds'
           OR intake_hold_until>now()) OR EXISTS(SELECT 1 FROM emby_active_devices d WHERE d.expires_at>now()
           AND NOT EXISTS(SELECT 1 FROM live p WHERE p.item_id=d.item_id AND
                p.viewer='emby:'||d.user_id||':'||left(d.device_key,24))) AS starting,
        EXISTS(SELECT 1 FROM live WHERE delivery='proxy') AS relay,
        EXISTS(SELECT 1 FROM proxy_transfers t WHERE t.expires_at>now() AND NOT t.system_probe AND
            (t.bytes=0 OR t.expires_at<now()+interval '35 seconds' OR NOT EXISTS(SELECT 1 FROM live p WHERE p.viewer=t.viewer AND
                p.connector_id=t.connector_id AND p.delivery='proxy'))) AS unstable,
        (SELECT count(*) FROM proxy_transfers WHERE expires_at>now())>=
            coalesce((SELECT (value->>'max_transfers')::int FROM settings WHERE key='stream_proxy'),1) AS full,
        (SELECT ceil(extract(epoch FROM expires_at-now())) FROM operation_leases WHERE key=%s) AS remaining""",
        (PACE_KEY,)).fetchone()
    if flags['waiting']:
        return _state('hold', '播放签发、分流或前台请求正在排队')
    if flags['starting'] or flags['unstable']:
        return _state('hold', '起播、拖动或播放尚未稳定，自动入库暂缓')
    if flags['full']:
        return _state('hold', '播放代理已达到并发上限')
    if reason := _pressure(queue):
        return _state('hold', reason)
    drives = c.execute("""SELECT a.id,a.config,a.enabled,a.circuit_until>now() OR a.next_allowed>now()
            AS backoff, (SELECT count(*) FROM account_leases WHERE connector_id=a.id AND
                scope IN ('api','link') AND expires_at>now()) AS requests,
            (SELECT count(*) FROM proxy_transfers WHERE connector_id=a.id AND expires_at>now()) AS transfers,
            (SELECT count(*) FROM playback_starts WHERE connector_id=a.id AND created_at>now()-
                coalesce((a.config->>'play_window_seconds')::int,60)*interval '1 second') AS starts
        FROM connectors a WHERE a.id IN (SELECT connector_id FROM playback_leases WHERE expires_at>now())""").fetchall()
    for row in drives:
        cfg = row['config']
        used = play_capacity.usage(c, row['id'])
        limit = play_capacity.limits(cfg)[1]
        if (not row['enabled'] or cfg.get('deleting') or cfg.get('deleted') or row['backoff'] or
                row['requests'] >= int(cfg.get('concurrency', 1)) or
                used['playing'] >= limit or not play_capacity.background_allowed(cfg, used) or
                row['transfers'] >= int(cfg.get('relay_max_transfers') or limit) or
                row['starts'] >= int(cfg.get('play_max_starts', 30))):
            return _state('hold', '网盘处于退避、限速或已无可用并发，保留播放名额')
    retry = flags['remaining'] or 0
    if not running and retry <= 0:
        # Also covers long steps, stale workers with live leases and work
        # that started at normal concurrency before the viewer arrived.
        if c.execute("""SELECT EXISTS(SELECT 1 FROM job_workset WHERE lease_until>now())
            OR EXISTS(SELECT 1 FROM resource_automation WHERE lease_until>now())
            OR EXISTS(SELECT 1 FROM index_cursors WHERE lease_until>now())
            OR EXISTS(SELECT 1 FROM feed_entries WHERE lease_until>now())
            OR EXISTS(SELECT 1 FROM operation_leases WHERE starts_with(key,'probe:global')
                      AND expires_at>now()) AS occupied""").fetchone()['occupied']:
            retry = 2
    if flags['relay']:
        return _state('proxy', '代理播放稳定，单路低速识别和本地整理，网盘校验和媒体探测等待空闲', retry)
    return _state('direct', '直连播放稳定，单路低速识别、校验和整理单个文件，媒体探测等待空闲', retry)


def ready(state):
    return state['mode'] in ('direct', 'proxy') and not state['retry_seconds']


def allowed(c, state, manual_only=False):
    from .task_priority import follow_active
    if manual_only or not ready(state) or follow_active(c):
        return False
    return bool(c.execute("""SELECT 1 FROM settings WHERE key='automation' AND value->>'auto_import'='true'
        AND EXISTS(SELECT 1 FROM settings WHERE key='system' AND value->>'paused'='false')""").fetchone())


def reserve(c, state):
    # Both claimants hold the same short admission lock as the probe lane.
    # Save the interval in the same transaction as the durable work lease.
    c.execute("""INSERT INTO operation_leases(key,owner,expires_at)
        VALUES(%s,'intake',now()+%s*interval '1 second')
        ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at""", (PACE_KEY, state['interval_seconds']))


def batch(c, *, lock=False):
    return c.execute("""SELECT b.* FROM resource_automation b
        WHERE b.state IN ('queued','running') AND b.next_run<=now() AND b.options->>'automatic'='true'
          AND (b.lease_until IS NULL OR b.lease_until<now()) AND NOT b.options?'rescrape_mapped'
          AND NOT EXISTS(SELECT 1 FROM resources r WHERE r.id=(b.ids->>b.cursor)::uuid AND
            (lower(right(r.path,4))='.iso' OR r.labels?'disc_image'))
        ORDER BY b.created_at LIMIT 1""" + (' FOR UPDATE OF b SKIP LOCKED' if lock else '')).fetchone()


def candidate(c, mode, full, *, lock=False):
    # Restrict the actual jobs row as well as the small workset. Do not let
    # a queued search, transfer, cloud move, disc, pack or probe slip in.
    return c.execute("""SELECT j.id,j.cancel_requested,false AS run_now FROM job_workset w JOIN jobs j ON j.id=w.id
        WHERE w.next_run<=now() AND (w.lease_until IS NULL OR w.lease_until<now())
          AND j.next_run<=now() AND (j.lease_until IS NULL OR j.lease_until<now()) AND j.archived_at IS NULL
          AND (w.cancel_requested OR (%s AND w.automatic AND NOT w.held AND NOT w.omitted AND NOT w.manual
            AND NOT w.foreground AND NOT w.immediate AND w.progress<90 AND w.state=ANY(%s::text[])
            AND w.state<>ALL(%s::text[])))
          AND (j.cancel_requested OR (j.state=w.state AND j.progress=w.progress
            AND j.context->>'automatic_origin'='true'
            AND NOT j.context ?| array['candidate','mapping_refreshed','organized','uploaded','dian_feed_id']
            AND j.policy->>'mode'='cloud_direct' AND j.policy->>'organize_cloud'='false'
            AND (j.identity->>'media_type' IN ('movie','music') OR (j.identity->>'media_type'='tv'
                AND j.identity->>'episode' IS NOT NULL AND NOT j.identity ?| array['episode_start','episode_end']))
            AND j.context->'files'->1 IS NULL AND lower(right(j.context->'files'->0->>'path',4))<>'.iso'
            AND EXISTS(SELECT 1 FROM resources r WHERE r.id=CASE WHEN j.context->'files'->0->>'id'
                 ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' THEN (j.context->'files'->0->>'id')::uuid END
              AND r.connector_id::text=j.context->'files'->0->>'connector_id'
              AND (j.state='verifying' OR r.verified_at IS NOT NULL)
              AND r.available AND r.retired_at IS NULL AND r.missing_since IS NULL
              AND (r.expires_at IS NULL OR r.expires_at>now()) AND lower(right(r.path,4))<>'.iso'
              AND NOT r.labels ?| array['disc_image','invalid_media','content_changed','mapping_quarantine'])))
          AND NOT EXISTS(SELECT 1 FROM jobs earlier WHERE earlier.asset_key=j.asset_key
            AND earlier.generation<j.generation AND earlier.cancel_requested
            AND earlier.state NOT IN ('completed','failed','cancelled'))
        ORDER BY w.cancel_requested DESC,w.next_run,w.created_at LIMIT 1""" +
        (' FOR UPDATE OF j SKIP LOCKED' if lock else ''),
        (mode in ('direct','proxy'), ['verifying','importing'] if mode=='direct' else ['importing'],full)).fetchone()


def checkpoint(c=None, row=None, scope='api'):
    """Yield at request boundaries, even if a new player arrived mid-step."""
    from .adapters import Deferred
    mode = active.get()
    if not mode:
        return
    if c is None:
        with db.tx() as conn:
            return checkpoint(conn, row, scope)
    if mode=='idle':
        if background_budget.playback_active(c):
            raise Deferred('前台正在起播，保留本项稍后继续',retry_after=45)
        return
    state = decision(c, running=True)
    if state['mode'] not in (mode, 'idle'):
        raise Deferred('播放优先，保留本项稍后继续', retry_after=45)
    if row is None:
        return
    if (scope != 'api' or row['kind'] == 'openlist' and
            (mode != 'direct' or not play_capacity.background_allowed(row['config'], play_capacity.usage(c, row['id'])))):
        raise Deferred('播放优先，网盘校验等待空闲容量', retry_after=60)
