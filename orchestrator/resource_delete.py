"""Durable deletion of selected media and exclusive metadata, never whole drives."""
import errno,json,re,shutil,time,uuid
from pathlib import Path
from fastapi import Depends,HTTPException
from pydantic import BaseModel
from psycopg.types.json import Jsonb
from . import storage_meter
from . import db,config,media
from .adapters import CloudObjectMissing,Deferred,OpenList,UpstreamError
from .security import seal,unseal,digest,local_path,cloud_path,redacted_error

class Delete(BaseModel):
    confirm_name:str
    all_copies:bool=False

def install(app,admin):
    @app.post('/api/resources/{rid}/delete',dependencies=[Depends(admin)])
    def submit(rid:uuid.UUID,body:Delete):
        with db.tx() as c:
            row=c.execute('SELECT * FROM resources WHERE id=%s FOR UPDATE',(rid,)).fetchone()
            if not row or row['labels'].get('superseded_path'):raise HTTPException(404,'资源不存在或已删除')
            if body.confirm_name!=Path(row['path']).name:raise HTTPException(400,'请输入完整文件名确认永久删除')
            group=c.execute("""SELECT * FROM resources WHERE id=%s OR (%s AND retired_at IS NULL
                AND asset_key=%s AND emby_item_id=%s AND emby_source_id=%s
                AND size=%s AND provider_hash=%s AND provider_hash<>'')""",
                (rid,body.all_copies and bool(row['emby_item_id']),row['asset_key'],row['emby_item_id'],row['emby_source_id'],row['size'],row['provider_hash'])).fetchall()
            ids=[r['id'] for r in group];keys=[r['asset_key'] for r in group]
            for item in sorted(group,key=lambda resource:str(resource['id'])):
                if item['labels'].get('relocation') or not c.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,45)) AS acquired',(str(item['id']),)).fetchone()['acquired']:
                    raise HTTPException(409,'资源正在移动或等待核对，请先处理路径')
            if c.execute("SELECT 1 FROM jobs WHERE asset_key=ANY(%s) AND state NOT IN ('completed','cancelled','failed','blocked') LIMIT 1",(keys,)).fetchone():raise HTTPException(409,'资源仍有活动任务，请先取消或等待任务结束')
            if c.execute("SELECT 1 FROM replica_tasks WHERE source_id=ANY(%s) AND state NOT IN ('completed','failed','expired') LIMIT 1",(ids,)).fetchone():raise HTTPException(409,'副本仍在复制，请先等待完成')
            pending=c.execute("SELECT id FROM resource_deletions WHERE resource_id=%s AND state<>'completed'",(rid,)).fetchone()
            if pending:return {'ok':True,'id':str(pending['id'])}
            token=uuid.uuid4();plan=json.loads(json.dumps(group,default=str))
            for item in plan:
                if item['connector_id']:continue
                path=Path(item['path'])
                if not path.exists():continue
                local=local_path(path,[config.ROOT/'downloads',config.ROOT/'library',config.ROOT/'staging']).stat()
                item['local_proof']=[local.st_dev,local.st_ino,local.st_mtime_ns]
            c.execute('INSERT INTO resource_deletions(id,resource_id,secret) VALUES(%s,%s,%s)',(token,rid,seal({'resources':plan})))
            c.execute('UPDATE resources SET available=false,retired_at=now(),mapping_version=mapping_version+1 WHERE id=ANY(%s)',(ids,))
            c.execute('DELETE FROM link_cache WHERE connector_id=ANY(%s)',([r['connector_id'] for r in group if r['connector_id']],))
            db.audit('resource_delete','已确认永久删除资源、映射及独占资料；共用资料在无引用后清理',token,{'copies':len(ids)},conn=c)
        return {'ok':True,'id':str(token),'message':'删除已排队，后台逐项删除并保留处理结果'}
    @app.get('/api/resources/deletions/list',dependencies=[Depends(admin)])
    def status():
        with db.tx() as c:return {'items':c.execute('SELECT id,resource_id,state,origin,error,updated_at FROM resource_deletions ORDER BY updated_at DESC LIMIT 30').fetchall()}

def absent(cloud,path):
    try:return cloud.stat(path)
    except UpstreamError as error:
        if error.status==404:return None
        raise

def remove_exclusive_sidecars(mapping):
    """Remove only images named for this file; keep season/series artwork."""
    path=Path(mapping);removed=[]
    with db.tx() as c:records=c.execute("SELECT labels->'subtitles' AS sidecars FROM resources WHERE labels->>'library_path'=%s",(mapping,)).fetchall()
    for record in records:
        for item in (record['sidecars'] or {}).values():
            p=Path(item['local_path'])
            if p.parent==path.parent and p.is_file():storage_meter.unlink(local_path(p,[config.ROOT/'library']));removed.append(p.name)
    for suffix in ('.jpg','.jpeg','.png','.webp','-thumb.jpg','-thumb.png','-landscape.jpg','-poster.jpg'):
        image=path.with_name(path.stem+suffix)
        if image.is_file():
            storage_meter.unlink(local_path(image,[config.ROOT/'library']));removed.append(image.name)
    return removed

def retire_iso(task, resource, account):
    """Reserve this one verified file before an OpenList remove is issued."""
    from .background_budget import playback_active

    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922182)')
        policy=c.execute("SELECT value FROM settings WHERE key='disc_policy'").fetchone()
        if not policy or policy['value']['mode']!='delete' or db.system()['paused']:
            raise Deferred('ISO 自动删除已暂停',retry_after=30)
        if playback_active(c):raise Deferred('等待播放结束后处理网盘 ISO',retry_after=30)
        live=c.execute('SELECT config,enabled FROM connectors WHERE id=%s FOR UPDATE',(account['id'],)).fetchone()
        if not live or not live['enabled'] or live['config'].get('root')!=account['config'].get('root'):
            raise UpstreamError('网盘挂载已变化，保留 ISO 待核对',permanent=True)
        current=c.execute('SELECT * FROM resources WHERE id=%s FOR UPDATE',(resource['id'],)).fetchone()
        keys=('path','size','provider_hash','provider_file_id')
        if (not current or str(current['connector_id'])!=resource['connector_id'] or
                any(current[k]!=resource[k] for k in keys) or current['labels'].get('relocation') or
                current['labels'].get('content_changed') or
                current['retired_at'] and current['labels'].get('iso_deletion')!=str(task['id'])):
            raise UpstreamError('源文件已发生变化，保留 ISO 待核对',permanent=True)
        if not c.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,45)) AS acquired',(resource['id'],)).fetchone()['acquired']:
            raise Deferred('源文件正在移动，ISO 暂缓删除',retry_after=30)
        c.execute("""UPDATE resources SET available=false,retired_at=coalesce(retired_at,now()),mapping_version=mapping_version+1,
            labels=labels||jsonb_build_object('iso_deletion',%s::text) WHERE id=%s""",(str(task['id']),resource['id']))


def missing_iso(cloud, path):
    parent,name=path.rsplit('/',1)
    try:listing=cloud.list(parent,refresh=True)
    except CloudObjectMissing:listing={'total':0,'content':[]}
    entries=listing.get('content') or []
    if not isinstance(entries,list) or any(entry.get('name')==name for entry in entries):return False
    # A partial directory is not negative evidence. Confirm the exact path.
    if type(listing.get('total')) is not int or listing['total']!=len(entries):return absent(cloud,path) is None
    return True


def remove_iso(task, resource, account):
    from .disc_policy import mode
    from .path_repair import matches

    cloud=OpenList(account)
    path=cloud.path(resource['path'])
    parent,name=path.rsplit('/',1)
    if not name.lower().endswith('.iso') or not (resource['provider_hash'] or resource['provider_file_id']):
        raise UpstreamError('只允许删除已核验指纹的网盘 ISO 文件',permanent=True)
    with db.tx() as c:
        current=c.execute("SELECT labels->>'iso_deletion' AS incident FROM resources WHERE id=%s",(resource['id'],)).fetchone()
    reserved=current and current['incident']==str(task['id'])
    if reserved and missing_iso(cloud,path):return True
    info=absent(cloud,path)
    if reserved and mode()!='delete':
        if not info or not matches(resource,info):raise Deferred('等待核对先前已发出的 ISO 删除请求',retry_after=60)
        with db.tx() as c:
            c.execute("""UPDATE resources SET retired_at=NULL,available=%s,labels=labels-'iso_deletion',
                mapping_version=mapping_version+1 WHERE id=%s AND labels->>'iso_deletion'=%s AND path=%s""",
                (resource['available'],resource['id'],str(task['id']),path))
            c.execute("UPDATE resource_deletions SET state='cancelled',secret='',error='',updated_at=now() WHERE id=%s",(task['id'],))
        return False
    if info is not None:
        if not matches(resource,info):raise UpstreamError('网盘文件已替换，保留 ISO 待核对',permanent=True)
        reserve=lambda:retire_iso(task,resource,account)
        if account['config'].get('driver')=='115 Cloud':
            from .reconcile import fingerprint
            from .cloud_mirrors import file_info
            file_id,sha=fingerprint(info)
            if file_id.isdigit() and resource['provider_hash'] and sha==resource['provider_hash']:
                from .feeds import Share115
                provider=Share115(account)
            else:
                # A fresh native lookup verifies the mount path, full size
                # and strong hash when OpenList omits the stable file ID.
                provider,file_id=file_info(resource,account,persist_file_id=False,verify_root_path=True)
            provider.request('POST','/rb/delete',data={'fid[0]':file_id},before_send=reserve)
        else:
            cloud.call('remove',{'dir':parent,'names':[name],'follow_seed':False},before_send=reserve)
    if not missing_iso(cloud,path):raise Deferred('等待网盘确认该 ISO 已删除',retry_after=40)
    if info is None:
        retire_iso(task,resource,account)
    return True


def perform(task):
    from .adapters import adapter
    plan=unseal(task['secret']);rows=plan['resources'];ids=[uuid.UUID(r['id']) for r in rows]
    automatic=task.get('origin')=='iso'
    with db.tx() as c:
        if c.execute('SELECT 1 FROM playback_leases WHERE item_id=ANY(%s) AND expires_at>now() LIMIT 1',([r['emby_item_id'] for r in rows if r['emby_item_id']],)).fetchone():raise UpstreamError('仍有活动播放，等待播放结束后删除',retry_after=180)
        if any(not r['connector_id'] for r in rows) and c.execute("SELECT 1 FROM proxy_transfers WHERE expires_at>now() AND viewer LIKE 'emby:%%' LIMIT 1").fetchone():
            raise UpstreamError('本地播放传输仍在进行，稍后再删除',retry_after=90)
    accounts={str(r['id']):r for r in db.connectors('openlist')}
    removed_mappings=set()
    removed_directories=set()
    for resource in rows:
        if resource['id']==plan.get('absent_primary'):
            pass  # Confirmed external deletion: never touch a recycled primary.
        elif resource['connector_id']:
            account=accounts.get(resource['connector_id'])
            if not account:raise UpstreamError('删除目标账号未启用，请先恢复连接')
            if automatic and not remove_iso(task,resource,account):return
            cloud=OpenList(account);path=cloud_path(resource['path'],account['config']['root']);info=None if automatic else absent(cloud,path)
            if info:
                if info.get('is_dir') or int(info.get('size',-1))!=resource['size']:raise UpstreamError('文件发生变化，已停止永久删除，请管理员核对',permanent=True)
                from .path_repair import matches
                if (resource.get('provider_hash') or resource.get('provider_file_id')) and not matches(resource,info):
                    raise UpstreamError('文件稳定编号或强散列已变化，已停止永久删除',permanent=True)
                cloud.call('remove',{'dir':path.rsplit('/',1)[0],'names':[path.rsplit('/',1)[1]]})
                if absent(cloud,path):raise UpstreamError('等待网盘确认删除完成',retry_after=30)
        else:
            path=Path(resource['path'])
            if path.exists():
                target=local_path(path,[config.ROOT/'downloads',config.ROOT/'library',config.ROOT/'staging'])
                observed=target.stat()
                fresh_proof=[observed.st_dev,observed.st_ino,observed.st_mtime_ns]
                if observed.st_size!=resource['size'] or resource.get('local_proof',fresh_proof)!=fresh_proof:
                    raise UpstreamError('本地源已被修改或替换，已停止永久删除',permanent=True)
                target.unlink()
        mapping=resource['labels'].get('library_path')
        with db.tx() as c:
            shared_mapping=c.execute("""SELECT 1 FROM resources WHERE NOT(id=ANY(%s)) AND retired_at IS NULL
                AND (labels->>'library_path'=%s OR (NOT labels?'library_path' AND emby_item_id<>'' AND emby_item_id=%s
                AND emby_source_id=%s AND provider_hash<>'' AND provider_hash=%s AND size=%s)) LIMIT 1""",
                (ids,mapping or '/none',resource['emby_item_id'],resource['emby_source_id'],resource.get('provider_hash',''),resource['size'])).fetchone()
        if mapping and not shared_mapping:
            removed_mappings.add(str(local_path(mapping,[config.ROOT/'library'],exists=False)))
            remove_exclusive_sidecars(mapping)
            with db.tx() as c:
                latest=c.execute('SELECT labels FROM resources WHERE id=%s',(uuid.UUID(resource['id']),)).fetchone()
            quarantined=(latest or {}).get('labels',{}).get('mapping_quarantine')
            if quarantined:
                q=local_path(quarantined,[config.ROOT/'quarantine'],exists=False)
                if q.is_file():q.unlink()
            for path in (Path(mapping),Path(mapping).with_suffix('.nfo')):
                if path.exists():storage_meter.unlink(local_path(path,[config.ROOT/'library']))
            folder=Path(mapping).parent
            for parent in ((folder,folder.parent) if folder.name.startswith('Season ') else (folder,)):
                if not parent.is_relative_to(config.ROOT/'library') or parent==config.ROOT/'library':continue
                manifest=parent/'resource-manifest.json'
                if manifest.is_file():
                    data=json.loads(manifest.read_text(encoding='utf-8'));data['files']=[f for f in data.get('files',[]) if f.get('id') not in {r['id'] for r in rows}]
                    if data['files']:media.atomic_write(manifest,json.dumps(data,ensure_ascii=False).encode())
                    else:storage_meter.unlink(manifest)
                if not any(p.suffix.lower() in media.VIDEO|{'.strm'} for p in parent.rglob('*') if p.is_file()):
                    # Only metadata in this known organized media folder.
                    for path in list(parent.rglob('*')):
                        if path.is_file() and path.suffix.lower() in ('.jpg','.png','.nfo','.json'):storage_meter.unlink(local_path(path,[config.ROOT/'library']))
                    title=parent.parent if parent.name.startswith('Season ') else parent
                    if re.search(r'\[(?:tmdb|tvdb|musicbrainz|local_music)id=[A-Za-z0-9_-]+\]$',title.name,re.I):
                        try:
                            local_path(parent,[config.ROOT/'library'],exists=False).rmdir()
                        except FileNotFoundError:removed_directories.add(str(parent))
                        except OSError as error:
                            if error.errno not in (errno.ENOTEMPTY,errno.EEXIST):raise
                        else:removed_directories.add(str(parent))
        with db.tx() as c:
            shared=c.execute('SELECT 1 FROM resources WHERE asset_key=%s AND NOT(id=ANY(%s)) LIMIT 1',(resource['asset_key'],ids)).fetchone()
        if not shared:
            directory=config.ROOT/'metadata'/digest(media.asset_key(resource['identity']))
            if directory.is_dir():
                owned=local_path(directory,[config.ROOT/'metadata'],exists=False)
                try:shutil.rmtree(owned)
                finally:storage_meter.removed_tree(owned)
    emby_rows=db.connectors('emby')
    if emby_rows and automatic:
        from .path_repair import notify
        for mapping in removed_mappings:notify(Path(mapping),'Deleted')
    elif emby_rows:
        emby=adapter(emby_rows[0]);changed=[str(Path('/media/jianwei')/Path(path).relative_to(config.ROOT/'library')) for path in sorted(removed_mappings|removed_directories)]
        if changed:emby.api('POST','/Library/Media/Updated',json={'Updates':[{'Path':p,'UpdateType':'Deleted'} for p in changed]})
    with db.tx() as c:
        exclusive=[r['asset_key'] for r in rows if not c.execute('SELECT 1 FROM resources WHERE asset_key=%s AND NOT(id=ANY(%s)) LIMIT 1',(r['asset_key'],ids)).fetchone()]
        oldjobs=c.execute("SELECT * FROM jobs WHERE asset_key=ANY(%s) AND state IN ('completed','cancelled','failed','blocked')",(exclusive,)).fetchall()
    for job in oldjobs:
        for account in db.connectors('qbittorrent'):
            qb=adapter(account)
            for torrent in qb.find('jw-'+str(job['id'])):
                qb.stop(torrent['hash']);qb.api('POST','torrents/delete',data={'hashes':torrent['hash'],'deleteFiles':'false'})
        for file in job['context'].get('files',[]):
            for key in ('source','staging'):
                path=Path(file.get(key) or '/nonexistent')
                if path.is_file():local_path(path,[config.ROOT/'downloads'/str(job['id']),config.ROOT/'staging'/str(job['id'])]).unlink()
    with db.tx() as c:
        from .libraries import schedule_deleted_directories
        schedule_deleted_directories(c,removed_directories)
        if not automatic:
            for resource in rows:
                key=digest(str(resource['connector_id'])+'\0'+resource['path'])
                c.execute('INSERT INTO resource_suppressions(key,removed_at) VALUES(%s,now()) ON CONFLICT(key) DO UPDATE SET removed_at=excluded.removed_at',(key,))
        jids=[j['id'] for j in oldjobs]
        c.execute('DELETE FROM outbox WHERE job_id=ANY(%s)',(jids,));c.execute('DELETE FROM cleanup_receipts WHERE job_id=ANY(%s)',(jids,))
        c.execute('UPDATE requests SET job_id=NULL WHERE job_id=ANY(%s)',(jids,));c.execute('DELETE FROM feed_entries WHERE job_id=ANY(%s)',(jids,));c.execute('DELETE FROM jobs WHERE id=ANY(%s)',(jids,))
        c.execute('DELETE FROM media_operations WHERE job_id=ANY(%s)',(jids+ids,))
        c.execute('DELETE FROM remote_delete_receipts WHERE resource_id=ANY(%s)',(ids,))
        c.execute("DELETE FROM replica_tasks WHERE source_id=ANY(%s) OR context->>'resource_id'=ANY(%s)",(ids,[str(x) for x in ids]))
        c.execute('DELETE FROM resources WHERE id=ANY(%s)',(ids,))
        c.execute("UPDATE resource_deletions SET state='completed',secret='',error='',updated_at=now() WHERE id=%s",(task['id'],))
        db.audit('resource_deleted','资源文件、独占元数据及映射已永久删除；共享资料与最小审计保留',task['id'],conn=c)

def one():
    with db.tx() as c:
        task=c.execute("""SELECT * FROM resource_deletions WHERE state='pending' AND next_run<=now()
            AND (lease_until IS NULL OR lease_until<now()) AND (origin<>'iso' OR EXISTS(SELECT 1 FROM settings
                WHERE key='disc_policy' AND value->>'mode'='delete') OR EXISTS(SELECT 1 FROM resources r
                    WHERE r.id=resource_deletions.resource_id AND r.labels->>'iso_deletion'=resource_deletions.id::text))
            ORDER BY (origin='iso'),next_run FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not task:return False
        c.execute("UPDATE resource_deletions SET lease_until=now()+interval '10 minutes' WHERE id=%s",(task['id'],))
    try:perform(task)
    except Exception as e:
        delay=max(15,min(3600,getattr(e,'retry_after',0) or 300))
        failed=getattr(e,'permanent',False)
        with db.tx() as c:
            c.execute("UPDATE resource_deletions SET state=%s,error=%s,next_run=now()+%s*interval '1 second',attempts=attempts+1 WHERE id=%s",('failed' if failed else 'pending',redacted_error(e),delay,task['id']))
            if not failed and task['origin']=='iso':
                # Yield to other eligible media after a provider-specific wait.
                c.execute("UPDATE resource_deletions SET updated_at=now() WHERE id=%s",(task['id'],))
    finally:
        with db.tx() as c:c.execute('UPDATE resource_deletions SET lease_until=NULL WHERE id=%s',(task['id'],))
    return True
