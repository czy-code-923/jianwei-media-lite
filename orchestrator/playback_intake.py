"""One paced lane shared by single episodes and automatic local intake."""
from contextvars import ContextVar
import os
from . import background_budget, db, play_capacity, queue_capacity, resource_budget


active = ContextVar('paced_intake', default='')
# Set only from the worker's locked admission result, never from job JSON.
proxy_episode = ContextVar('proxy_episode', default=None)
proxy_stat = ContextVar('proxy_stat', default=False)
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
        (SELECT count(*) FROM live)=1 AND
            (SELECT count(*) FROM proxy_transfers WHERE expires_at>now())=1 AND
            EXISTS(SELECT 1 FROM proxy_transfers WHERE expires_at>now() AND NOT system_probe) AS single_relay,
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
    if flags['relay'] and not flags['single_relay']:
        return _state('hold', '代理播放尚未确认单路稳定传输，暂停入库')
    if reason := _pressure(queue):
        return _state('hold', reason)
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
        return _state('proxy', '单路代理稳定，优先核实已索引的单集求片和追新，普通任务仅识别和本地整理，探测等空闲', retry)
    return _state('direct', '直连稳定，云端单集优先，其余任务轮流校验、整理和核对映射，编码探测等空闲', retry)


def unavailable(c, drive=None):
    """Account gates are per drive. Local-only work consumes no cloud slots."""
    excluded = []
    drives = c.execute("""SELECT a.id,a.config,a.enabled,a.circuit_until>now() OR a.next_allowed>now()
            AS backoff, (SELECT count(*) FROM account_leases WHERE connector_id=a.id AND
                scope IN ('api','link') AND expires_at>now()) AS requests,
            (SELECT count(*) FROM proxy_transfers WHERE connector_id=a.id AND expires_at>now()) AS transfers,
            (SELECT count(*) FROM playback_starts WHERE connector_id=a.id AND created_at>now()-
                coalesce((a.config->>'play_window_seconds')::int,60)*interval '1 second') AS starts
        FROM connectors a WHERE a.kind='openlist' AND a.enabled AND (%s::uuid IS NULL OR a.id=%s)""",
        (drive,drive)).fetchall()
    if drive and not drives:
        return [str(drive)]
    for row in drives:
        cfg = row['config']
        used = play_capacity.usage(c, row['id'])
        limit = play_capacity.limits(cfg)[1]
        if (not row['enabled'] or cfg.get('deleting') or cfg.get('deleted') or row['backoff'] or
                row['requests'] >= int(cfg.get('concurrency', 1)) or
                used['playing'] >= limit or not play_capacity.background_allowed(cfg, used) or
                row['transfers'] >= int(cfg.get('relay_max_transfers') or limit) or
                row['starts'] >= int(cfg.get('play_max_starts', 30))):
            excluded.append(str(row['id']))
    return excluded


def ready(state):
    return state['mode'] in ('direct', 'proxy') and not state['retry_seconds']


def allowed(c, state, manual_only=False):
    if manual_only or not ready(state) or following(c):
        return False
    # The queue is polled more often than subscriptions and share pages.
    # Leave the next slot free for due work on the foreground timer.
    if state['mode']=='direct' and (c.execute("""SELECT 1 FROM subscriptions
        WHERE archived_at IS NULL AND (lease_until IS NULL OR lease_until<now())
          AND (enabled OR manual_requested) AND next_run<=now()
          AND (manual_requested OR policy->'window'->>'start_local' IS NULL) LIMIT 1""").fetchone()
        or share_step(c,state)):
        return False
    return bool(c.execute("""SELECT 1 FROM settings WHERE key='automation' AND value->>'auto_import'='true'
        AND EXISTS(SELECT 1 FROM settings WHERE key='system' AND value->>'paused'='false')""").fetchone())


# Only explicit single-episode sources can run ahead of automatic backfill.
# A manual retry alone cannot promote an arbitrary job (e.g. a whole season).
EPISODE = """j.identity->>'media_type'='tv' AND j.identity->>'season' ~ '^[1-9][0-9]*$'
    AND j.identity->>'episode' ~ '^[1-9][0-9]*$'
    AND NOT j.identity ?| array['episode_start','episode_end']
    AND j.policy->>'mode'='cloud_direct' AND NOT j.cancel_requested AND j.archived_at IS NULL
    AND NOT j.context ?| array['uploaded','manual_files','duplicate_of','manual_attached']
    AND j.context->>'dispatch_hold' IS DISTINCT FROM 'true'
    AND j.context->>'subscription_scope_excluded' IS DISTINCT FROM 'true'
    AND (j.policy->>'_request_origin'='true' OR j.policy ? '_subscription_id'
      OR j.context ? 'search_result_id' OR EXISTS(
        SELECT 1 FROM requests r WHERE r.job_id=j.id AND r.status IN ('accepted','downloading')))"""


EPISODE_RESOURCE = """r.identity->>'media_type'='tv' AND r.identity->>'source'=j.identity->>'source'
    AND r.identity->>'media_id'=j.identity->>'media_id'
    AND r.identity->>'season'=j.identity->>'season' AND r.identity->>'episode'=j.identity->>'episode'
    AND r.identity->>'library_id' IS NOT DISTINCT FROM j.identity->>'library_id'
    AND r.available AND r.retired_at IS NULL AND r.missing_since IS NULL
    AND (r.expires_at IS NULL OR r.expires_at>now()) AND lower(right(r.path,4))<>'.iso'
    AND NOT r.labels ?| array['disc_image','invalid_media','content_changed','mapping_quarantine']"""


def episode(c, mode, full, *, lock=False):
    """Relay playback admits only an exact, already indexed cloud episode."""
    if mode not in ('direct','proxy'):
        return None
    direct=mode=='direct'
    excluded=unavailable(c)
    return c.execute(f"""SELECT j.id,false AS cancel_requested,w.immediate AS run_now,true AS priority_episode,
            src.id AS indexed_id,coalesce(src.connector_id::text,j.context->'files'->0->>'connector_id') AS drive
        FROM job_workset w JOIN jobs j ON j.id=w.id
        LEFT JOIN LATERAL (
            SELECT r.id,r.connector_id FROM resources r JOIN connectors a ON a.id=r.connector_id
            WHERE NOT %s AND j.state='searching' AND r.asset_key=j.asset_key AND {EPISODE_RESOURCE}
              AND NOT r.identity?'joined_through' AND a.kind='openlist' AND a.enabled
              AND r.connector_id::text<>ALL(%s::text[]) AND r.size>0
            ORDER BY (r.emby_item_id<>'') DESC,r.verified_at DESC NULLS LAST,r.id LIMIT 1
        ) src ON true
        WHERE (w.foreground OR w.id IN (SELECT job_id FROM requests WHERE status IN ('accepted','downloading')))
          AND w.state IN ('searching','verifying','importing') AND w.state=j.state AND w.progress=j.progress
          AND w.next_run<=now() AND (w.lease_until IS NULL OR w.lease_until<now())
          AND NOT w.held AND NOT w.omitted AND w.state<>ALL(%s::text[]) AND {EPISODE}
          AND (NOT %s OR NOT j.context?'artwork_when_idle')
          AND NOT EXISTS(SELECT 1 FROM jobs earlier WHERE earlier.asset_key=j.asset_key
            AND earlier.generation<j.generation AND earlier.cancel_requested
            AND earlier.state NOT IN ('completed','failed','cancelled'))
          AND (%s OR (
            (j.policy->>'_request_origin'='true' OR j.policy ? '_subscription_id' OR EXISTS(
                SELECT 1 FROM requests r WHERE r.job_id=j.id AND r.status IN ('accepted','downloading')))
            AND NOT j.identity ?| array['joined_through','season_start','season_end']
            AND NOT j.context ?| array['proxy_needs_replica_check','dian_feed_id']
            AND j.policy->>'organize_cloud' IS DISTINCT FROM 'true'
            AND (j.state<>'searching' OR (j.policy->>'upgrade' IS DISTINCT FROM 'true'
              AND NOT j.context ?| array['candidate','selected_candidate']))
            AND ((j.progress<95 AND NOT j.context?'mapping_refreshed') OR (NOT j.context?'artwork_when_idle' AND EXISTS(
                SELECT 1 FROM settings WHERE key='automation' AND value->>'media_artwork'='false')))
            AND (NOT j.context?'organized' OR (j.context->'organized'->>0 IS NOT NULL
                AND j.context->'organized'->1 IS NULL))))
          AND (((%s OR src.id IS NOT NULL) AND j.state='searching'
            AND (j.context?'dian_feed_id' OR w.immediate OR j.context->>'execution_confirmed'='true'
              OR NOT j.policy?'_follow_window_until' OR
              ((j.policy->>'_follow_window_until' IS NULL OR
                (j.policy->>'_follow_window_until')::double precision>extract(epoch FROM now()))
                AND EXISTS(SELECT 1 FROM subscriptions s WHERE s.id::text=j.policy->>'_subscription_id'
                  AND s.enabled AND s.archived_at IS NULL)))
            AND NOT EXISTS (SELECT 1 FROM feeds f WHERE f.id::text=j.context->>'dian_feed_id'
                AND f.config->>'deleted' IS DISTINCT FROM 'true' AND
                (f.config->>'intake_scan_complete' IS DISTINCT FROM 'true' OR EXISTS(
                    SELECT 1 FROM feed_entries e WHERE e.feed_id=f.id AND e.state IN ('pending','transferring')))))
          OR (j.state IN ('verifying','importing') AND j.progress<96
            AND j.context->'files'->1 IS NULL AND j.context->'files'->0->>'connector_id' IS NOT NULL
            AND lower(right(j.context->'files'->0->>'path',4))<>'.iso'
            AND ((%s AND (j.progress>=90 OR (j.state='importing' AND j.policy->>'organize_cloud' IS DISTINCT FROM 'true')))
              OR j.context->'files'->0->>'connector_id'<>ALL(%s::text[]))
            AND EXISTS(SELECT 1 FROM resources r WHERE r.id=CASE WHEN j.context->'files'->0->>'id'
                 ~* '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$' THEN (j.context->'files'->0->>'id')::uuid END
              AND r.connector_id::text=j.context->'files'->0->>'connector_id'
              AND {EPISODE_RESOURCE}
              AND (%s OR (NOT r.identity?'joined_through' AND r.size>0 AND EXISTS(
                SELECT 1 FROM connectors a WHERE a.id=r.connector_id AND a.kind='openlist' AND a.enabled)))
              AND (j.state='verifying' OR r.verified_at IS NOT NULL)
              )) )
        ORDER BY w.immediate DESC,w.next_run,w.created_at,w.id LIMIT 1""" +
        (' FOR UPDATE OF j SKIP LOCKED' if lock else ''),
        (direct,excluded,full,direct,direct,direct,direct,excluded,direct)).fetchone()


def share_step(c, status, manual_only=False):
    """One native share page or receive for the exact episode of its live owner."""
    if manual_only or status['mode']!='direct' or not ready(status) or following(c):
        return None
    if not c.execute("SELECT 1 FROM job_workset WHERE state='searching' AND NOT held AND NOT omitted LIMIT 1").fetchone():
        return None
    return c.execute(f"""SELECT f.id AS feed_id,e.id AS entry_id
        FROM job_workset w JOIN jobs j ON w.id=j.id
        JOIN feeds f ON f.id::text=j.context->>'dian_feed_id' AND f.config->>'intake_job_id'=j.id::text
        JOIN connectors a ON a.id::text=f.config->>'target_account' AND a.enabled AND a.kind='openlist'
        LEFT JOIN LATERAL (
            SELECT x.id FROM feed_entries x WHERE x.feed_id=f.id
            AND f.config->>'intake_scan_complete'='true' AND x.state IN ('pending','transferring')
            AND x.next_run<=now() AND (x.lease_until IS NULL OR x.lease_until<now())
            AND (x.manual_run OR ((f.enabled OR f.config->>'automatic_intake'='true')
              AND f.config->>'auto_transfer'='true'))
            AND x.identity->>'episode'=j.identity->>'episode' AND x.identity->>'season'=j.identity->>'season'
            AND x.identity->>'media_type'='tv' AND x.identity->>'source'=j.identity->>'source'
            AND x.identity->>'media_id'=j.identity->>'media_id' AND lower(right(x.title,4))<>'.iso'
            ORDER BY x.next_run,x.id LIMIT 1
        ) e ON true
        WHERE w.state='searching' AND j.state='searching' AND NOT w.held AND NOT w.omitted AND {EPISODE}
          AND (w.lease_until IS NULL OR w.lease_until<now())
          AND f.kind='share' AND f.provider='115' AND f.config->>'share_intake'='true'
          AND f.config->>'deleted' IS DISTINCT FROM 'true' AND f.config->>'intake_scan_failure' IS NULL
          AND f.config->>'collection_only'='true' AND coalesce(f.config->>'source_account','')=''
          AND coalesce(f.config->>'source_path','')='' AND f.config->>'allow_server_copy' IS DISTINCT FROM 'true'
          AND a.id::text<>ALL(%s::text[]) AND (f.lease_until IS NULL OR f.lease_until<now())
          AND f.config->'identity'->>'episode_start'=j.identity->>'episode'
          AND f.config->'identity'->>'episode_end'=j.identity->>'episode'
          AND f.config->'identity'->>'season'=j.identity->>'season'
          AND f.config->'identity'->>'media_type'='tv'
          AND f.config->'identity'->>'source'=j.identity->>'source'
          AND f.config->'identity'->>'media_id'=j.identity->>'media_id'
          AND (e.id IS NOT NULL OR (f.config->>'intake_scan_complete' IS DISTINCT FROM 'true'
            AND f.next_run<=now() AND (f.manual_requested OR f.enabled OR f.config->>'automatic_intake'='true')))
        ORDER BY (e.id IS NOT NULL) DESC,w.next_run,w.id LIMIT 1""",(unavailable(c),)).fetchone()


def pick(c, status, manual_only, stage_limits=None, *, lock=False, foreground_only=False):
    from .queue_service import stage_admission
    # Cancel requests do not need the playback budget.
    cancel=candidate(c,'',[],lock=lock)
    if cancel or manual_only or not ready(status) or following(c):
        return cancel,False
    full=stage_admission(c,stage_limits)[0]
    first=episode(c,status['mode'],full,lock=lock)
    if first or foreground_only or not allowed(c,status):
        return first,False
    return candidate(c,status['mode'],full,lock=lock),True


def following(c):
    # A due browser job that cannot run until playback ends must not lock
    # out a safe file step. Always yield to a real foreground lease.
    return c.execute("""SELECT EXISTS(SELECT 1 FROM subscriptions WHERE lease_until>now())
        OR EXISTS(SELECT 1 FROM job_workset WHERE foreground AND lease_until>now())
        OR EXISTS(SELECT 1 FROM feeds WHERE lease_until>now()) AS active""").fetchone()['active']


STEPS = ('verify', 'organize', 'map', 'artwork', 'recognize')


def turn(c):
    row=c.execute("SELECT value FROM settings WHERE key='intake_paced_turn'").fetchone()
    return int(row['value']) % len(STEPS) if row else 0


def reserve(c, state):
    # Advance the stage cursor together with the durable work lease.
    c.execute("""INSERT INTO operation_leases(key,owner,expires_at)
        VALUES(%s,'intake',now()+%s*interval '1 second')
        ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at,owner=excluded.owner""",
        (PACE_KEY, state['interval_seconds']))
    c.execute("""INSERT INTO settings(key,value) VALUES('intake_paced_turn',to_jsonb(%s::int))
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""", ((turn(c)+1)%len(STEPS),))


def batch(c, *, lock=False):
    return c.execute("""SELECT b.* FROM resource_automation b
        WHERE b.state IN ('queued','running') AND b.next_run<=now() AND b.options->>'automatic'='true'
          AND (b.lease_until IS NULL OR b.lease_until<now()) AND NOT b.options?'rescrape_mapped'
          AND NOT EXISTS(SELECT 1 FROM resources r WHERE r.id=(b.ids->>b.cursor)::uuid AND
            (lower(right(r.path,4))='.iso' OR r.labels?'disc_image'))
        ORDER BY b.created_at LIMIT 1""" + (' FOR UPDATE OF b SKIP LOCKED' if lock else '')).fetchone()


def candidate(c, mode, full, *, lock=False):
    # Restrict the actual jobs row as well as the small workset. Do not let
    # a background search, transfer, cloud move, disc, pack or probe slip in.
    if mode not in ('direct','proxy'):
        return c.execute("""SELECT j.id,true AS cancel_requested,false AS run_now
            FROM job_workset w JOIN jobs j USING(id)
            WHERE w.cancel_requested AND j.cancel_requested AND j.archived_at IS NULL
            AND w.next_run<=now() AND (j.lease_until IS NULL OR j.lease_until<now())
            AND NOT EXISTS(SELECT 1 FROM jobs earlier WHERE earlier.asset_key=j.asset_key
              AND earlier.generation<j.generation AND earlier.cancel_requested
              AND earlier.state NOT IN ('completed','failed','cancelled'))
            ORDER BY w.next_run,w.created_at LIMIT 1""" +
            (' FOR UPDATE OF j SKIP LOCKED' if lock else '')).fetchone()
    direct=mode=='direct'
    excluded=unavailable(c) if direct else []
    preferred=STEPS[turn(c)]
    # Sort the narrow workset first. Only de-TOAST a job and acquire its
    # row lock when the ordered cursor actually reaches that candidate.
    return c.execute("""SELECT pick.* FROM (
        SELECT w.id,w.state,w.progress FROM job_workset w
        WHERE w.next_run<=now() AND (w.lease_until IS NULL OR w.lease_until<now())
          AND (w.cancel_requested OR (w.automatic AND NOT w.held AND NOT w.omitted AND NOT w.manual
            AND NOT w.foreground AND NOT w.immediate AND w.state=ANY(%s::text[])
            AND (w.progress<90 OR (%s AND w.progress IN (90,95) AND w.state='importing'))
            AND w.state<>ALL(%s::text[])))
        ORDER BY w.cancel_requested DESC,
            ((CASE WHEN w.state='verifying' THEN 'verify' WHEN w.progress=90 THEN 'map'
                WHEN w.progress=95 THEN 'artwork' ELSE 'organize' END)=%s) DESC,
            w.next_run,w.created_at LIMIT ALL
        ) w CROSS JOIN LATERAL (
          SELECT j.id,j.cancel_requested,false AS run_now FROM jobs j WHERE j.id=w.id
          AND j.next_run<=now() AND (j.lease_until IS NULL OR j.lease_until<now()) AND j.archived_at IS NULL
          AND (j.cancel_requested OR (j.state=w.state AND j.progress=w.progress
            AND j.context->>'automatic_origin'='true'
            AND NOT j.context ?| array['candidate','uploaded','dian_feed_id']
            AND (%s OR NOT j.context?'proxy_needs_replica_check')
            AND (j.state<>'verifying' OR j.context->'files'->0->>'connector_id'<>ALL(%s::text[]))
            AND ((j.progress<90 AND NOT j.context ?| array['mapping_refreshed','organized'])
              OR (j.state='importing' AND j.context->'organized'->>0 IS NOT NULL
                AND j.context->'organized'->1 IS NULL AND NOT j.context?'notify_when_idle'
                AND ((j.progress=90 AND j.context->>'paths_notified'='true')
                 OR (j.progress=95 AND j.context->>'mapping_refreshed'='true'
                    AND NOT j.context?'artwork_synced'))))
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
          LIMIT 1""" + (' FOR UPDATE OF j SKIP LOCKED' if lock else '') + ') pick LIMIT 1',
        (['verifying','importing'] if direct else ['importing'],direct,full,preferred,direct,excluded)).fetchone()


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
    drive=proxy_episode.get()
    if drive and drive in unavailable(c,drive):
        raise Deferred('播放优先，单集所在网盘暂时没有空闲额度', retry_after=60)
    if row is None:
        return
    if (mode=='proxy' and scope=='api' and row['kind']=='openlist' and
            proxy_stat.get() and drive==str(row['id'])):
        return
    if (scope != 'api' or row['kind'] == 'openlist' and
            (mode != 'direct' or not play_capacity.background_allowed(row['config'], play_capacity.usage(c, row['id']))
             or c.execute("""SELECT count(*)>=coalesce((SELECT (config->>'play_max_starts')::int
                  FROM connectors WHERE id=%s),30) AS capped FROM playback_starts
                  WHERE connector_id=%s AND created_at>now()-%s*interval '1 second'""",
                  (row['id'],row['id'],int(row['config'].get('play_window_seconds',60)))).fetchone()['capped'])):
        raise Deferred('播放优先，网盘校验等待空闲容量', retry_after=60)


def status(c, *, queue=None, cfg=None, paused=None):
    """Use the worker's pressure sample, fresh leases and committed progress."""
    from . import automation
    if queue is None:
        sample=c.execute("""SELECT value, coalesce((value->>'at')::bigint,0)<extract(epoch FROM now())-30 AS stale
            FROM settings WHERE key='queue_activity'""").fetchone()
        queue={'stale':not sample or sample['stale'], 'activity':sample['value'] if sample else {}}
    live=decision(c,queue=queue)
    if queue['stale']:
        live=_state('stale','工作进程心跳过期，调度状态待更新')
    else:
        if paused is None:
            settings={r['key']:r['value'] for r in c.execute(
                "SELECT key,value FROM settings WHERE key IN ('system','automation')").fetchall()}
            paused=settings.get('system',{}).get('paused',False)
            cfg=automation.DEFAULTS|settings.get('automation',{})
        # The caller holds a connection. Reading the system setting through
        # db.system() here could exhaust the pool on concurrent page loads.
        hour=None
        if cfg.get('window_enabled'):
            from datetime import datetime
            from zoneinfo import ZoneInfo
            tz=c.execute("SELECT value->>'timezone' AS tz FROM settings WHERE key='system'").fetchone()
            hour=datetime.now(ZoneInfo((tz or {}).get('tz') or 'Asia/Shanghai')).hour
        if paused or not cfg.get('auto_import',False):
            live=_state('paused','自动入库已暂停' if paused else '自动入库未开启')
        elif cfg.get('window_enabled') and not automation.in_window(cfg,hour=hour):
            live=_state('paused','当前不在自动入库时段')
        elif live['mode']!='idle' and following(c):
            live=_state('hold','正在优先处理追新或前台任务')
    recent=c.execute("""SELECT count(*) AS steps_10m, max(created_at) AS last_step_at,
        count(DISTINCT entity) FILTER (WHERE category='task' AND details->>'state'='importing'
            AND details->>'progress'='95') AS mapping_checks_10m,
        count(DISTINCT entity) FILTER (WHERE category='task' AND details->>'state'='completed'
            AND details->>'progress'='100') AS completed_10m
        FROM audit WHERE created_at>=now()-interval '10 minutes' AND category IN ('task','paced_recognition')
          AND details->>'paced_intake' IN ('direct','proxy')""").fetchone()
    return live | recent | {'stale':queue['stale']}
