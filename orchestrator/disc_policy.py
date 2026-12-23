"""Operator-selected handling of original disc images within indexed cloud mounts."""
import json
import uuid
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel
from psycopg.types.json import Jsonb

from . import db
from .security import seal


class Settings(BaseModel):
    mode: Literal['process', 'keep', 'delete'] = 'process'
    confirm: bool = False


def mode():
    return db.setting('disc_policy', {}).get('mode', 'process')


def holds(resource):
    return bool(resource.get('connector_id') and resource['path'].lower().endswith('.iso') and mode()!='process')


def status():
    with db.tx() as conn:
        count = conn.execute("""SELECT count(*) AS total,coalesce(sum(size),0)::bigint AS bytes,
            count(*) FILTER(WHERE emby_item_id<>'') AS mapped FROM resources
            WHERE retired_at IS NULL AND connector_id IS NOT NULL AND lower(path) LIKE '%.iso'""").fetchone()
        queue = conn.execute("""SELECT state,count(*) AS total FROM resource_deletions
            WHERE origin='iso' GROUP BY state""").fetchall()
    return {'mode':mode(), 'indexed':count, 'queue':{row['state']:row['total'] for row in queue}}


def save(body):
    if body.mode == 'delete' and not body.confirm:
        raise HTTPException(400, '请确认自动删除目前和以后扫描到的网盘 ISO 文件')
    with db.tx() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(67922182)')
        conn.execute("""INSERT INTO settings(key,value) VALUES('disc_policy',%s)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""",(Jsonb({'mode':body.mode}),))
        if body.mode == 'process':
            conn.execute("""UPDATE resources SET labels=labels-'automation_snapshot'-'automation_retry_at'
                WHERE labels?'disc_image' AND retired_at IS NULL AND emby_item_id=''""")
        db.audit('config','已更新网盘 ISO 处理方式',details={'mode':body.mode},conn=conn)
    return status()


def install(app, admin):
    @app.get('/api/resources/iso-policy', dependencies=[Depends(admin)])
    def get_policy():
        return status()

    @app.put('/api/resources/iso-policy', dependencies=[Depends(admin)])
    def put_policy(body:Settings):
        return save(body)


def one():
    from .background_budget import busy, playback_active

    if mode() != 'delete' or busy(memory_floor_mib=48, reclaim_clean_cache=True):
        return False
    with db.tx() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(67922182)')
        saved=conn.execute("SELECT value FROM settings WHERE key='disc_policy'").fetchone()
        if not saved or saved['value']['mode'] != 'delete' or playback_active(conn):
            return False
        queued=conn.execute("SELECT count(*) AS total FROM resource_deletions WHERE origin='iso' AND state='pending'").fetchone()
        if queued['total']>=4:
            return False
        row=conn.execute("""SELECT r.* FROM resources r JOIN connectors a ON a.id=r.connector_id
            WHERE r.retired_at IS NULL AND lower(r.path) LIKE '%.iso' AND r.size>0
            AND (r.provider_hash<>'' OR r.provider_file_id<>'') AND a.enabled AND a.kind='openlist'
            AND a.config->>'read_only' IS DISTINCT FROM 'true' AND coalesce(a.config->>'driver','') NOT ILIKE '%%share%%'
            AND NOT (r.labels?'relocation') AND r.labels->>'content_changed' IS DISTINCT FROM 'true'
            AND (a.circuit_until IS NULL OR a.circuit_until<now())
            AND NOT EXISTS(SELECT 1 FROM resource_deletions d WHERE d.resource_id=r.id AND d.state IN ('pending','failed'))
            AND NOT EXISTS(SELECT 1 FROM replica_tasks t WHERE t.source_id=r.id AND t.state NOT IN ('completed','failed','expired'))
            AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.state NOT IN ('completed','cancelled','failed','blocked')
                AND j.context->'files' @> jsonb_build_array(jsonb_build_object('id',r.id::text)))
            ORDER BY r.size,r.id FOR UPDATE OF r SKIP LOCKED LIMIT 1""").fetchone()
        if not row:
            return False
        plan={'resources':[json.loads(json.dumps(row,default=str))]}
        conn.execute("""INSERT INTO resource_deletions(id,resource_id,secret,origin,emby_item_id,emby_source_id)
            VALUES(%s,%s,%s,'iso',%s,%s)""",(uuid.uuid4(),row['id'],seal(plan),row['emby_item_id'],row['emby_source_id']))
        db.audit('resource_delete','网盘 ISO 已按管理员设置排队，等待文件身份与路径核对',row['id'],conn=conn)
    return True
