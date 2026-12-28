"""网盘文件移动核对：只使用供应商稳定编号/强散列，不凭文件名合并。"""
import uuid
from pathlib import PurePosixPath
from psycopg.types.json import Jsonb
from . import db,media

def fingerprint(entry):
    hashes=entry.get('hash_info') or {}
    if isinstance(hashes,str):
        try:hashes=__import__('json').loads(hashes)
        except ValueError:hashes={}
    hashes={k.lower():v for k,v in hashes.items()}
    sha=str(hashes.get('sha1') or hashes.get('sha256') or entry.get('sha1') or '').lower()
    if not __import__('re').fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}',sha):sha=''
    return str(entry.get('id') or entry.get('file_id') or ''),sha

def observed(c,row,path,entry):
    from .security import digest
    if c.execute('SELECT 1 FROM resource_suppressions WHERE key=%s',(digest(str(row['id'])+'\0'+path),)).fetchone():return
    fid,sha=fingerprint(entry);size=int(entry.get('size') or 0)
    prior=c.execute("SELECT * FROM resources WHERE coalesce(connector_id,'00000000-0000-0000-0000-000000000000'::uuid)=%s AND path=%s",
                    (row['id'],path)).fetchone()
    if (not prior or not prior['emby_item_id']) and (fid or sha):
        matches=c.execute("""SELECT * FROM resources WHERE connector_id=%s AND size=%s AND retired_at IS NULL AND id<>%s
            AND ((%s<>'' AND provider_file_id=%s AND (provider_hash='' OR %s='' OR provider_hash=%s))
                 OR (%s<>'' AND provider_hash=%s AND missing_since IS NOT NULL)) LIMIT 2""",
                          (row['id'],size,prior['id'] if prior else uuid.UUID(int=0),fid,fid,sha,sha,sha,sha)).fetchall()
        if c.execute("SELECT 1 FROM resources WHERE connector_id=%s AND retired_at IS NULL AND labels?'relocation' AND labels->'relocation'->>'target'=%s",(row['id'],path)).fetchone():
            return  # The explicit move will verify and commit the target itself.
        busy=prior and (c.execute("SELECT 1 FROM jobs WHERE state NOT IN ('completed','cancelled','failed') AND context::text LIKE %s LIMIT 1",('%'+str(prior['id'])+'%',)).fetchone() or c.execute('SELECT 1 FROM replica_tasks WHERE source_id=%s LIMIT 1',(prior['id'],)).fetchone())
        if len(matches)==1 and not busy:
            if prior:c.execute('DELETE FROM resources WHERE id=%s',(prior['id'],))
            prior=matches[0]
            c.execute('UPDATE resources SET path=%s,missing_since=NULL,available=true,mapping_version=mapping_version+1,updated_at=now() WHERE id=%s',(path,prior['id']))
            c.execute('DELETE FROM link_cache WHERE connector_id=%s',(row['id'],))
            db.audit('resource_moved','已按供应商编号或强散列恢复移动文件映射，原生媒体 ID 保留',prior['id'],conn=c)
    disc=PurePosixPath(path).suffix.lower() in media.DISC_IMAGES
    labels=media.quality(path)
    if disc:labels.update(disc_image=True)
    if prior:
        replaced=prior['size']!=size or bool(sha and prior['provider_hash'] and sha!=prior['provider_hash'])
        if replaced:
            # A replaced path is new content, never an already verified movie.
            # Do not rewrite/delete the remote file or silently retain old art.
            c.execute("UPDATE resources SET verified_at=NULL,emby_item_id='',emby_source_id='',mapping_version=mapping_version+1,labels=(labels-'automation_snapshot'-'disc_stream'-'probe_zero'-'invalid_media')||%s WHERE id=%s",(Jsonb({'content_changed':True,'previous_emby_item_id':prior['emby_item_id'],'recognition':{'state':'manual','reason':'同路径文件大小或强散列已变化，旧播放映射已隔离；请核实身份后重新入库'}}),prior['id']))
            c.execute('DELETE FROM link_cache WHERE connector_id=%s',(row['id'],))
            db.audit('resource_content_changed','同路径文件内容变化，保留原文件并隔离旧播放映射，需重新核实',prior['id'],conn=c)
        c.execute("""UPDATE resources SET size=%s,available=(retired_at IS NULL),missing_since=NULL,last_seen_at=now(),
            mapping_version=mapping_version+CASE WHEN missing_since IS NOT NULL OR (retired_at IS NULL)<>available THEN 1 ELSE 0 END,
            provider_file_id=coalesce(nullif(%s,''),provider_file_id),provider_hash=coalesce(nullif(%s,''),provider_hash),
            labels=(labels-'directory_missing')||%s,updated_at=CASE WHEN size<>%s OR missing_since IS NOT NULL OR (retired_at IS NULL)<>available
                OR nullif(%s,'') IS DISTINCT FROM nullif(provider_file_id,'') AND %s<>''
                OR nullif(%s,'') IS DISTINCT FROM nullif(provider_hash,'') AND %s<>''
                OR (%s AND NOT labels?'disc_image') THEN now() ELSE updated_at END WHERE id=%s""",
            (size,fid,sha,Jsonb(labels if disc else {}),size,fid,fid,sha,sha,disc,prior['id']))
        if prior['labels'].get('mapping_quarantine') and prior['size']==size and (not prior['provider_hash'] or prior['provider_hash']==sha):
            # Restore the exact local mapping after a trustworthy incremental
            # observation; the worker will still verify before serving it.
            c.execute("""INSERT INTO resource_repairs(resource_id,context) VALUES(%s,'{"applied":true}')
              ON CONFLICT(resource_id) DO UPDATE SET state='queued',context=excluded.context,next_run=now(),error=''""",(prior['id'],))
        return not prior['retired_at'] and (replaced or not prior['emby_item_id'] and
            (not prior['available'] or bool(sha and sha!=prior['provider_hash'])))
    from .indexer import infer_identity
    ident=None if disc else infer_identity(path)
    if disc:labels['recognition']={'state':'pending','reason':media.DISC_IMAGE_NOTE}
    key=media.asset_key(ident) if ident else 'unmatched:'+__import__('hashlib').sha256(path.encode()).hexdigest()
    return bool(c.execute('INSERT INTO resources(id,asset_key,connector_id,path,size,identity,labels,provider_file_id,provider_hash,last_seen_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,now()) ON CONFLICT DO NOTHING',
              (uuid.uuid4(),key,row['id'],path,size,Jsonb(ident or {}),Jsonb(labels),fid,sha)).rowcount)

def missing(c,connector,directory,started):
    # Only a fully successful directory snapshot can mark a child as missing.
    prefix=directory.rstrip('/')+'/'
    # In byte ordering, '0' immediately follows '/'. A bounded range lets
    # PostgreSQL use the cloud-path index even when the query is prepared.
    end=prefix[:-1]+'0'
    c.execute("""UPDATE resources SET missing_since=now() WHERE connector_id=%s AND last_seen_at<%s AND missing_since IS NULL
        AND path COLLATE "C">=%s AND path COLLATE "C"<%s AND position('/' in substring(path from length(%s)+1))=0
        AND retired_at IS NULL""",(connector,started,prefix,end,prefix))
    # Missing resources leave the routing pool after the configured grace;
    # upstream errors never call this routine and never erase source files.
    from . import db
    c.execute("UPDATE resources SET available=false,mapping_version=mapping_version+1 WHERE connector_id=%s AND available AND missing_since<now()-%s*interval '1 hour'",(connector,int(db.system()['missing_grace_hours'])))
    from . import path_repair
    for row in c.execute("""SELECT r.id FROM resources r LEFT JOIN resource_repairs q ON q.resource_id=r.id
          WHERE r.connector_id=%s AND r.missing_since IS NOT NULL AND r.last_seen_at<%s AND r.path COLLATE "C">=%s AND r.path COLLATE "C"<%s
          AND position('/' in substring(r.path from length(%s)+1))=0 AND r.emby_item_id<>'' AND r.retired_at IS NULL
          ORDER BY (q.resource_id IS NOT NULL),q.updated_at NULLS FIRST LIMIT 20""",(connector,started,prefix,end,prefix)).fetchall():
        path_repair.enqueue(row,conn=c)


def missing_directory(c,connector,directory):
    """An explicit missing directory queues bounded child checks, never a bulk removal."""
    from . import path_repair
    prefix=directory.rstrip('/')+'/'
    rows=c.execute("""SELECT r.id FROM resources r LEFT JOIN resource_repairs q ON q.resource_id=r.id
      WHERE r.connector_id=%s AND r.path COLLATE "C">=%s AND r.path COLLATE "C"<%s AND r.emby_item_id<>'' AND r.retired_at IS NULL
      AND (q.resource_id IS NULL OR q.context->>'observed_path' IS DISTINCT FROM r.path OR q.state='completed' AND r.available)
      ORDER BY r.last_seen_at LIMIT 20 FOR UPDATE OF r SKIP LOCKED""",(connector,prefix,prefix[:-1]+'0')).fetchall()
    for row in rows:path_repair.enqueue(row,conn=c)
