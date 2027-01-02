"""Error-triggered, bounded repair. Never recursively scan or delete cloud media."""
import hashlib,posixpath,re,time,uuid,threading
from itertools import islice
from pathlib import Path
import httpx
from psycopg.types.json import Jsonb
from . import storage_meter
from . import db,config
from .adapters import OpenList,UpstreamError,Deferred,CloudObjectMissing
from .security import cloud_path,local_path,redacted_error


def enqueue(resource,conn=None,cooldown=300):
    def save(c):
        observed=c.execute('SELECT path,mapping_version FROM resources WHERE id=%s',(resource['id'],)).fetchone()
        if not observed:return None
        stamp={'observed_path':observed['path'],'observed_version':observed['mapping_version']}
        return c.execute("""INSERT INTO resource_repairs(resource_id,context) VALUES(%s,%s)
          ON CONFLICT(resource_id) DO UPDATE SET state='queued',context=excluded.context,attempts=0,error='',next_run=now()
          WHERE resource_repairs.state IN ('completed','missing','review') AND
            (resource_repairs.updated_at<now()-%s*interval '1 second' OR resource_repairs.context->'observed_version' IS DISTINCT FROM excluded.context->'observed_version'
             OR resource_repairs.context->>'observed_path' IS DISTINCT FROM excluded.context->>'observed_path')
            OR resource_repairs.state='queued' AND resource_repairs.context @> '{"played_path_check":true}'
               AND (resource_repairs.lease_until IS NULL OR resource_repairs.lease_until<now())
               AND resource_repairs.context->'observed_version' IS DISTINCT FROM excluded.context->'observed_version'
          RETURNING resource_id""",(resource['id'],Jsonb(stamp),cooldown)).fetchone()
    if conn:return bool(save(conn))
    with db.tx() as c:return bool(save(c))


def seed_missing():
    """Catch up recent missing items and obsolete incomplete-search reviews."""
    with db.tx() as c:
        c.execute("""UPDATE resource_repairs q SET state='queued',context='{}',next_run=now(),error='',attempts=0
            FROM resources r WHERE r.id=q.resource_id AND r.retired_at IS NULL AND NOT r.available
            AND r.missing_since IS NOT NULL AND q.state='review' AND q.error='115 搜索结果未完整核实，暂时保留 STRM'""")
        rows=c.execute("""SELECT id FROM resources WHERE NOT available AND missing_since>now()-interval '1 day'
          AND retired_at IS NULL AND emby_item_id<>'' AND connector_id IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM resource_repairs q WHERE q.resource_id=resources.id)
          ORDER BY missing_since DESC LIMIT 20""").fetchall()
        for row in rows:enqueue(row,conn=c)
    return len(rows)


def _write_context(c,task,context):
    # A fresh scan can replace a leased repair with a restore request.
    sql="UPDATE resource_repairs SET context=%s WHERE resource_id=%s AND state='queued'"
    args=[Jsonb(context),task['resource_id']]
    if '_stored' in task:
        sql+=' AND context=%s'
        args.append(Jsonb(task['_stored']))
    if not c.execute(sql,args).rowcount:
        raise Deferred('复核任务已更新，保留新任务',retry_after=10)


def checkpoint(task,**patch):
    context=task['context']|patch
    with db.tx() as c:_write_context(c,task,context)
    task['context'].update(patch)
    task['_stored']=context


def _observation(resource):
    return {'observed_path':resource['path'],'observed_version':resource['mapping_version'],
            'observed_last_seen_at':resource['last_seen_at'].isoformat()}


def matches(resource,info):
    from .reconcile import fingerprint
    fid,sha=fingerprint(info)
    return not info.get('is_dir') and int(info.get('size',-1))==resource['size'] and bool(
        resource['provider_hash'] and sha==resource['provider_hash'] or
        resource['provider_file_id'] and fid==resource['provider_file_id'] and not (resource['provider_hash'] and sha and sha!=resource['provider_hash']))


def native_path(account,data,name,root_id):
    crumbs=data.get('path')
    if not isinstance(crumbs,list) or len(crumbs)>32:raise UpstreamError('未返回有效目录路径，等待人工定位',permanent=True)
    ids=[str(x.get('cid','')) for x in crumbs]
    if root_id not in ids:raise UpstreamError('文件已移出此账号挂载根目录，未扩大访问范围',permanent=True)
    parts=[str(x.get('name','')) for x in crumbs[ids.index(root_id)+1:]]+[name]
    if any(not p or '/' in p or '\\' in p or p in ('.','..') for p in parts):raise UpstreamError('供应商目录名称无效',permanent=True)
    return cloud_path(account['config']['root'].rstrip('/')+'/'+('/'.join(parts)),account['config']['root'])


def locate_native(task,resource,account,*,foreground=False):
    from .feeds import Share115
    provider=Share115(account,priority=True) if foreground else Share115(account)
    root_id=str(provider.addition.get('root_folder_id') or '0');ctx=task['context']
    stamp=_observation(resource)
    if (any(ctx.get(k)!=v for k,v in stamp.items()) or
            'candidate' in ctx and time.time()-float(ctx.get('lookup_checked_at',0))>120):
        # Old queued repairs may carry a pre-delete location forever. A bounded
        # ID recheck replaces that checkpoint; errors still do not imply delete.
        for key in ('candidate','target','refreshed','parent_missing','provider_deleted','stable_id_missing','lookup_complete','lookup_checked_at'):
            ctx.pop(key,None)
        ctx.update(stamp)
    if 'candidate' not in ctx:
        found=[];complete=False;deleted=False
        fid=resource['provider_file_id']
        if fid.isdigit():
            # Stable provider identity also survives a rename. Authentication
            # failures are not evidence of deletion and are never suppressed.
            try:response=provider.request('GET','/files/get_info',params={'file_id':fid})
            except CloudObjectMissing:
                # Native 115 can return a typed missing response for a stale
                # file ID. Continue with the bounded search and fresh parent
                # listing before deciding whether to hide the STRM.
                response={'data':[]}
            except UpstreamError as error:
                if error.status not in (70005,231011,50003,50015):raise
                response={'data':[]}
            found=response.get('data');complete=True
            if found==[]:checkpoint(task,stable_id_missing=True)
        if not fid.isdigit() or isinstance(found,list) and not found:
            # Provider-side indexed search, ONE page. It is not fs/search or a
            # directory traversal. Fuzzy server results are verified locally.
            query=posixpath.basename(resource['path'])
            response=provider.request('GET','/files/search',params={'aid':1,'cid':root_id,'format':'json','offset':0,'limit':20,'search_value':query,'type':4,'count_folders':1})
            found=response.get('data');count=response.get('count')
            complete=isinstance(count,(int,str)) and str(count).isdigit() and int(count)<=20
        if not isinstance(found,list):raise UpstreamError('文件定位没有返回有效结果，未撤下媒体')
        valid=[]
        for value in found:
            # 115 returns recycle-bin objects from get_info with aid=120.
            # Their old file IDs/pickcodes are not active cloud media.
            if str(value.get('aid','1'))=='120':
                if fid.isdigit() and str(value.get('fid',''))==fid:deleted=True
                continue
            info={'id':str(value.get('fid') or ''),'name':value.get('n',''),'size':value.get('s',-1),'sha1':value.get('sha',''),'is_dir':not bool(value.get('fid')),'cid':str(value.get('cid',''))}
            if matches(resource,info):valid.append(info)
        if len(valid)>1:raise UpstreamError('存在多个等价位置，请在资源详情选择目标，未猜测路径',permanent=True)
        if not complete and valid and str(valid[0]['id'])!=fid:
            raise UpstreamError('115 搜索结果不完整，找到的同文件位置需要人工确认',permanent=True)
        if deleted and not valid:ctx['provider_deleted']=True
        else:ctx.pop('provider_deleted',None)
        checkpoint(task,candidate=valid[0] if valid else None,lookup_complete=complete,lookup_checked_at=time.time())
    candidate=ctx['candidate']
    if not candidate:return None
    if not candidate['cid'].isdigit():raise UpstreamError('文件缺少有效父目录编号，未修改映射',permanent=True)
    if not ctx.get('target'):
        data=provider.request('GET','/files',params={'aid':1,'cid':candidate['cid'],'offset':0,'limit':1,'show_dir':1,'format':'json'})
        checkpoint(task,target=native_path(account,data,candidate['name'],root_id))
    return ctx['target']


def refresh_parent(task,cloud,path):
    parent=posixpath.dirname(path);key='repair-dir:'+str(cloud.row['id'])+':'+parent
    # Coalesce users clicking the same missing directory. This gate is only a
    # refresh budget, never a proof that a different request completed a list.
    with db.tx() as c:
        gate=c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,'repair',now()+interval '60 seconds')
          ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at WHERE operation_leases.expires_at<now() RETURNING key""",(key,)).fetchone()
    if not gate:raise Deferred('同目录刚完成或正在核对，合并请求等待缓存更新',retry_after=60)
    result=cloud.call('list',{'path':cloud.path(parent),'password':cloud.secret.get('path_password',''),'page':1,'per_page':100,'refresh':True})
    if isinstance(result,dict) and result.get('content') is None and type(result.get('total')) is int and result['total']==0:
        result=result|{'content':[]}
    if not isinstance(result,dict) or not isinstance(result.get('content'),list):raise UpstreamError('目录快照无效，未撤下媒体')
    checkpoint(task,refreshed=path)
    return result


def relocate_mapping(source,target):
    """Copy-verify-unlink works across the separate SSD library/data mounts."""
    from .media import atomic_write
    content=source.read_bytes()
    if len(content)>65536:raise UpstreamError('STRM大小异常，未处理',permanent=True)
    if target.exists() and target.read_bytes()!=content:raise UpstreamError('映射目标内容冲突，未覆盖',permanent=True)
    target.parent.mkdir(parents=True,exist_ok=True)
    if not target.exists():atomic_write(target,content)
    if target.read_bytes()!=content or source.read_bytes()!=content:raise UpstreamError('映射复制期间内容变化，保留两侧等待核对',permanent=True)
    storage_meter.unlink(source)


def hide_mapping(task,resource):
    """Reversibly remove only the dead STRM; keep its NFO and SSD artwork."""
    mapping=resource['labels'].get('library_path')
    if not mapping:return
    path=local_path(mapping,[config.ROOT/'library'],exists=False)
    if path.suffix.lower()!='.strm':raise UpstreamError('不处理真实本地媒体文件',permanent=True)
    with db.tx() as c:
        fresh=c.execute('SELECT * FROM resources WHERE id=%s FOR UPDATE',(resource['id'],)).fetchone()
        if (not fresh or fresh['available'] or not fresh['missing_since'] or fresh['retired_at']
                or fresh['path']!=resource['path'] or fresh['last_seen_at']!=resource['last_seen_at']
                or fresh['labels'].get('library_path')!=mapping):
            raise Deferred('资源状态已变，未撤下映射',retry_after=30)
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,52))',(str(path),))
        # A multi-version item can share an Emby ID and even a blank or
        # stale source ID. Preserve shared paths and proven replicas only.
        healthy=c.execute("""SELECT 1 FROM resources WHERE id<>%s AND available AND retired_at IS NULL
            AND (expires_at IS NULL OR expires_at>now())
            AND (labels->>'library_path'=%s OR (
                emby_item_id=%s AND emby_item_id<>'' AND emby_source_id=%s
                AND (emby_source_id<>'' OR labels->>'strm_anchor'=%s OR labels->>'replica_of'=%s)
                AND provider_hash=%s AND provider_hash<>'' AND size=%s AND asset_key=%s
                AND verified_at IS NOT NULL AND NOT labels ?| array['content_changed','library_detached','invalid_media','primary_deleted']
            )) LIMIT 1""",(fresh['id'],mapping,fresh['emby_item_id'],fresh['emby_source_id'],
                           str(fresh['id']),str(fresh['id']),fresh['provider_hash'],fresh['size'],fresh['asset_key'])).fetchone()
        if healthy:return
        destination=config.ROOT/'quarantine'/'mappings'/str(resource['id'])/path.name
        destination=local_path(destination,[config.ROOT/'quarantine'],exists=False)
        if path.is_file():
            local_path(path,[config.ROOT/'library']);destination.parent.mkdir(parents=True,exist_ok=True)
            if destination.exists() and destination.read_bytes()!=path.read_bytes():raise UpstreamError('映射隔离目录冲突，未覆盖',permanent=True)
            relocate_mapping(path,destination)
        labels={'mapping_quarantine':str(destination)}
        if destination.is_file():
            labels['mapping_quarantine_sha256']=_mapping_digest(destination)
        c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb(labels),resource['id']))
    notify(path,'Deleted')


def notify(path,kind):
    from .adapters import Emby
    accounts=db.connectors('emby')
    if accounts:
        local=local_path(path,[config.ROOT/'library'],exists=False)
        remote='/media/jianwei/'+local.relative_to(config.ROOT/'library').as_posix()
        emby=Emby(accounts[0])
        emby.api('POST','/Library/Media/Updated',json={'Updates':[{'Path':remote,'UpdateType':kind}]})
        with db.tx() as c:
            rows=c.execute("SELECT id,coalesce(nullif(emby_item_id,''),labels->>'previous_emby_item_id') AS emby_item_id,labels->>'mapping_parent_id' AS parent FROM resources WHERE labels->>'library_path'=%s AND (retired_at IS NULL OR %s) ORDER BY retired_at NULLS FIRST LIMIT 20",(str(path),kind=='Deleted')).fetchall()
        ids=[r['emby_item_id'] for r in rows if r['emby_item_id']]
        parents={r['parent'] for r in rows if r['parent']}
        missing=False
        if ids:
            items=emby.api('GET','/Items',params={'Ids':','.join(ids),'Fields':'Path,ParentId,MediaSources','Limit':20}).json().get('Items')
            if not isinstance(items,list):raise UpstreamError('Emby 媒体核对结果无效，稍后重试')
            missing=kind=='Created'
            for item in items:
                paths={item.get('Path'),*(source.get('Path') for source in item.get('MediaSources') or [])}
                if remote in paths:missing=False
                if kind=='Deleted' and item.get('Type')=='Movie' and remote in paths:
                    verify_movie_folder(emby,local,remote,item.get('ParentId'))
                if item.get('Type')=='Episode' and remote in paths and item.get('SeasonId'):
                    parent=str(item['SeasonId']);parents.add(parent)
                    with db.tx() as c:c.execute('UPDATE resources SET labels=labels||%s WHERE id=ANY(%s)',(Jsonb({'mapping_parent_id':parent}),[r['id'] for r in rows]))
        for parent in parents:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',parent):continue
            with db.tx() as c:
                gate=c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,'repair',now()+interval '60 seconds')
                  ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at WHERE operation_leases.expires_at<now() RETURNING key""",('native-season-check:'+parent,)).fetchone()
            if not gate:
                if kind!='Deleted':raise Deferred('对应季目录刚完成或正在校验，合并后稍后确认',retry_after=15)
                # Dozens of episodes removed together require one final
                # validation, not one retrying notification per episode.
                with db.tx() as c:
                    c.execute("""INSERT INTO season_rechecks(season,next_run) VALUES(%s,now()+interval '65 seconds')
                        ON CONFLICT(season) DO UPDATE SET revision=season_rechecks.revision+1""",(parent,))
                continue
            emby.api('POST','/Items/'+parent+'/Refresh',params={'Recursive':'true','MetadataRefreshMode':'ValidationOnly','ImageRefreshMode':'ValidationOnly','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
        if missing:return False


def recheck_season():
    from . import background_budget,task_priority
    from .adapters import Emby
    with db.tx() as c:
        row=c.execute("""SELECT * FROM season_rechecks WHERE next_run<=now()
            ORDER BY next_run LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
        if not row or background_budget.playback_active(c) or task_priority.follow_active(c):return False
        parent=row['season']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',parent):return False
        c.execute("UPDATE season_rechecks SET next_run=now()+interval '3 minutes' WHERE season=%s",(parent,))
        # The recorded parent may have been removed or the file recovered.
        if not c.execute("""SELECT 1 FROM resources WHERE NOT available AND missing_since IS NOT NULL
               AND labels->>'mapping_parent_id'=%s LIMIT 1""",(parent,)).fetchone():
            c.execute('DELETE FROM season_rechecks WHERE season=%s',(parent,))
            return False
    accounts=db.connectors('emby')
    if not accounts:return False
    emby=Emby(accounts[0])
    items=emby.api('GET','/Items',params={'Ids':parent,'Fields':'Path','Limit':1}).json().get('Items',[])
    if any(str(i.get('Id'))==parent and i.get('Type')=='Season' for i in items):
        emby.api('POST','/Items/'+parent+'/Refresh',params={'Recursive':'true','MetadataRefreshMode':'ValidationOnly','ImageRefreshMode':'ValidationOnly','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
    with db.tx() as c:
        c.execute('DELETE FROM season_rechecks WHERE season=%s AND revision=%s',(parent,row['revision']))
    return True


def verify_movie_folder(emby,local,remote,parent_id):
    """Validate the physical SSD folder holding a removed movie mapping."""
    from .background_budget import busy,playback_active
    if busy(memory_floor_mib=48,reclaim_clean_cache=True) or playback_active():
        raise Deferred('播放或主机负载优先，稍后核对电影映射',retry_after=30)
    expected=str(Path(remote).parent)
    hints={'Fields':'Path','IncludeItemTypes':'Folder','Limit':2}
    folders=emby.api('GET','/Items',params=hints|{'Path':expected,'Recursive':'true'}).json().get('Items',[])
    exact=[f for f in folders if f.get('Type')=='Folder' and f.get('Path')==expected]
    if not exact and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(parent_id or '')):
        # A film's own folder may be flattened. Only its immediate physical
        # parent on the SSD can be checked, never a virtual collection.
        folders=emby.api('GET','/Items',params=hints|{'Ids':str(parent_id)}).json().get('Items',[])
        direct={expected,str(Path(expected).parent)}
        exact=[f for f in folders if f.get('Type')=='Folder' and f.get('Path') in direct]
    if len(exact)!=1:return
    folder_id=str(exact[0].get('Id',''))
    base=Path('/media/jianwei');directory=Path(exact[0]['Path'])
    if directory==base or not directory.is_relative_to(base) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',folder_id):return
    host=local_path(config.ROOT/'library'/directory.relative_to(base),[config.ROOT/'library'],exists=False)
    if not host.is_dir() or len(list(islice(host.iterdir(),101)))>100:return
    with db.tx() as c:
        admitted=c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,'repair',now()+interval '60 seconds')
          ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at WHERE operation_leases.expires_at<now() RETURNING key""",
          ('native-movie-check:'+folder_id,)).fetchone()
    if not admitted:raise Deferred('电影目录刚完成或正在校验，稍后确认',retry_after=60)
    emby.api('POST','/Items/'+folder_id+'/Refresh',params={'Recursive':'false','MetadataRefreshMode':'ValidationOnly',
        'ImageRefreshMode':'ValidationOnly','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})


def _mapping_digest(path):
    with path.open('rb') as stream:content=stream.read(65537)
    if len(content)>65536:raise UpstreamError('STRM大小异常，未处理',permanent=True)
    return hashlib.sha256(content).hexdigest()


def _restorable(c,resource):
    fresh=c.execute("""SELECT * FROM resources WHERE id=%s AND available AND missing_since IS NULL
        AND retired_at IS NULL AND (expires_at IS NULL OR expires_at>now()) FOR UPDATE""",(resource['id'],)).fetchone()
    fields=('connector_id','path','mapping_version','size','provider_hash','emby_item_id','emby_source_id')
    if not fresh or any(fresh[k]!=resource[k] for k in fields):return None
    labels=fresh['labels']
    if any(labels.get(k) for k in ('content_changed','primary_deleted','library_detached','invalid_media')):return None
    if any(labels.get(k)!=resource['labels'].get(k) for k in ('library_path','mapping_quarantine','mapping_quarantine_sha256')):return None
    return fresh


def restore_mapping(resource):
    saved=resource['labels'].get('mapping_quarantine');mapping=resource['labels'].get('library_path')
    if not saved or not mapping:return
    with db.tx() as c:
        fresh=_restorable(c,resource)
        if not fresh:return
        target=local_path(mapping,[config.ROOT/'library'],exists=False)
        source=local_path(saved,[config.ROOT/'quarantine'],exists=False)
        expected=config.ROOT/'quarantine'/'mappings'/str(resource['id'])/target.name
        if target.suffix.lower()!='.strm' or source!=expected:
            raise UpstreamError('隔离映射与当前资源不符，未恢复',permanent=True)
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,52))',(str(target),))
        # A failed Emby notification may leave the restored file in place.
        # Never treat another version at that path as a successful retry.
        proof=fresh['labels'].get('mapping_quarantine_sha256')
        if source.is_file():
            local_path(source,[config.ROOT/'quarantine'])
            if proof and _mapping_digest(source)!=proof:
                raise UpstreamError('隔离映射内容已变化，未恢复',permanent=True)
            relocate_mapping(source,target)
        if not target.is_file():raise UpstreamError('隔离映射丢失，请重新入库恢复',permanent=True)
        digest=_mapping_digest(target)
        if proof and digest!=proof:raise UpstreamError('原映射位置已被占用，请人工核对',permanent=True)
    # No database locks across the Emby request. A replacement or a new
    # deletion can supersede this restore before the notification returns.
    from .source_replacement import reindex_restored
    notice=notify(target,'Created')
    with db.tx() as c:
        fresh=_restorable(c,resource)
        if not fresh:return
        if not target.is_file() or _mapping_digest(local_path(target,[config.ROOT/'library']))!=digest:
            raise UpstreamError('通知期间映射已变更，未解除隔离',permanent=True)
        reindex_restored(c,fresh,missing=notice is False)
        c.execute("UPDATE resources SET labels=labels-'mapping_quarantine'-'mapping_quarantine_sha256' WHERE id=%s",(resource['id'],))
        from . import subtitles
        subtitles.restored(c,resource['id'])


def rebind(task,resource,account,path,info):
    if not matches(resource,info):
        raise UpstreamError('新路径文件大小或强散列不符，未更新映射',permanent=True)
    from .reconcile import fingerprint
    fid,sha=fingerprint(info)
    candidate=task['context'].get('candidate')
    if account['config'].get('driver')=='115 Cloud' and candidate:
        fid=candidate['id'];sha=sha or candidate['sha1'].lower()
    with db.tx() as c:
        fresh=c.execute('SELECT * FROM resources WHERE id=%s FOR UPDATE',(resource['id'],)).fetchone()
        if not fresh or fresh['path']!=resource['path'] or fresh['retired_at'] or fresh['size']!=resource['size'] or fresh['provider_hash']!=resource['provider_hash'] or fresh['mapping_version']!=resource['mapping_version']:
            raise Deferred('资源已被其他操作更新，重新核对',retry_after=60)
        duplicate=c.execute('SELECT * FROM resources WHERE connector_id=%s AND path=%s AND id<>%s FOR UPDATE',(account['id'],path,resource['id'])).fetchone()
        if duplicate:
            busy=c.execute("""SELECT 1 FROM jobs WHERE state NOT IN ('completed','cancelled','failed') AND context::text LIKE %s
                UNION ALL SELECT 1 FROM replica_tasks WHERE source_id=%s LIMIT 1""",('%'+str(duplicate['id'])+'%',duplicate['id'])).fetchone()
            if duplicate['emby_item_id'] or busy or not matches(resource,{'size':duplicate['size'],'id':duplicate['provider_file_id'],'sha1':duplicate['provider_hash']}):
                raise UpstreamError('新路径已有独立资源或任务，需人工归并',permanent=True)
            c.execute('DELETE FROM resources WHERE id=%s',(duplicate['id'],))
        updated=c.execute("""UPDATE resources SET path=%s,available=true,missing_since=NULL,provider_file_id=%s,provider_hash=%s,
            verified_at=now(),last_seen_at=now(),updated_at=now(),mapping_version=mapping_version+1,labels=labels||%s WHERE id=%s RETURNING *""",
            (path,fid or fresh['provider_file_id'],sha or fresh['provider_hash'],Jsonb({'path_repair':'restored','previous_path':resource['path']}),resource['id'])).fetchone()
        c.execute('DELETE FROM link_cache WHERE connector_id=%s',(account['id'],))
        context=task['context']|_observation(updated)|{'applied':True}
        _write_context(c,task,context)
        if (fresh['path']!=path or fresh['missing_since'] or not fresh['available']) and not updated['labels'].get('mapping_quarantine'):
            from . import subtitles
            subtitles.restored(c,updated['id'])
        db.audit('path_restored','按稳定文件编号或强散列定向恢复路径，保留原STRM和原生媒体身份',resource['id'],conn=c)
    task['context']=context
    task['_stored']=context.copy()
    return updated


def playback_repair(item_id,source_id,connector_id=None,*,connector_ids=()):
    """Try one missing source while the same authenticated play request waits."""
    from .play_deadline import budget,remaining,SlowResolution
    from .mirror_runtime import urgent
    try:
        seconds=min(7,(remaining() or 19)-3)
    except SlowResolution:
        return False
    if seconds<1.5:return False
    with db.tx() as c:
        allowed=[connector_id] if connector_id is not None else list(connector_ids) or None
        resource=c.execute("""SELECT r.* FROM resources r JOIN connectors a ON a.id=r.connector_id
          WHERE r.emby_item_id=%s AND (%s='' OR r.emby_source_id=%s)
          AND (%s::uuid[] IS NULL OR r.connector_id=ANY(%s::uuid[]))
          AND NOT r.available AND r.missing_since IS NOT NULL AND r.retired_at IS NULL
          AND (r.expires_at IS NULL OR r.expires_at>now()) AND (r.provider_hash<>'' OR r.provider_file_id<>'')
          AND a.enabled AND a.config->>'playback_enabled' IS DISTINCT FROM 'false'
          AND (a.circuit_until IS NULL OR a.circuit_until<=now())
          AND (r.labels->>'content_changed') IS DISTINCT FROM 'true'
          ORDER BY (r.labels->>'primary_source'='true') DESC NULLS LAST,r.missing_since DESC LIMIT 1""",
          (item_id,source_id,source_id,allowed,allowed)).fetchone()
        if not resource:return False
        enqueue(resource,c)
        task=c.execute("""UPDATE resource_repairs SET lease_until=now()+interval '3 minutes'
          WHERE resource_id=%s AND state='queued' AND (lease_until IS NULL OR lease_until<now())
          AND next_run<=now() AND NOT (context ? 'absence' OR context ? 'provider_deleted')
          AND coalesce((context->>'playback_attempt_at')::bigint,0)<extract(epoch FROM now())-60
          RETURNING *""",(resource['id'],)).fetchone()
        if not task:return False
        task['context'].pop('played_path_check',None)
        task['context']['playback_attempt_at']=int(time.time())
        c.execute('UPDATE resource_repairs SET context=%s WHERE resource_id=%s',(Jsonb(task['context']),resource['id']))
        task['_stored']=task['context'].copy()
    turn=urgent.set(True)
    try:
        with budget(seconds):
            account=next((account for account in db.connectors('openlist') if account['id']==resource['connector_id']),None)
            if not account:return False
            if account['config'].get('driver')=='115 Cloud':
                path=locate_native(task,resource,account,foreground=True)
                proof=task['context'].get('candidate')
                if not path or not proof:
                    # An exact-name query can miss renamed files. The worker
                    # may use a hash lookup and fuller proof before hiding it.
                    if not task['context'].get('provider_deleted'):
                        for key in ('candidate','lookup_complete','lookup_checked_at','target'):
                            task['context'].pop(key,None)
                        checkpoint(task)
                    return False
            else:
                with db.tx() as c:
                    candidates=c.execute("""SELECT path FROM resources WHERE connector_id=%s AND id<>%s
                        AND available AND retired_at IS NULL AND size=%s AND %s<>''
                        AND provider_hash=%s LIMIT 2""",
                        (account['id'],resource['id'],resource['size'],resource['provider_hash'],resource['provider_hash'])).fetchall()
                if len(candidates)!=1:return False
                path=candidates[0]['path']
                proof=OpenList(account).stat(path)
            if path==resource['path']:return False
            rebind(task,resource,account,path,proof)
            return True
    except (UpstreamError,httpx.TransportError,ValueError):
        return False
    finally:
        urgent.reset(turn)
        with db.tx() as c:
            c.execute('UPDATE resource_repairs SET lease_until=NULL WHERE resource_id=%s AND lease_until=%s',
                      (resource['id'],task['lease_until']))


def check_played_path(resource):
    """A native link may still play by file ID after the directory has changed."""
    if not resource.get('provider_file_id','').isdigit():
        return
    with db.tx() as c:
        key='native-path-check:'+str(resource['id'])
        admitted=c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,'repair',now()+interval '10 minutes')
          ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at WHERE operation_leases.expires_at<now()
          RETURNING key""",(key,)).fetchone()
        if not admitted:return
        context=Jsonb({'played_path_check':True,'observed_path':resource['path'],'observed_version':resource['mapping_version']})
        c.execute("""INSERT INTO resource_repairs(resource_id,context) VALUES(%s,%s)
          ON CONFLICT(resource_id) DO UPDATE SET state='queued',context=excluded.context,attempts=0,error='',next_run=now()
          WHERE resource_repairs.state='completed' AND (resource_repairs.lease_until IS NULL OR resource_repairs.lease_until<now())""",
          (resource['id'],context))


def check_played(task,resource,account):
    from .play_deadline import budget
    if not resource['available'] or task['context'].get('observed_version')!=resource['mapping_version']:
        return 'completed'
    if not resource['provider_file_id'].isdigit() or account['config'].get('driver')!='115 Cloud':
        return 'completed'
    with budget(6):
        try:path=locate_native(task,resource,account)
        except (UpstreamError,httpx.TransportError,ValueError):return 'completed'
        proof=task['context'].get('candidate')
        if path and path!=resource['path'] and proof:
            rebind(task,resource,account,path,proof)
        elif task['context'].get('provider_deleted'):
            task['context'].pop('played_path_check',None)
            checkpoint(task)
            raise Deferred('播放链接仍可用，空闲时复核原文件的删除状态',retry_after=10)
    return 'completed'


def _finish_absence(task,resource):
    # This checkpoint only resumes isolation/notification. The source must
    # already be missing, including for earlier versions and directory checks.
    ctx=task['context']
    if resource['available'] or not resource['missing_since'] or resource['retired_at']:
        return 'completed'
    if ctx.get('observed_last_seen_at') and ctx['observed_last_seen_at']!=resource['last_seen_at'].isoformat():
        return 'completed'
    if ctx.get('provider_deleted') and ctx.get('observed_version')==resource['mapping_version']:
        from . import primary_lifecycle
        primary_lifecycle.confirmed_missing(resource)
    hide_mapping(task,resource)
    return 'missing'


def _confirm_absence(task,resource):
    # Ordinary re-observations can change last_seen_at without changing the
    # mapping version. Commit the proof and the unavailable state together.
    with db.tx() as c:
        changed=c.execute("""UPDATE resources SET available=false,missing_since=coalesce(missing_since,now()),
            updated_at=now(),mapping_version=mapping_version+1,labels=labels||'{"path_repair":"missing"}'::jsonb
            WHERE id=%s AND path=%s AND mapping_version=%s AND last_seen_at IS NOT DISTINCT FROM %s
            AND retired_at IS NULL RETURNING *""",
            (resource['id'],resource['path'],resource['mapping_version'],resource['last_seen_at'])).fetchone()
        if changed:
            c.execute('DELETE FROM link_cache WHERE connector_id=%s',(resource['connector_id'],))
            context=task['context']|_observation(changed)|{'absence':True}
        else:
            # Never carry a cached recycle-bin result into the next attempt.
            context=_observation(resource)
        _write_context(c,task,context)
    task['context']=context
    task['_stored']=context.copy()
    if not changed:raise Deferred('资源已变更，稍后重新核对',retry_after=60)
    return _finish_absence(task,changed)


def _absent_from_listing(listing,path):
    if not isinstance(listing,dict) or type(listing.get('total')) is not int:return False
    entries=listing.get('content')
    if not isinstance(entries,list) or listing['total']!=len(entries):return False
    names=set()
    for entry in entries:
        name=entry.get('name') if isinstance(entry,dict) else None
        if not isinstance(name,str) or name in ('','.','..') or '/' in name or '\\' in name or name in names:
            return False
        names.add(name)
    return posixpath.basename(path) not in names


def perform(task,resource,account):
    ctx=task['context']
    if ctx.get('applied'):
        if (ctx.get('observed_path',resource['path'])==resource['path'] and
                ctx.get('observed_version',resource['mapping_version'])==resource['mapping_version']):
            restore_mapping(resource)
        return 'completed'
    if ctx.get('played_path_check'):
        if resource['available'] or not resource['missing_since']:
            return check_played(task,resource,account)
        ctx.pop('played_path_check',None)
        checkpoint(task)
        raise Deferred('等待空闲后复核已失效路径',retry_after=10)
    if ctx.get('observed_path',resource['path'])!=resource['path']:
        return 'completed'
    if ctx.get('absence'):return _finish_absence(task,resource)
    cloud=OpenList(account)
    native=account['config'].get('driver')=='115 Cloud'
    if native:target=locate_native(task,resource,account)
    else:
        # Other providers use our local index plus ONE known parent refresh;
        # no unsupported global provider search is implied.
        with db.tx() as c:
            copies=c.execute("SELECT path FROM resources WHERE connector_id=%s AND id<>%s AND size=%s AND provider_hash=%s AND %s<>'' AND available AND retired_at IS NULL LIMIT 2",(account['id'],resource['id'],resource['size'],resource['provider_hash'],resource['provider_hash'])).fetchall()
        target=copies[0]['path'] if len(copies)==1 else resource['path']
    path=target or resource['path']
    if native and ctx.get('provider_deleted'):return _confirm_absence(task,resource)
    listing=None
    if ctx.get('refreshed')!=path:
        try:listing=refresh_parent(task,cloud,path)
        except CloudObjectMissing:
            if target and (target!=resource['path'] or native and ctx.get('candidate')):raise
            checkpoint(task,refreshed=path,parent_missing=True)
            listing={'total':0,'content':[]}
    # OpenList may retain object metadata separately from directory listings.
    # A fresh complete absence snapshot wins over an old cached fs/get result.
    if _absent_from_listing(listing,path):info=None
    else:
        try:info=cloud.stat(path)
        except CloudObjectMissing:info=None
    if info and (target or matches(resource,info)):
        updated=rebind(task,resource,account,path,info)
        restore_mapping(updated)
        return 'completed'
    if info:raise UpstreamError('旧路径已被其他文件占用，请人工核对',permanent=True)
    # A failed/malformed/partial listing cannot prove absence. If a native
    # candidate exists its visibility is still pending; never hide on that race.
    if target and (native or target!=resource['path']):
        raise Deferred('已找到移动文件，等待目标目录缓存更新',retry_after=60)
    if listing is None:listing=refresh_parent(task,cloud,path)
    if not _absent_from_listing(listing,path):
        raise UpstreamError('目录快照不完整或仍有同名项，保留待人工定位',permanent=True)
    # A provider search without a total needs an independent exact-path check.
    if native and ctx.get('lookup_complete') is False and not ctx.get('stable_id_missing'):
        try:cloud.stat(path)
        except CloudObjectMissing:pass
        else:raise Deferred('目录列表与文件状态尚未一致，稍后复查',retry_after=60)
    return _confirm_absence(task,resource)


def _superseded(c,task):
    # An observation during Emby notification can enqueue a restore. The
    # previous worker must not finish or reschedule that replacement.
    current=c.execute('SELECT state,context FROM resource_repairs WHERE resource_id=%s FOR UPDATE',
                      (task['resource_id'],)).fetchone()
    if not current:return True
    if current['state']=='queued' and current['context']==task['_stored']:return False
    c.execute('UPDATE resource_repairs SET lease_until=NULL WHERE resource_id=%s',(task['resource_id'],))
    return True


def one(*,directory_only=False):
    from .background_budget import busy,playback_active
    from .task_priority import follow_active
    active=busy(memory_floor_mib=48,reclaim_clean_cache=True)
    with db.tx() as c:
        if directory_only and (active or playback_active(c) or follow_active(c)):return False
        task=c.execute("""SELECT * FROM resource_repairs WHERE state='queued' AND next_run<=now()
          AND (NOT %s OR context @> '{"directory_absent":true,"absence":true}')
          AND (lease_until IS NULL OR lease_until<now()) AND (NOT %s OR context @> '{"played_path_check":true}')
          ORDER BY (context @> '{"played_path_check":true}') DESC,next_run FOR UPDATE SKIP LOCKED LIMIT 1""",(directory_only,active)).fetchone()
        if not task:return False
        task['_stored']=task['context'].copy()
        c.execute("UPDATE resource_repairs SET lease_until=now()+interval '3 minutes' WHERE resource_id=%s",(task['resource_id'],))
        resource=c.execute("SELECT * FROM resources WHERE id=%s AND (retired_at IS NULL OR (%s AND labels?'superseded_path'))",
            (task['resource_id'],task['context'].get('superseded') is True)).fetchone()
    stop=threading.Event()
    def heartbeat():
        while not stop.wait(25):
            try:
                with db.tx() as c:c.execute("UPDATE resource_repairs SET lease_until=now()+interval '3 minutes' WHERE resource_id=%s AND state='queued'",(task['resource_id'],))
            except Exception:pass
    keeper=threading.Thread(target=heartbeat,daemon=True);keeper.start()
    try:
        if not resource:state='completed'
        elif task['context'].get('superseded'):
            from .source_replacement import withdraw
            withdraw(resource)
            state='completed'
        else:
            account=next((x for x in db.connectors('openlist') if x['id']==resource['connector_id']),None)
            if not account:raise Deferred('目标账号未启用，等待恢复',retry_after=600)
            from .task_priority import operation
            with operation(not task['context'].get('played_path_check')):state=perform(task,resource,account)
        with db.tx() as c:
            if _superseded(c,task):return True
            c.execute("UPDATE resource_repairs SET state=%s,error='',lease_until=NULL,updated_at=now() WHERE resource_id=%s",(state,task['resource_id']))
            if state=='missing':db.audit('path_missing_hidden','原路径已确认缺失，已撤下无健康副本的STRM；保留可恢复资料，不删除网盘文件',task['resource_id'],conn=c)
    except Exception as error:
        deferred=isinstance(error,Deferred);attempt=task['attempts']+(not deferred)
        delay=max(10,getattr(error,'retry_after',0),0 if deferred else min(21600,60*2**min(attempt,8)))
        state='review' if getattr(error,'permanent',False) or attempt>=8 else 'queued'
        with db.tx() as c:
            if _superseded(c,task):return True
            c.execute('UPDATE resource_repairs SET state=%s,error=%s,attempts=%s,lease_until=NULL,next_run=now()+%s*interval \'1 second\',updated_at=now() WHERE resource_id=%s',(state,redacted_error(error),attempt,delay,task['resource_id']))
            if state=='review':db.audit('path_repair_review',redacted_error(error),task['resource_id'],conn=c)
    finally:
        stop.set();keeper.join(timeout=1)
    return True
