"""Repair native item references after a library reclassification, by identity/path."""
import re
import time
from pathlib import PurePosixPath
from . import config,db,disc,emby_streams
from .adapters import adapter


def native_path(path):
    """Recognise the configured library mount and its original /data location."""
    path=PurePosixPath(str(path).replace('\\','/'))
    if '..' in path.parts:return ''
    for root in (PurePosixPath(config.ROOT.as_posix())/'library',PurePosixPath('/data/library')):
        if path!=root and path.is_relative_to(root):
            return str(PurePosixPath('/media/jianwei')/path.relative_to(root))
    return ''


def repair(resource,emby):
    labels=resource['labels']
    path=labels.get('library_path')
    local=native_path(path)
    if not local or not resource['emby_item_id'] or not resource['available'] or resource['retired_at']:return False
    if labels.keys() & {'invalid_media','content_changed','library_detached'}:return False
    current=emby.api('GET','/Items',params={'Ids':resource['emby_item_id'],'Fields':'Path,MediaSources','Limit':1}).json().get('Items',[])
    if current and (len(current)!=1 or str(current[0].get('Id'))!=resource['emby_item_id']):return False
    if current and (not current[0].get('MediaSources') or any(s.get('Id')==resource['emby_source_id'] for s in current[0]['MediaSources'])):return False
    found=current or emby.find(resource['identity'])
    exact=[x for x in found if local==x.get('Path') or any(s.get('Path')==local for s in x.get('MediaSources') or [])]
    if len(exact)!=1:return False
    item=exact[0]
    source=emby_streams.mapped_source(item.get('MediaSources') or [],local,resource,repair=True)
    if not source or not item.get('Id') or not source.get('Id'):return False
    target=(str(item['Id']),str(source['Id']))
    previous=(resource['emby_item_id'],resource['emby_source_id'])
    if target==previous or not all(re.fullmatch(emby_streams.ITEM,k) for k in target):return False
    view=disc.projection(resource)
    if source.get('Size') and source['Size']!=(view['length'] if view else resource['size']):return False
    anchor=str(labels.get('strm_anchor') or labels.get('replica_of') or resource['id'])
    with db.tx() as c:
        # The native read can overlap a relocation or replacement. Update only
        # its original generation, then its explicitly linked, verified copies.
        changed=c.execute("""UPDATE resources SET emby_item_id=%s,emby_source_id=%s,mapping_version=mapping_version+1
            WHERE id=%s AND mapping_version=%s AND emby_item_id=%s AND emby_source_id=%s
            AND available AND retired_at IS NULL AND labels->>'library_path'=%s
            AND coalesce(labels->>'strm_anchor',labels->>'replica_of',id::text)=%s
            AND NOT labels ?| array['invalid_media','content_changed','library_detached']
            RETURNING asset_key,size,provider_hash,verified_at""",
            (*target,resource['id'],resource['mapping_version'],*previous,path,anchor)).fetchone()
        if not changed:return False
        if changed['verified_at'] and re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}',changed['provider_hash'] or ''):
            c.execute("""UPDATE resources SET emby_item_id=%s,emby_source_id=%s,mapping_version=mapping_version+1
                WHERE id<>%s AND emby_item_id=%s AND emby_source_id=%s AND available AND retired_at IS NULL
                AND verified_at IS NOT NULL AND asset_key=%s AND size=%s AND provider_hash=%s
                AND labels->>'library_path'=%s AND coalesce(labels->>'strm_anchor',labels->>'replica_of',id::text)=%s
                AND NOT labels ?| array['invalid_media','content_changed','library_detached']""",
                (*target,resource['id'],*previous,changed['asset_key'],changed['size'],changed['provider_hash'],path,anchor))
        # Link cache keys already contain the resource and its mapping version.
        db.audit('mapping_repaired','媒体库调整后，已按资料身份、季集和保存路径重新关联原生媒体及等价副本',resource['id'],conn=c)
    return True

def one():
    rows=db.connectors('emby')
    if not rows:return False
    checks=db.setting('mapping_checks',{})
    with db.tx() as c:
        candidates=c.execute("SELECT id FROM resources WHERE available AND retired_at IS NULL AND emby_item_id<>'' AND identity ? 'media_id' ORDER BY updated_at,id LIMIT 1000").fetchall()
        rid=next((r['id'] for r in candidates if time.time()-checks.get(str(r['id']),0)>600),None)
        if not rid:return False
        resource=c.execute("SELECT * FROM resources WHERE id=%s AND available AND retired_at IS NULL AND emby_item_id<>'' AND identity ? 'media_id'",(rid,)).fetchone()
    if not resource:return False
    repair(resource,adapter(rows[0]));checks[str(resource['id'])]=int(time.time());db.save_setting('mapping_checks',checks)
    return True
