"""A cloud pathname can be reused. A signed resource ID must never change bodies."""
from pathlib import Path
import uuid
from psycopg.types.json import Jsonb
from . import config, db
from .adapters import UpstreamError
from .security import local_path

def replace(c,old):
    """Retire only this observation. The caller adds the new bytes as a fresh resource."""
    rid=old['id']
    if old['retired_at'] or any(old['labels'].get(k) for k in ('relocation','owned_replica','primary_deleted','iso_deletion')):
        return False
    # Do not steal a resource from an in-flight writer. Retry on a fresh page.
    if c.execute("""SELECT 1 FROM jobs WHERE lease_until>now() AND context->'files' @> %s
        UNION ALL SELECT 1 FROM replica_tasks WHERE source_id=%s AND lease_until>now() LIMIT 1""",
        (Jsonb([{'id':str(rid)}]),rid)).fetchone():return False
    c.execute("""UPDATE jobs SET state='cancelled',last_error='源文件已换版，停止旧版本自动入库',
        updated_at=now(),lease_owner=NULL,lease_until=NULL
        WHERE asset_key=%s AND state IN ('verifying','scraping','importing','blocked')
        AND context->>'automatic_origin'='true' AND context->'files'->0->>'id'=%s
        AND jsonb_array_length(context->'files')=1 AND coalesce(lease_until<=now(),true)""",
        (old['asset_key']+'@resource:'+str(rid),str(rid)))
    # Reserve the old signed UUID for its existing mirrors. A non-cloud locator
    # keeps the unique location free without making the old object addressable.
    mapping=old['labels'].get('library_path')
    archive={'superseded_path':old['path'],'content_changed':True,
             'previous_emby_item_id':old['emby_item_id'],'recognition':{'state':'manual','reason':'旧文件已被替换，签名及映射已停用'}}
    c.execute("""UPDATE resources SET path='@superseded:'||id::text,available=false,
        retired_at=now(),missing_since=coalesce(missing_since,now()),updated_at=now(),
        verified_at=NULL,emby_item_id='',emby_source_id='',mapping_version=mapping_version+1,
        labels=(labels-'playback_tracks'-'disc_stream'-'intake_job_id'-'automation_snapshot')||%s WHERE id=%s""",
        (Jsonb(archive),rid))
    c.execute("DELETE FROM mirror_demands WHERE source_id=%s",(rid,))
    if mapping:
        c.execute("""INSERT INTO resource_repairs(resource_id,context) VALUES(%s,'{"superseded":true}')
            ON CONFLICT(resource_id) DO UPDATE SET context=excluded.context,state='queued',attempts=0,
            next_run=now(),error='',updated_at=now()""",(rid,))
    else:
        c.execute('DELETE FROM resource_repairs WHERE resource_id=%s',(rid,))
    db.audit('resource_content_changed','同路径已换版，保留历史文件身份，新内容独立识别与核验',rid,conn=c)
    return True


def withdraw(resource):
    """A previous generation can withdraw only a STRM that still names its anchor."""
    from . import path_repair
    with db.tx() as c:
        r=c.execute("""SELECT * FROM resources WHERE id=%s AND retired_at IS NOT NULL AND NOT available
            AND path='@superseded:'||id::text AND labels?'superseded_path' FOR UPDATE""",(resource['id'],)).fetchone()
        if not r:return
        mapping=r['labels'].get('library_path')
        if not mapping:return
        path=local_path(mapping,[config.ROOT/'library'],exists=False)
        if path.suffix.lower()!='.strm':return
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,52))',(str(path),))
        if c.execute("""SELECT 1 FROM resources WHERE labels->>'library_path'=%s
             AND retired_at IS NULL AND available LIMIT 1""",(mapping,)).fetchone():return
        if not path.exists() and r['labels'].get('mapping_quarantine'):return
        if path.is_file():
            local_path(path,[config.ROOT/'library'])
            anchor=r['labels'].get('strm_anchor') or r['labels'].get('replica_of') or str(r['id'])
            if path.stat().st_size>65536 or '/internal/source/'+str(anchor)+'/' not in path.read_text(encoding='utf-8'):
                raise UpstreamError('旧版本映射不属于原资源，保留现场待核对',permanent=True)
            dest=local_path(config.ROOT/'quarantine'/'mappings'/str(r['id'])/path.name,[config.ROOT/'quarantine'],exists=False)
            path_repair.relocate_mapping(path,dest)
            c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb({'mapping_quarantine':str(dest)}),r['id']))
    path_repair.notify(path,'Deleted')


def reindex_restored(c,r,*,missing=False):
    """Keep the original identity and artwork, let intake reacquire a missing native binding."""
    if not r['available'] or r['retired_at'] or r['labels'].get('content_changed'):return
    if r['emby_item_id'] and not missing:
        if r['labels'].get('playback_tracks') or not c.execute("""SELECT 1 FROM jobs
            WHERE asset_key=%s AND state='cancelled' AND context->>'automatic_origin'='true'
            AND last_error LIKE '已复核源目录缺失%%' LIMIT 1""",
            (r['asset_key']+'@resource:'+str(r['id']),)).fetchone():return
    c.execute("""UPDATE resources SET emby_item_id='',emby_source_id='',verified_at=NULL,
        mapping_version=mapping_version+1,updated_at=now(),
        labels=(labels-'automation_snapshot'-'automation_retry_at'-'intake_job_id'-'playback_tracks'
             -'replica_of'-'strm_anchor'-'path_repair')||'{"reindex_return":true}'::jsonb
        WHERE id=%s AND available AND retired_at IS NULL""",(r['id'],))
