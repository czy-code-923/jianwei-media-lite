"""Reconcile vanished subtrees using the existing paced indexer, never a cloud delete."""
import hashlib
import posixpath
from psycopg.types.json import Jsonb
from . import db, background_budget, task_priority

# A 404 by itself is insufficient. Require a complete, freshly requested parent
# listing too. If either path reappears, discard the evidence immediately.
BATCH = 20
FRESH = '2 hours'


def request(c, cid, path):
    # Do not use manual_until: it would propagate to every sibling on this drive.
    c.execute("""UPDATE index_cursors SET refresh_requested_at=now(),
        next_run=CASE WHEN failures=0 AND last_error='' THEN least(next_run,now()) ELSE next_run END
        WHERE connector_id=%s AND path=%s AND page=1 AND coalesce(lease_until,'-infinity')<=now()
        AND refresh_requested_at IS NULL""", (cid, path))


def needed(c, cid, path):
    prefix = path.rstrip('/')+'/'
    return c.execute("""SELECT 1 FROM resources r WHERE connector_id=%s
        AND path COLLATE "C">=%s AND path COLLATE "C"<%s AND retired_at IS NULL
        AND (available OR (missing_since IS NOT NULL AND NOT labels?'directory_missing'))
        AND NOT labels?'owned_replica' AND NOT labels?'relocation'
        AND NOT ('见微副本'=ANY(string_to_array(path,'/'))) LIMIT 1""",
        (cid, prefix, prefix[:-1]+'0')).fetchone()


def not_found(c, cid, path, root):
    from .scan_schedule import is_replica
    if (is_replica(path) or not path.startswith(root.rstrip('/')+'/') or
            path.rstrip('/')==root.rstrip('/') or not needed(c,cid,path)):
        return
    parent = posixpath.dirname(path)
    row = c.execute("""INSERT INTO directory_checks(connector_id,path,not_found_at)
        VALUES(%s,%s,now()) ON CONFLICT(connector_id,path) DO UPDATE SET
        not_found_at=CASE WHEN directory_checks.not_found_at>now()-%s::interval
            THEN directory_checks.not_found_at ELSE now() END,next_run=now()
        RETURNING parent_at IS NULL OR parent_at<now()-%s::interval AS refresh""",
        (cid,path,FRESH,FRESH)).fetchone()
    if row['refresh']:
        request(c,cid,parent)


def present(c, cid, path):
    c.execute('DELETE FROM directory_checks WHERE connector_id=%s AND path=%s',(cid,path))


def snapshot(c,cid,path,seen,started,*,fresh):
    """Use all page hashes, not just the last page. Never infer loss from an empty mount."""
    from .scan_schedule import is_replica
    prefix=path.rstrip('/')+'/'
    rows=c.execute("""SELECT i.path, d.not_found_at, d.parent_at FROM index_cursors i
        LEFT JOIN directory_checks d ON i.connector_id=d.connector_id AND i.path=d.path
        WHERE i.connector_id=%s AND i.path COLLATE "C">=%s AND i.path COLLATE "C"<%s
          AND position('/' in substring(i.path from length(%s)+1))=0
          AND (d.path IS NOT NULL OR i.last_success IS NOT NULL)
        ORDER BY d.not_found_at NULLS LAST,i.path""",(cid,prefix,prefix[:-1]+'0',prefix)).fetchall()
    scheduled=0
    for row in rows:
        child=row['path']
        if hashlib.sha256(posixpath.basename(child).encode()).hexdigest() in seen:
            if row['not_found_at'] or row['parent_at']:present(c,cid,child)
            continue
        if not seen or is_replica(child) or scheduled>=12 or not needed(c,cid,child):continue
        # A cached parent result is only a hint. Check the child first, then
        # the next refresh of this parent can serve as the independent proof.
        if fresh:
            check=c.execute("""INSERT INTO directory_checks(connector_id,path,parent_at)
                VALUES(%s,%s,%s) ON CONFLICT(connector_id,path) DO UPDATE SET
                parent_at=excluded.parent_at,next_run=now()
                RETURNING not_found_at>now()-%s::interval AS ready""",(cid,child,started,FRESH)).fetchone()
            if check['ready']:continue
        request(c,cid,child)
        scheduled+=1


def _batch(c,check):
    cid=check['connector_id']
    prefix=check['path'].rstrip('/')+'/'
    cutoff=min(check['not_found_at'],check['parent_at'])
    # Lock the resources first, skip concurrent probes, manual operations and
    # recent positive sightings. Do not touch files of other libraries/accounts.
    rows=c.execute("""SELECT r.id FROM resources r
        WHERE r.connector_id=%s AND r.path COLLATE "C">=%s AND r.path COLLATE "C"<%s
          AND r.last_seen_at<%s AND r.retired_at IS NULL
          AND (r.available OR (r.missing_since IS NOT NULL AND NOT r.labels?'directory_missing'))
          AND NOT (r.labels ?| array['owned_replica','relocation'])
          AND NOT ('见微副本'=ANY(string_to_array(r.path,'/')))
          AND NOT EXISTS(SELECT 1 FROM resource_repairs q WHERE q.resource_id=r.id AND q.lease_until>now())
        ORDER BY r.path COLLATE "C" LIMIT %s FOR UPDATE OF r SKIP LOCKED""",
        (cid,prefix,prefix[:-1]+'0',cutoff,BATCH)).fetchall()
    if not rows:return 0
    ids={str(r['id']) for r in rows}
    jobs=c.execute("""SELECT j.id,j.context->'files'->0->>'id' AS rid,j.lease_until>now() AS running,
        w.automatic AND right(j.asset_key,46)='@resource:'||(j.context->'files'->0->>'id')
          AND NOT w.foreground AND NOT w.cancel_requested AND j.state IN ('verifying','scraping','importing')
          AND jsonb_array_length(j.context->'files')=1 AS cancellable
        FROM job_workset w JOIN jobs j ON j.id=w.id
        WHERE j.context->'files'->0->>'id'=ANY(%s) FOR UPDATE OF j""",(list(ids),)).fetchall()
    ids.difference_update(j['rid'] for j in jobs if j['running'])
    if not ids:return 0
    for j in jobs:
        if j['rid'] in ids and j['cancellable']:
            c.execute("""UPDATE jobs SET state='cancelled',updated_at=now(),lease_owner=NULL,lease_until=NULL,
                last_error='已复核源目录缺失，停止此文件的自动入库，保留恢复记录'
                WHERE id=%s""",(j['id'],))
    changed=c.execute("""UPDATE resources SET available=false,missing_since=coalesce(missing_since,now()),
        mapping_version=mapping_version+1,updated_at=now(),
        labels=(labels-'automation_snapshot')||'{"directory_missing":true}'::jsonb
        WHERE id=ANY(%s::uuid[]) RETURNING id,path,mapping_version,labels?'library_path' AS mapped""",
        (list(ids),)).fetchall()
    for r in changed:
        ctx={'observed_version':r['mapping_version'],'observed_path':r['path'],'absence':True,'directory_absent':True}
        c.execute("""INSERT INTO resource_repairs(resource_id,state,context) VALUES(%s,%s,%s)
            ON CONFLICT(resource_id) DO UPDATE SET state=excluded.state,context=excluded.context,
            next_run=now(),updated_at=now(),lease_until=NULL,attempts=0,error=''""",
            (r['id'],'queued' if r['mapped'] else 'missing',Jsonb(ctx)))
    db.audit('directory_missing','目录与上级清单已交叉确认缺失，停用原路径并保留恢复资料',cid,
             {'count':len(changed)},conn=c)
    return len(changed)


def one():
    with db.tx() as c:
        check=c.execute("""SELECT d.* FROM directory_checks d JOIN connectors a ON a.id=d.connector_id
            WHERE a.enabled AND d.next_run<=now() AND d.not_found_at IS NOT NULL AND d.parent_at IS NOT NULL
            AND d.not_found_at>now()-%s::interval AND d.parent_at>now()-%s::interval
            AND starts_with(d.path,rtrim(coalesce(a.config->>'root','/'),'/')||'/')
            AND d.path<>coalesce(a.config->>'root','/')
            ORDER BY d.next_run LIMIT 1 FOR UPDATE OF d SKIP LOCKED""",(FRESH,FRESH)).fetchone()
        if not check or background_budget.playback_active(c) or task_priority.follow_active(c):return False
        c.execute("SET LOCAL lock_timeout='1s'")
        count=_batch(c,check)
        cid,path=check['connector_id'],check['path']
        if count>=BATCH or needed(c,cid,path):
            c.execute("""UPDATE directory_checks SET next_run=now()+%s*interval '1 second'
                WHERE connector_id=%s AND path=%s""",(5 if count else 60,cid,path))
        else:present(c,cid,path)
        return bool(count)
