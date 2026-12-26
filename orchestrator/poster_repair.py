"""Repair provider-backed movie portraits that previously fell back to placeholders."""
import hashlib
import json
import time
import uuid
from pathlib import Path

from . import storage_meter
from . import artwork, artwork_quality, background_budget, config, db, media
from .adapters import Emby, UpstreamError, Deferred
from .security import digest, local_path

FALLBACK_LANDSCAPES={None,'placeholder','poster_fallback','local_art_fallback','first_frame'}

def fingerprint(path):
    if not path.is_file():return ''
    with path.open('rb') as image:return hashlib.file_digest(image,'sha256').hexdigest()


def repair_movie(resource,*,client=None):
    identity=resource['identity']
    if identity.get('media_type')!='movie' or not media.valid_identity(identity):return False
    directory=config.ROOT/'metadata'/digest(media.asset_key(identity))
    manifest=directory/'artwork.json';metadata=directory/'metadata.json';poster=directory/'poster.jpg'
    if not manifest.is_file() or not metadata.is_file() or not poster.is_file():return False
    with media.metadata_guard(identity):
        saved=json.loads(manifest.read_text());old=saved.get('poster',{})
        if old.get('source') not in ('local_frame_or_placeholder','frame_poster') and not old.get('aspect_adjusted'):return False
        if old.get('lookup_at',0)>time.time()-7*86400 and old.get('source')=='frame_poster':return False
        data=json.loads(metadata.read_text())
        if str(data.get('id'))!=str(identity['media_id']):return False
        profile=artwork_quality.selected()
        variant=artwork_quality.PROFILES[profile]['poster'] if profile!='compact' else None
        urls=artwork.provider_images(data,'poster',profile)
        frame=directory/'backdrop.jpg'
        from_frame=(saved.get('backdrop',{}).get('source')=='first_frame'
                    and old.get('source')=='local_frame_or_placeholder' and artwork.valid_shape(frame,False))
        if not urls and old.get('lookup_at',0)<time.time()-7*86400:
            urls=artwork.provider_images(artwork.movie_image_metadata(identity,data),'poster',profile)
            if not urls:
                saved['poster']=old|{'lookup_at':int(time.time())}
                media.atomic_write(manifest,json.dumps(saved,ensure_ascii=False).encode())
        if not urls and not from_frame:return False
        rows=db.connectors('emby')
        if not rows:return False
        emby=client or Emby(rows[0]);root=config.ROOT/'library'
        old_hash=fingerprint(poster)
        candidate=directory/('.poster-repair-'+uuid.uuid4().hex+'.jpg')
        try:
            for url in urls:
                if artwork.fetch_portrait(url,candidate,replace=True,variant=variant):break
            else:
                if not from_frame or not artwork.frame_poster(frame,candidate,data.get('_title') or data.get('title') or '影片'):return False
                url=None
            new_hash=fingerprint(candidate)
            with db.tx() as c:
                resources=c.execute("""SELECT * FROM resources WHERE asset_key=%s AND available AND retired_at IS NULL
                   AND verified_at IS NOT NULL AND emby_item_id<>'' ORDER BY id""",(resource['asset_key'],)).fetchall()
            prepared=[]
            for row in resources:
                if background_budget.playback_active():raise Deferred('播放优先，暂缓封面修复',retry_after=60)
                mapping=row['labels'].get('library_path')
                if not mapping:continue
                target=local_path(mapping,[root])
                if target.suffix.lower() not in media.VIDEO|{'.strm'}:continue
                item_id=str(row['emby_item_id'])
                items=emby.api('GET','/Items',params={'Ids':item_id,'Fields':'ProviderIds,ImageTags','Limit':1}).json().get('Items',[])
                if len(items)!=1 or not same_movie(items[0],identity):continue
                infos=emby.api('GET',f'/Items/{item_id}/Images').json()
                native=next((img for img in infos if img.get('ImageType')=='Primary'),{})
                native_path=str(native.get('Path',''))
                if not native_path.startswith('/media/jianwei/'):continue
                owned=local_path(root/native_path.removeprefix('/media/jianwei/'),[root],exists=False)
                if not owned.is_relative_to(target.parent) or fingerprint(owned) not in (old_hash,new_hash):continue
                # Keep custom image files intact. Replace only the fallback shared
                # by the current managed item and its own portrait filenames.
                prepared.append((row,target,owned,item_id))
            if not prepared:return False
            changed=False
            for row,target,owned,item_id in prepared:
                if background_budget.playback_active():raise Deferred('播放优先，暂缓封面修复',retry_after=60)
                with db.tx() as c:
                    fresh=c.execute('SELECT asset_key,emby_item_id,retired_at FROM resources WHERE id=%s',(row['id'],)).fetchone()
                if not fresh or fresh['retired_at'] or fresh['asset_key']!=resource['asset_key'] or str(fresh['emby_item_id'])!=item_id:continue
                for path in {owned,target.with_name(target.stem+'-poster.jpg'),target.parent/'poster.jpg'}:
                    if fingerprint(path) in (old_hash,new_hash):artwork.link_image(candidate,path)
                artwork.sync_item(emby,item_id,{'Primary':candidate},force=True)
                artwork.require_primary(emby,item_id,portrait=True)
                changed=True
            if not changed:return False
            artwork.link_image(candidate,poster)
            saved['poster']={'source':data.get('_provider',identity['source']) if url else 'frame_poster',
                             'url':url,'profile':profile,'sha':new_hash,'replaced_sha':old_hash,'lookup_at':int(time.time())}
            media.atomic_write(manifest,json.dumps(saved,ensure_ascii=False,indent=2).encode())
            db.audit('poster_repair','已用真实资料源竖版封面替换旧备用图' if url else '已用同一影片画面制作本地封面',resource['id'])
            return True
        finally:storage_meter.unlink(candidate,missing_ok=True)


def same_movie(item,identity):
    return (item.get('Type') in (None,'Movie')
            and any(key.casefold()==identity['source'] and str(value)==str(identity['media_id'])
                    for key,value in (item.get('ProviderIds') or {}).items()))


def repair_landscape(resource,emby,item,*,recheck=False):
    """Repair a verified movie's two wide-image roles from one managed file."""
    identity=resource['identity']
    if not same_movie(item,identity) or background_budget.playback_active():return False
    directory=config.ROOT/'metadata'/digest(media.asset_key(identity))
    metadata=directory/'metadata.json';manifest=directory/'artwork.json'
    if not metadata.is_file():return False
    with media.metadata_guard(identity):
        data=json.loads(metadata.read_text());saved=json.loads(manifest.read_text()) if manifest.is_file() else {}
        if str(data.get('id'))!=str(identity['media_id']):return False
        image=directory/'backdrop.jpg'
        profile=artwork_quality.selected()
        variant=artwork_quality.PROFILES[profile]['backdrop'] if profile!='compact' else None
        prior=saved.get('backdrop',{})
        now=int(time.time())
        old_hash=fingerprint(image)
        fallback=prior.get('source') in FALLBACK_LANDSCAPES
        check=bool(fallback and (recheck or now-prior.get('lookup_at',0)>7*86400))
        seek_frame=(fallback and prior.get('source') not in ('first_frame','local_art_fallback') and
                    (recheck or now>=prior.get('frame_retry_at',0)) and db.setting('artwork_policy',{}).get('frame_fallback',True))
        if not check and not seek_frame and item.get('ImageTags',{}).get('Thumb') and item.get('BackdropImageTags'):return False
        candidate=directory/('.landscape-repair-'+uuid.uuid4().hex+'.jpg')
        try:
            proof=prior.copy()
            if check or not artwork.valid_shape(image,False):
                urls=artwork.landscape_urls(data,profile)
                url=next((url for url in urls
                          if artwork.fetch_shaped(url,candidate,portrait=False,replace=True,variant=variant)),None)
                if not url:
                    enriched=artwork.movie_image_metadata(identity,data)
                    url=next((url for url in artwork.landscape_urls(enriched,profile) if url not in urls
                              and artwork.fetch_shaped(url,candidate,portrait=False,replace=True,variant=variant)),None)
                if url:
                    source='tmdb' if url.startswith('https://image.tmdb.org/') else data.get('_provider',identity['source'])
                    proof={'source':source,'url':url,'profile':profile}
                proof['lookup_at']=now
            if seek_frame and not candidate.is_file():
                entry=resource if resource.get('connector_id') else {'path':resource['labels'].get('library_path','')}
                try:found=artwork.first_frame(entry,candidate,defer_if_busy=True)
                except Deferred as error:proof['frame_retry_at']=now+max(900,error.retry_after)
                else:
                    if found:proof={'source':'first_frame','profile':profile,'lookup_at':now}
                    else:proof['frame_retry_at']=now+86400
            if not candidate.is_file() and not artwork.valid_shape(image,False):
                poster=directory/'poster.jpg'
                if not artwork.valid_shape(poster,True):return False
                artwork.landscape(None,candidate,data.get('_title','媒体'),placeholder=True)
                proof|={'source':'placeholder','lookup_at':now}
            replacement=candidate if candidate.is_file() else image
            new_hash=fingerprint(replacement)
            with db.tx() as conn:
                rows=conn.execute("""SELECT DISTINCT ON (emby_item_id) id,emby_item_id,labels FROM resources
                    WHERE asset_key=%s AND available AND retired_at IS NULL AND verified_at IS NOT NULL AND emby_item_id<>''
                    ORDER BY emby_item_id,id""",(resource['asset_key'],)).fetchall()
            root=config.ROOT/'library';checked=0;changed=False
            for row in rows:
                if background_budget.playback_active():raise Deferred('播放优先，暂缓封面修复',retry_after=60)
                mapping=row['labels'].get('library_path')
                if not mapping:continue
                target=local_path(mapping,[root])
                native_id=str(row['emby_item_id'])
                matches=([item] if native_id==str(item['Id']) else
                         emby.api('GET','/Items',params={'Ids':native_id,'Fields':'ProviderIds,ImageTags,Path,MediaSources','Limit':1}).json().get('Items',[]))
                if len(matches)!=1 or not same_movie(matches[0],identity):continue
                from .artwork_refresh import confirmed_item, native_role
                if not confirmed_item(emby,native_id,target,'Movie'):continue
                roles={'Thumb':target.with_name(target.stem+artwork.MOVIE_ART_SUFFIXES['Thumb']),
                       'Backdrop':artwork.movie_backdrop_path(target,identity)}
                active=emby.api('GET',f'/Items/{native_id}/Images').json()
                for role,sidecar in roles.items():
                    if not sidecar:continue
                    current=next((record for record in active if record['ImageType']==role and not record.get('ImageIndex')),None)
                    if not current and role=='Backdrop' and proof.get('source') in (None,'placeholder','poster_fallback'):
                        continue
                    sidecar_hash=fingerprint(sidecar)
                    if sidecar_hash and sidecar_hash not in (old_hash,new_hash):continue
                    if sidecar_hash!=new_hash:artwork.link_image(replacement,sidecar);changed=True
                    if not current:
                        emby.api('POST',f'/Items/{native_id}/Refresh',params={'Recursive':'false','MetadataRefreshMode':'Default',
                                 'ImageRefreshMode':'Default','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
                    synced=native_role(emby,native_id,role,sidecar,[sidecar],{old_hash,new_hash}-{''})
                    if synced is None:continue
                    artwork.require_landscape(emby,native_id,role)
                    checked+=1
                    changed=bool(synced) or changed
            if not checked:return False
            if replacement==candidate:
                artwork.link_image(replacement,image)
                proof.update(replaced_sha=old_hash,sha=new_hash)
            if proof!=prior:
                saved['backdrop']=proof
                media.atomic_write(manifest,json.dumps(saved,ensure_ascii=False,indent=2).encode())
            if old_hash and old_hash!=new_hash:
                from .artwork_refresh import drop_replaced_cache
                drop_replaced_cache(prior,'backdrop',old_hash)
            if changed:db.audit('poster_repair','已核验并补齐电影横版封面',resource['id'])
            return changed
        finally:storage_meter.unlink(candidate,missing_ok=True)


def one():
    from .automation import settings
    if not settings()['media_artwork'] or background_budget.busy(memory_floor_mib=64,reclaim_clean_cache=True):return False
    state=db.setting('poster_repair_scan',{})
    if state.get('resume_after',0)>time.time():return False
    with db.tx() as c:
        rows=c.execute("""SELECT DISTINCT ON (asset_key) * FROM resources WHERE available AND retired_at IS NULL
           AND verified_at IS NOT NULL AND emby_item_id<>'' AND identity->>'media_type'='movie'
           AND asset_key>%s ORDER BY asset_key,id LIMIT 24""",(state.get('cursor',''),)).fetchall()
    accounts=db.connectors('emby')
    if not accounts:return False
    from .artwork_refresh import RefreshClient
    emby=RefreshClient(Emby(accounts[0]));native={}
    if rows:
        ids=list(dict.fromkeys(str(row['emby_item_id']) for row in rows))
        items=emby.api('GET','/Items',params={'Ids':','.join(ids),'Fields':'ProviderIds,ImageTags','Limit':len(ids)}).json().get('Items',[])
        native={str(item['Id']):item for item in items}
    for row in rows:
        if background_budget.playback_active():return False
        item=native.get(str(row['emby_item_id']))
        has_wide=bool(item and item.get('ImageTags',{}).get('Thumb') and item.get('BackdropImageTags'))
        try:
            changed=repair_landscape(row,emby,item) if item else False
            changed=repair_movie(row,client=emby) or changed
        except Deferred:return False
        except (OSError,ValueError,UpstreamError):changed=False
        db.save_setting('poster_repair_scan',{'cursor':row['asset_key']})
        if changed or item and not has_wide:return changed
    if len(rows)<24:db.save_setting('poster_repair_scan',{'cursor':'','resume_after':int(time.time())+21600})
    return False
