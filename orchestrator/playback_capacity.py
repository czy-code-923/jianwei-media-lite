"""Live playback admission counters. No media URLs, device keys or user data."""
from uuid import UUID

from fastapi import Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import db, drive_capabilities, play_capacity, tv_playback


class Limit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    limit: int = Field(ge=1, le=100, strict=True)


# A single statement snapshot keeps the totals and the rows in sync even as
# a player changes routes. Range connections and sessions are separate units.
COUNTERS = """
WITH live AS (
    SELECT connector_id, item_id, state, delivery FROM playback_leases WHERE expires_at > now()
), sessions AS (
    SELECT connector_id, count(*) AS active,
           count(*) FILTER (WHERE state='playing') AS playing,
           count(*) FILTER (WHERE delivery='direct') AS direct,
           count(*) FILTER (WHERE delivery='proxy') AS proxy
      FROM live GROUP BY connector_id
), transfers AS (
    SELECT connector_id, count(*) AS n FROM proxy_transfers
     WHERE expires_at > now() GROUP BY connector_id
), work AS (
    SELECT connector_id, count(*) FILTER (WHERE scope='download') AS downloads,
           count(*) FILTER (WHERE scope LIKE 'probe:%') AS probes
      FROM account_leases WHERE expires_at > now() GROUP BY connector_id
), totals AS (
    SELECT now() AS sampled_at, (SELECT count(DISTINCT item_id) FROM live) AS groups,
           coalesce((SELECT value->>'redirect_only'='true' FROM settings WHERE key='gateway_policy'),false) AS redirect_only,
           (SELECT count(*) FROM emby_active_devices WHERE expires_at > now()) AS active_devices,
           (SELECT coalesce(sum(n),0)::int FROM transfers) AS active_transfers,
           coalesce((SELECT (value->>'max_transfers')::int FROM settings WHERE key='stream_proxy'),1) AS max_transfers
)
SELECT totals.*, c.id, c.name, c.enabled, c.config,
       c.health->>'direct_backoff_until' AS direct_until,
       greatest(0,ceil(extract(epoch FROM c.circuit_until-now())))::int AS backoff_seconds,
       (SELECT count(*) FROM playback_starts
         WHERE connector_id=c.id AND created_at>now()-coalesce((c.config->>'play_window_seconds')::int,60)*interval '1 second') AS starts,
       coalesce(s.active,0) AS active, coalesce(s.playing,0) AS playing,
       coalesce(s.direct,0) AS direct, coalesce(s.proxy,0) AS proxy,
       coalesce(w.downloads,0) AS downloads, coalesce(w.probes,0) AS probes,
       coalesce(t.n,0) AS transfers
  FROM totals
  LEFT JOIN connectors c ON c.kind='openlist' AND c.config->>'deleted' IS DISTINCT FROM 'true'
     AND coalesce(c.config->>'playback_helper_for','')=''
  LEFT JOIN sessions s ON s.connector_id=c.id
  LEFT JOIN transfers t ON t.connector_id=c.id
  LEFT JOIN work w ON w.connector_id=c.id
 ORDER BY c.name,c.id
"""


def snapshot():
    with db.tx() as conn:
        rows = conn.execute(COUNTERS).fetchall()
    info = {k: rows[0][k] for k in ('sampled_at', 'groups', 'active_devices', 'active_transfers', 'max_transfers')}
    accounts = []
    for row in rows:
        if row['id'] is None:
            continue
        cfg = row['config']
        total, limit, _ = play_capacity.limits(cfg)
        mode = drive_capabilities.mode(cfg)
        maximum = int(cfg.get('play_max_starts', 30))
        transfers = int(cfg.get('relay_max_transfers') or limit)
        background = row['downloads'] + row['probes']
        active = row['active']
        enabled = cfg.get('playback_enabled') is not False and not cfg.get('deleting')
        available = min(limit - active, total - active - background, maximum - row['starts'])
        if not row['enabled'] or not enabled or row['backoff_seconds']:
            available = 0
        direct_ok = (mode in ('auto', 'direct') and cfg.get('redirect_compatible')
                     and not tv_playback.only_proxy(cfg)
                     and float(row['direct_until'] or 0) <= row['sampled_at'].timestamp())
        proxy_ok = mode in ('auto', 'proxy') and cfg.get('stream_proxy_enabled') and not row['redirect_only']
        direct_free = max(0, available) if direct_ok else 0
        proxy_free = max(0, min(available, transfers - row['transfers'],
                                info['max_transfers'] - info['active_transfers'])) if proxy_ok else 0
        # Never serialize connector config. It can contain private mount details.
        data = {k: row[k] for k in ('id', 'name', 'enabled', 'backoff_seconds', 'starts', 'active',
                                    'playing', 'direct', 'proxy', 'downloads', 'probes', 'transfers')}
        accounts.append(dict(data, playback_enabled=enabled, delivery_mode=mode, total=total, limit=limit,
                             reserved=active-row['playing'], unknown=active-row['direct']-row['proxy'],
                             background=background, available=max(direct_free, proxy_free), transfer_limit=transfers,
                             direct_available=direct_free, proxy_available=proxy_free,
                             max_starts=maximum, window_seconds=int(cfg.get('play_window_seconds', 60))))
    return dict(info, accounts=accounts)


def install(app, admin):
    app.get('/api/playback/capacity', dependencies=[Depends(admin)])(snapshot)

    @app.put('/api/playback/capacity/{cid}', dependencies=[Depends(admin)])
    def adjust(cid: UUID, body: Limit):
        with db.tx() as conn:
            # Same row lock as the playback allocator. Do not revoke any
            # existing leases or replay a potentially stale full account form.
            row = conn.execute("""SELECT config FROM connectors WHERE id=%s AND kind='openlist'
                                  AND config->>'deleted' IS DISTINCT FROM 'true' FOR UPDATE""", (cid,)).fetchone()
            if not row or row['config'].get('deleting') or row['config'].get('playback_helper_for'):
                raise HTTPException(404, '找不到可设置的网盘主连接')
            total, old, _ = play_capacity.limits(row['config'])
            if body.limit > total:
                raise HTTPException(400, f'扣除预留后共有 {total} 个槽位，请先调整网盘总槽位或预留数')
            if old != body.limit:
                conn.execute('UPDATE connectors SET config=config||%s WHERE id=%s',
                             (Jsonb({'playback_limit': body.limit}), cid))
                db.audit('gateway_config', f'单盘同播上限从 {old} 调整为 {body.limit}，新播放立即生效', cid, conn=conn)
        return {'ok': True, 'limit': body.limit}
