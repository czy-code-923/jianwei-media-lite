"""Move one remote file, with a durable intent and late mapping commit."""
import posixpath

from psycopg.types.json import Jsonb

from . import db
from .adapters import Deferred, OpenList, UpstreamError
from .path_repair import matches, enqueue
from .reconcile import fingerprint
from .security import cloud_path


def stat_or_missing(cloud, path):
    try:
        return cloud.stat(path)
    except UpstreamError as error:
        if error.status != 404:
            raise
        return None


def move(rid, account, directory, *, create_directory=False, allow_alternate=False):
    from .libraries import ensure_directory
    root = account['config']['root']
    directory = cloud_path(directory, root)
    cloud = OpenList(account)
    with db.tx() as claim:
        if not claim.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,45)) AS acquired', (str(rid),)).fetchone()['acquired']:
            raise Deferred('同一文件正在移动，请稍后重试', retry_after=30)
        resource = claim.execute('SELECT * FROM resources WHERE id=%s AND connector_id=%s AND retired_at IS NULL', (rid, account['id'])).fetchone()
        if not resource:
            raise UpstreamError('资源已移除或不属于该网盘', permanent=True)
        if resource['emby_item_id'] and claim.execute('SELECT 1 FROM playback_leases WHERE item_id=%s AND expires_at>now() LIMIT 1', (resource['emby_item_id'],)).fetchone():
            raise Deferred('文件仍在播放，稍后再移动', retry_after=90)
        if claim.execute("SELECT 1 FROM replica_tasks WHERE source_id=%s AND state NOT IN ('completed','expired','failed') LIMIT 1", (rid,)).fetchone():
            raise Deferred('文件仍在生成副本，稍后再移动', retry_after=90)
        old = cloud_path(resource['path'], root)
        target = directory.rstrip('/') + '/' + posixpath.basename(old)
        if old == target:
            return old
        intent = resource['labels'].get('relocation') or {}
        if intent:
            target = cloud_path(intent['target'], root)
            allowed_parent = {directory, directory.rstrip('/')+'/版本-'+str(rid)[:8]}
            if intent.get('old') != old or posixpath.dirname(target) not in allowed_parent or posixpath.basename(old) != posixpath.basename(target):
                raise UpstreamError('已有不同的移动意图，须先核对原目标', permanent=True)
        if create_directory:
            ensure_directory(cloud, directory)
        elif not cloud.stat(directory).get('is_dir'):
            raise UpstreamError('请选择同一网盘内已存在的目标目录', permanent=True)
        target_info = stat_or_missing(cloud, target)
        if target_info and not intent and allow_alternate:
            directory = directory.rstrip('/')+'/版本-'+str(rid)[:8]
            ensure_directory(cloud, directory)
            target = directory+'/'+posixpath.basename(old)
            target_info = stat_or_missing(cloud, target)
        current = stat_or_missing(cloud, old)
        known = bool(resource['provider_file_id'] or resource['provider_hash'])
        if target_info:
            if not intent or current or not (intent.get('acknowledged') or known and matches(resource,target_info)):
                raise UpstreamError('目标已存在，无法证明是原文件，保留原映射', permanent=True)
        else:
            if not current or current.get('is_dir') or int(current.get('size',-1)) != resource['size'] or known and not matches(resource,current):
                raise UpstreamError('原文件缺失或身份发生变化，未移动', permanent=True)
            fid, sha = fingerprint(current)
            resource = resource | {'provider_file_id':fid or resource['provider_file_id'], 'provider_hash':sha or resource['provider_hash']}
            with db.tx() as receipt:
                saved=receipt.execute("UPDATE resources SET labels=labels||%s,provider_file_id=%s,provider_hash=%s WHERE id=%s AND path=%s AND mapping_version=%s AND retired_at IS NULL RETURNING id",
                                      (Jsonb({'relocation':{'old':old,'target':target}}),resource['provider_file_id'],resource['provider_hash'],rid,old,resource['mapping_version'])).fetchone()
                if not saved:raise Deferred('资源映射已变化，重新核对后再试',retry_after=30)
            cloud.call('move', {'src_dir':posixpath.dirname(old),'dst_dir':posixpath.dirname(target),'names':[posixpath.basename(old)]})
            with db.tx() as receipt:
                receipt.execute("UPDATE resources SET labels=jsonb_set(labels,'{relocation,acknowledged}','true') WHERE id=%s AND labels->'relocation'->>'target'=%s", (rid,target))
            target_info = stat_or_missing(cloud,target)
            if stat_or_missing(cloud,old):
                raise Deferred('网盘尚未确认原路径已移除，保留原映射', retry_after=30)
        if not target_info or target_info.get('is_dir') or int(target_info.get('size',-1))!=resource['size']:
            raise Deferred('网盘尚未确认目标文件完整，保留原映射',retry_after=30)
        fid,sha=fingerprint(target_info)
        if resource['provider_hash'] and sha and sha!=resource['provider_hash']:
            raise UpstreamError('目标文件强散列不符，保留原映射',permanent=True)
        if claim.execute('SELECT 1 FROM resources WHERE connector_id=%s AND path=%s AND id<>%s', (account['id'],target,rid)).fetchone():
            raise UpstreamError('目标路径已关联另一条资源，请核对后合并',permanent=True)
        updated=claim.execute("""UPDATE resources SET path=%s,labels=(labels-'relocation')||%s,provider_file_id=%s,provider_hash=%s,
                              available=true,missing_since=NULL,verified_at=now(),mapping_version=mapping_version+1
                              WHERE id=%s AND path=%s AND mapping_version=%s AND retired_at IS NULL RETURNING labels""",
                              (target,Jsonb({'previous_path':old}),fid or resource['provider_file_id'],sha or resource['provider_hash'],rid,old,resource['mapping_version'])).fetchone()
        if not updated:raise Deferred('资源映射已变化，重新核对后再试',retry_after=30)
        # The cache key includes resource id and mapping_version. The bump
        # above invalidates this path without disturbing other viewers.
        if updated['labels'].get('mapping_quarantine') and enqueue({'id':rid},conn=claim,cooldown=0):
            claim.execute("UPDATE resource_repairs SET context=context||'{\"applied\":true}'::jsonb WHERE resource_id=%s",(rid,))
        db.audit('resource_move','已核对网盘新位置，保留原 Emby 媒体与版本编号',rid,conn=claim)
        return target
