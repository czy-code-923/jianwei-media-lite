"""Shared latency samples from bounded, authenticated connection checks."""
import time

from psycopg.types.json import Jsonb

from . import db
from .adapters import Deferred, adapter
from .security import redacted_error


KINDS=('emby','qbittorrent','tmdb','tvdb','openlist')
INTERVAL=120


def status():
    with db.tx() as c:
        rows=c.execute("""SELECT id,name,kind,last_test,health->'ok' AS ok,health->'probe_ms' AS latency_ms
            FROM connectors WHERE enabled AND kind=ANY(%s) AND config->>'deleting' IS DISTINCT FROM 'true'
            AND config->>'playback_helper_for' IS NULL ORDER BY array_position(%s,kind),name,id""",(list(KINDS),list(KINDS))).fetchall()
    return {'items':rows,'now':int(time.time()),'stale_seconds':max(300,30*len(rows))}


def measure(row,make_adapter=adapter):
    started=time.monotonic()
    try:
        if row['kind'] in KINDS:
            from .play_deadline import budget
            with budget(6):result=make_adapter(row).test()
        else:result=make_adapter(row).test()
    except Deferred:
        raise
    except Exception as error:
        result={'ok':False,'message':redacted_error(error)}
    result['probe_ms']=round((time.monotonic()-started)*1000)
    result['probe_retry_at']=0
    with db.tx() as c:
        c.execute('UPDATE connectors SET last_test=now(),health=health||%s WHERE id=%s AND enabled=%s AND config=%s AND secret=%s',
            (Jsonb(result),row['id'],row['enabled'],Jsonb(row['config']),row['secret']))
    return result


def one():
    from .background_budget import busy
    if busy():return
    with db.tx() as c:
        row=c.execute("""SELECT * FROM connectors WHERE enabled AND kind=ANY(%s)
            AND config->>'deleting' IS DISTINCT FROM 'true' AND config->>'playback_helper_for' IS NULL
            AND (last_test IS NULL OR last_test<now()-%s*interval '1 second' OR NOT health ? 'probe_ms')
            AND coalesce((health->>'probe_retry_at')::bigint,0)<=extract(epoch FROM now())
            AND next_allowed<=now() AND (circuit_until IS NULL OR circuit_until<now())
            AND NOT EXISTS (SELECT 1 FROM playback_leases p WHERE p.connector_id=connectors.id AND p.expires_at>now())
            ORDER BY last_test NULLS FIRST,id LIMIT 1""",(list(KINDS),INTERVAL)).fetchone()
    if row:
        try:measure(row)
        except Deferred as error:
            retry=int(time.time())+max(20,min(300,error.retry_after))
            with db.tx() as c:
                c.execute('UPDATE connectors SET health=health||%s WHERE id=%s',(Jsonb({'probe_retry_at':retry}),row['id']))
