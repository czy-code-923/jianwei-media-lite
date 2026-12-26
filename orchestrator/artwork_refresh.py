"""Apply artwork quality to existing mapped items without scanning the library."""

import json
import threading
import time
import uuid
from pathlib import Path

from psycopg.types.json import Jsonb

from . import storage_meter
from . import artwork, artwork_quality, background_budget, config, db, media
from .adapters import Deferred, Emby, UpstreamError
from .poster_repair import fingerprint
from .security import GuardError, digest, local_path

WORKSET = """available AND retired_at IS NULL AND verified_at IS NOT NULL AND emby_item_id<>''
    AND NOT labels?'invalid_media' AND identity->>'media_type' IN ('movie','tv')"""
wake=threading.Event()


def configure(profile, refresh, compress_existing=False):
    with db.tx() as c:
        c.execute("SELECT pg_advisory_xact_lock(67922248)")
        existing=c.execute("SELECT value FROM settings WHERE key='artwork_refresh'").fetchone()
        prior=existing['value'] if existing else {}
        previous=c.execute("SELECT value FROM settings WHERE key='artwork_quality'").fetchone()
        current=(previous or {}).get('value',{}).get('profile','compact')
        baseline=artwork_quality.effective_sizes(current,prior)
        same_run=prior.get('profile')==profile and prior.get('compress_existing',False)==compress_existing
        if refresh and prior.get('status')=='running' and same_run:
            return {'message':'现有图片更新正在进行'}
        c.execute("INSERT INTO settings(key,value) VALUES('artwork_quality',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",
                  (Jsonb({'profile':profile}),))
        if refresh and prior.get('status')=='paused' and same_run:
            state=prior|{'status':'running','retry_at':0,'last_error':''}
        elif refresh:
            # Put a recently ingested, real title at the front, then resume
            # the keyset walk. The same asset is visited only once.
            first=c.execute(f"SELECT asset_key FROM resources WHERE {WORKSET} ORDER BY verified_at DESC LIMIT 1").fetchone()
            count=c.execute(f"SELECT count(DISTINCT asset_key) AS n FROM resources WHERE {WORKSET}").fetchone()['n']
            state={'id':uuid.uuid4().hex,'status':'running','profile':profile,'compress_existing':compress_existing,
                   'cursor':'','checked':0,'baseline':baseline,
                   'updated':0,'kept':0,'errors':0,'total':count,'first':first['asset_key'] if first else ''}
        else:
            state=prior|{'status':'paused'} if prior.get('status')=='running' else prior
        if state:
            c.execute("INSERT INTO settings(key,value) VALUES('artwork_refresh',%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",
                      (Jsonb(state),))
        db.audit('artwork_quality','已保存图片档次及现有媒体更新范围',conn=c)
    wake.set()
    return {'message':'已排队分批更新现有图片' if refresh else '图片档次已保存'}


def update_state(state, **changes):
    with db.tx() as c:
        c.execute("""UPDATE settings SET value=value||%s,updated_at=now() WHERE key='artwork_refresh'
            AND value->>'id'=%s AND value->>'status'='running'""",(Jsonb(changes),state['id']))


def confirm_idle():
    if background_budget.playback_active():
        raise Deferred('播放优先，图片更新暂缓',retry_after=20)


def metadata_dir(identity):
    return config.ROOT/'metadata'/digest(media.asset_key(identity))


def read_object(path):
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


class RefreshClient:
    """Keep item reads local to a single asset and yield to foreground calls."""
    def __init__(self,client):
        self.client=client
        self.reads={}

    def api(self,method,path,**kwargs):
        confirm_idle()
        key=(path,json.dumps(kwargs.get('params'),sort_keys=True))
        if method=='GET' and key in self.reads:return self.reads[key]
        if method!='GET':self.reads.clear()
        for attempt in range(3):
            try:
                response=self.client.api(method,path,**kwargs)
                if method=='GET' and len(self.reads)<12:self.reads[key]=response
                return response
            except Deferred as error:
                # Only local slot contention before a request is sent.
                if attempt==2 or error.safe_message not in ('账号并发已满','账号限速队列繁忙','手动订阅或路径核对优先，自动化任务稍后继续'):raise
                time.sleep(.35*(attempt+1))
                confirm_idle()


def confirmed_item(emby,item_id,local,media_type):
    base=config.ROOT/'library'
    native='/media/jianwei/'+local.relative_to(base).as_posix()
    items=emby.api('GET','/Items',params={'Ids':str(item_id),'Fields':'Path,MediaSources,ProviderIds',
        'Limit':1}).json().get('Items',[])
    if len(items)!=1 or str(items[0]['Id'])!=str(item_id) or items[0].get('Type')!=media_type:
        return {}
    paths={items[0].get('Path')}|{entry.get('Path') for entry in items[0].get('MediaSources') or []}
    return items[0] if native in paths else {}


def native_role(emby,item_id,role,source,aliases,known):
    """Sync only matched sidecars or native copies already owned by Lite."""
    confirm_idle()
    root=config.ROOT/'library'
    hash_new=fingerprint(source)
    hashes=known|{hash_new}
    infos=emby.api('GET',f'/Items/{item_id}/Images').json()
    current=next((row for row in infos if row.get('ImageType')==role and
                  (role!='Backdrop' or int(row.get('ImageIndex') or 0)==0)),None)
    native_file=False
    item=None
    if current:
        path=current.get('Path') or ''
        if path.startswith('/media/jianwei/'):
            native=local_path(root/path.removeprefix('/media/jianwei/'),[root],exists=False)
            if native not in aliases or (native.is_file() and fingerprint(native) not in hashes):
                return None
            native_file=True
        else:
            # Preserve manually assigned images. A saved sync receipt is tied
            # to the currently exposed Emby tag, not only the item ID.
            receipt=db.setting('artwork_sync:'+str(item_id),{})
            items=emby.api('GET','/Items',params={'Ids':str(item_id),'Fields':'ImageTags','Limit':1}).json().get('Items',[])
            if len(items)!=1:return None
            item=items[0]
            tags=items[0].get('BackdropImageTags') or []
            tag=tags[0] if role=='Backdrop' and tags else items[0].get('ImageTags',{}).get(role)
            if not tag or receipt.get(role+':tag')!=tag:return None
    if not native_file:
        from .lite_storage import admit,BUDGET_WAIT
        if not admit(source.stat().st_size):raise Deferred(BUDGET_WAIT,retry_after=600)
    return bool(artwork.sync_item(emby,item_id,{role:source},force=True,infos=infos,item=item))


def drop_replaced_cache(prior,role,checksum):
    """Release a superseded cache inode only after all its live aliases move."""
    if not prior.get('url') or not checksum or prior.get('compressed'):return
    profile=prior.get('cache_profile',prior.get('profile','compact'))
    spec=artwork_quality.PROFILES.get(profile,{})
    variant=spec.get(role) if profile!='compact' else None
    try:
        path=artwork.cache_path(prior['url'],variant)
        before=path.lstat()
        if path.is_symlink() or not path.is_file() or before.st_nlink!=1 or fingerprint(path)!=checksum:return
        after=path.lstat()
        if (before.st_dev,before.st_ino,before.st_mtime_ns)==(after.st_dev,after.st_ino,after.st_mtime_ns) and after.st_nlink==1:
            storage_meter.unlink(path)
    except (FileNotFoundError,GuardError):
        return


def compress_owned_image(source,candidate,role,profile,prior):
    """Compress only an already provider-managed image, without fetching it again."""
    from PIL import Image
    if not prior.get('url') or not source.is_file() or not artwork.valid_shape(source,role=='poster'):return {}
    if prior.get('sha') and fingerprint(source)!=prior['sha']:return {}
    limit=artwork_quality.PROFILES[profile][role]
    old=source.stat().st_size
    if old>8*1024**2:return {}
    with Image.open(source) as image:
        if image.width<=limit.width and image.height<=limit.height and old<=limit.kib*1024:return {}
    encoded=artwork.jpeg(source.read_bytes(),limit)
    if len(encoded)>=old:
        # An explicit downsize must still respect the pixel ceiling even when
        # the old JPEG was unusually easy to compress.
        with Image.open(source) as image:
            if image.width<=limit.width and image.height<=limit.height:return {}
    media.atomic_write(candidate,encoded)
    return prior|{'profile':profile,'compressed':True}


def lift(emby,profile,source,role,receipt_key,meta,presentations,title,*,compress_existing=False):
    """Upgrade one owned image atomically, then reattach its known aliases."""
    confirm_idle()
    manifest=source.with_name('artwork.json')
    saved=read_object(manifest)
    prior=saved.get(receipt_key,{})
    old_hash=fingerprint(source)
    if old_hash and prior.get('sha') and old_hash!=prior['sha']:return False
    if not old_hash and not artwork.provider_images(meta,role,profile):
        return False
    candidate=source.with_name('.'+source.stem+'-'+uuid.uuid4().hex+'.quality.jpg')
    provider=meta.get('_provider','tmdb')
    try:
        if old_hash:artwork.link_image(source,candidate)
        result=compress_owned_image(source,candidate,role,profile,prior) if compress_existing else {}
        if not result:result=artwork.provider_image(meta,role,profile,candidate,prior,report_failure=True)
        if not result and prior.get('source')=='poster_fallback' and role=='backdrop':
            # Do not reuse the poster as the background when the provider has
            # no wide artwork. Use a lightweight, separate placeholder.
            artwork.landscape(None,candidate,title,placeholder=True)
            result={'source':'placeholder','profile':profile}
        if not result and role=='poster' and prior.get('source')=='local_frame_or_placeholder' and not prior.get('distinct_placeholder'):
            artwork.placeholder_poster(candidate,title)
            result={'source':'local_frame_or_placeholder','profile':profile,'distinct_placeholder':True}
        if (not result and old_hash and prior.get('source') and artwork.valid_shape(candidate,role=='poster')
                and any((not alias.exists() and len(aliases)==1) or prior.get('replaced_sha') and
                        alias.is_file() and fingerprint(alias)==prior['replaced_sha']
                        for _,_,aliases in presentations for alias in aliases)):
            # No replacement at the provider. Reuse our known file to repair
            # broken aliases without inventing a successful profile change.
            result=prior
        if not result or not candidate.is_file():return False
        confirm_idle()
        new_hash=fingerprint(candidate)
        hashes={old_hash,new_hash,prior.get('replaced_sha','')}-{''}
        for item_id,_,aliases in presentations:
            for alias in aliases:
                confirm_idle()
                if alias.is_symlink():continue
                if not alias.exists() and len(aliases)==1 and alias.parent.is_dir():
                    artwork.link_image(candidate,alias)
                elif alias.is_file() and not alias.samefile(candidate) and fingerprint(alias) in hashes:
                    artwork.link_image(candidate,alias)
        changed=new_hash!=old_hash
        if changed:artwork.link_image(candidate,source)
        proof={'source':provider}|result|{'sha':new_hash}
        if changed and old_hash:proof['replaced_sha']=old_hash
        if proof!=prior:
            media.atomic_write(manifest,json.dumps(saved|{receipt_key:proof},ensure_ascii=False,separators=(',',':')).encode())
        # The new source and its aliases are committed. Even when Emby
        # defers, the next attempt will see the new receipt, not the old URL.
        if changed and old_hash:drop_replaced_cache(prior,role,old_hash)
        elif prior.get('replaced_sha') and prior.get('url') and prior['replaced_sha']!=new_hash:
            # A previous worker could have stopped between publishing the
            # receipt and releasing a now orphaned cache entry.
            for previous in artwork_quality.PROFILES:
                drop_replaced_cache({'url':prior['url'],'profile':previous},role,prior['replaced_sha'])
        for item_id,native_type,aliases in presentations:
            synced=native_role(emby,item_id,native_type,source,aliases,hashes)
            changed=bool(synced) or changed
            if synced is not None and (native_type=='Backdrop' or role=='episode') and proof.get('source')!='placeholder':
                changed=trim_managed_backgrounds(emby,item_id,native_type) or changed
        return changed
    finally:
        storage_meter.unlink(candidate,missing_ok=True)


def trim_managed_backgrounds(emby,item_id,native_type):
    """After the primary wide image is available, remove extra managed copies."""
    confirm_idle()
    infos=emby.api('GET',f'/Items/{item_id}/Images').json()
    top=next((row for row in infos if row.get('ImageType')==native_type and
              (native_type!='Backdrop' or not row.get('ImageIndex'))),{})
    if not top.get('Width') or int(top['Width'])<=int(top.get('Height') or 0):return False
    first=0 if native_type=='Backdrop' else -1
    extra=[row for row in infos if row.get('ImageType')=='Backdrop' and
           int(row.get('ImageIndex') or 0)>first and str(row.get('Path') or '').startswith('/config/metadata/')]
    for row in sorted(extra,key=lambda item:int(item.get('ImageIndex') or 0),reverse=True)[:8]:
        confirm_idle()
        emby.api('DELETE',f"/Items/{item_id}/Images/Backdrop/{int(row.get('ImageIndex') or 0)}")
    return bool(extra)


def refresh_asset(emby,rows,profile,*,compress_existing=False):
    row=rows[0]
    identity=row['identity']
    if not media.valid_identity(identity):return False
    root=config.ROOT/'library'
    directory=metadata_dir(identity)
    data=read_object(directory/'metadata.json')
    if str(data.get('id'))!=str(identity['media_id']):return False
    title=data.get('_title') or data.get('title') or data.get('name') or '媒体'
    if identity['media_type']=='movie':
        posters=[];wide=[]
        for entry in rows:
            confirm_idle()
            if not entry['labels'].get('library_path'):continue
            file=local_path(entry['labels']['library_path'],[root])
            item=confirmed_item(emby,entry['emby_item_id'],file,'Movie')
            if not any(key.casefold()==identity['source'] and str(value)==str(identity['media_id'])
                       for key,value in (item.get('ProviderIds') or {}).items()):continue
            item_id=entry['emby_item_id']
            posters.append((item_id,'Primary',[file.parent/'poster.jpg',file.with_name(file.stem+'-poster.jpg')]))
            wide.append((item_id,'Thumb',[file.with_name(file.stem+artwork.MOVIE_ART_SUFFIXES['Thumb'])]))
            backdrop=artwork.movie_backdrop_path(file,identity)
            if backdrop and (backdrop.is_file() or data.get('backdrop_path')):wide.append((item_id,'Backdrop',[backdrop]))
        if not posters:return False
        with media.metadata_guard(identity):
            poster=lift(emby,profile,directory/'poster.jpg','poster','poster',data,posters,title,compress_existing=compress_existing)
            backdrop=lift(emby,profile,directory/'backdrop.jpg','backdrop','backdrop',data,wide,title,compress_existing=compress_existing)
        return poster or backdrop

    season=int(identity.get('season') or 0)
    episode=int(identity.get('episode') or 0)
    if not episode or not row['labels'].get('library_path'):return False
    file=local_path(row['labels']['library_path'],[root])
    item_id=row['emby_item_id']
    item=confirmed_item(emby,item_id,file,'Episode')
    if int(item.get('IndexNumber') or 0)!=episode or int(item.get('ParentIndexNumber') or 0)!=season:return False
    season_data=artwork.season_metadata(data,season)
    episode_data=next((entry for entry in season_data.get('episodes',[]) if int(entry.get('episode_number') or 0)==episode),{})
    still=directory/f'S{season:02d}E{episode:04d}.jpg'
    with media.metadata_guard(identity):
        changed=lift(emby,profile,still,'episode','episode',episode_data,
                     [(item_id,'Primary',[file.with_name(file.stem+'-thumb.jpg')])],title,
                     compress_existing=compress_existing)
    return refresh_series(emby,profile,identity,item,file,data,season_data,title,compress_existing=compress_existing) or changed


def refresh_series(emby,profile,identity,item,file,data,season_data,title,*,compress_existing=False):
    from .artwork import series_backdrop
    season=int(identity['season'])
    show={key:value for key,value in identity.items() if key not in
          ('episode','episode_start','episode_end','season','season_start','season_end')}
    season_identity=show|{'season':season}
    directory=metadata_dir(show)
    root=config.ROOT/'library'
    confirmed=read_object(metadata_dir(season_identity)/'quality-refresh.json')
    proof={'profile':profile,'compress_existing':compress_existing}
    series_id,season_id=item.get('SeriesId'),item.get('SeasonId')
    proof.update(series=str(series_id),season=str(season_id))
    if confirmed==proof:return False
    if not series_id:return False
    ids=[str(value) for value in (series_id,season_id) if value]
    parents=emby.api('GET','/Items',params={'Ids':','.join(ids),'Fields':'Path,ProviderIds','Limit':len(ids)}).json().get('Items',[])
    series=next((value for value in parents if str(value['Id'])==str(series_id) and value.get('Type')=='Series'),{})
    prefix='/media/jianwei/'
    path=series.get('Path') or ''
    if not path.startswith(prefix):return False
    if not any(key.casefold()==identity['source'] and str(value)==str(identity['media_id'])
               for key,value in (series.get('ProviderIds') or {}).items()):return False
    base=local_path(root/path.removeprefix(prefix),[root],exists=False)
    if not base.is_dir() or not file.is_relative_to(base):return False
    with media.metadata_guard(show):
        series_poster=directory/'poster.jpg'
        if not series_poster.is_file():series_poster=metadata_dir(identity)/'poster.jpg'
        poster=lift(emby,profile,series_poster,'poster','poster',data,[(series_id,'Primary',[base/'poster.jpg'])],title,
                    compress_existing=compress_existing)
        backdrop=lift(emby,profile,series_backdrop(identity),'backdrop','backdrop',data,[(series_id,'Backdrop',[base/'backdrop.jpg'])],title,
                      compress_existing=compress_existing)
        season_path=next((value.get('Path') for value in parents if str(value['Id'])==str(season_id) and
                         value.get('Type')=='Season' and int(value.get('IndexNumber') or 0)==season),'') or ''
        season_cover=False
        if season_path.startswith(prefix):
            local=local_path(root/season_path.removeprefix(prefix),[root],exists=False)
            if local.is_dir() and local!=base and local.is_relative_to(base) and file.is_relative_to(local):
                name=f'season{season:02d}-poster.jpg'
                folders=(metadata_dir(season_identity),directory,metadata_dir(identity))
                source=next((folder/name for folder in folders if (folder/name).is_file()),folders[0]/name)
                season_cover=lift(emby,profile,source,'poster','season',season_data,
                    [(season_id,'Primary',[local/'poster.jpg',base/name])],title,compress_existing=compress_existing)
        media.atomic_write(metadata_dir(season_identity)/'quality-refresh.json',json.dumps(proof).encode())
    return poster or backdrop or season_cover


def one():
    from . import automation
    state=db.setting('artwork_refresh',{})
    if state.get('status')!='running' or state.get('retry_at',0)>time.time():return False
    # This queue is expressly started by the artwork settings. The automatic
    # intake pause and cloud scan window govern other workloads.
    if not automation.settings()['media_artwork']:return False
    if background_budget.playback_active() or background_budget.busy(memory_floor_mib=128,reclaim_clean_cache=True):return False
    accounts=db.connectors('emby')
    if not accounts:return False
    first=state.get('first','')
    with db.tx() as c:
        key=first or c.execute(f"""SELECT asset_key FROM resources WHERE {WORKSET} AND asset_key>%s
            AND asset_key<>%s ORDER BY asset_key LIMIT 1""",(state['cursor'],state.get('first_done',''))).fetchone()
        if isinstance(key,dict):key=key['asset_key']
        rows=c.execute(f"""SELECT DISTINCT ON (emby_item_id) * FROM resources WHERE {WORKSET}
            AND asset_key=%s ORDER BY emby_item_id,id""",(key,)).fetchall() if key else []
    if not key:
        update_state(state,status='completed',finished_at=int(time.time()),last_error='')
        return False
    result='kept'
    try:
        if rows and refresh_asset(RefreshClient(Emby(accounts[0])),rows,state['profile'],
                                  compress_existing=state.get('compress_existing',False)):result='updated'
    except Deferred as error:
        update_state(state,retry_at=int(time.time())+max(5,error.retry_after),last_error=error.safe_message)
        return False
    except (OSError,ValueError,GuardError,UpstreamError) as error:
        if state.get('attempt',0)<2:
            update_state(state,attempt=state.get('attempt',0)+1,retry_at=int(time.time())+135,
                         last_error='该媒体图片暂未更新，稍后继续')
            return False
        from .observability import error as record_error
        record_error('artwork-refresh',error)
        result='errors'
    progress={result:state.get(result,0)+1,'checked':state['checked']+1,'retry_at':0,'attempt':0,'last_error':''}
    if first:progress.update(first='',first_done=key)
    else:progress.update(cursor=key)
    update_state(state,**progress)
    return True
