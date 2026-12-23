"""Role-specific SSD artwork with bounded downloads and optional frame fallback."""
import base64,io,json,os,re,shutil,subprocess,sys,tempfile,time,uuid
from pathlib import Path
import httpx
from PIL import Image,ImageDraw,ImageFont,ImageOps,ImageStat
from . import config,db
from .security import digest,endpoint,local_path

Image.MAX_IMAGE_PIXELS=24000000
HOSTS={'image.tmdb.org','lain.bgm.tv','covers.openlibrary.org','static.tvmaze.com','artworks.thetvdb.com','assets.fanart.tv','coverartarchive.org','archive.org'}

def link_image(source,target):
    """Keep native image filenames without storing duplicate image bytes."""
    from .media import atomic_write
    roots=[config.ROOT/'metadata',config.ROOT/'library']
    source=local_path(source,[config.ROOT]);target=local_path(target,[config.ROOT],exists=False)
    if not all(any(path.is_relative_to(root) for root in roots) for path in (source,target)):
        atomic_write(target,source.read_bytes());return
    if target.exists() and source.samefile(target):return
    target.parent.mkdir(parents=True,exist_ok=True)
    temp=target.with_name('.'+uuid.uuid4().hex+'.image-link')
    try:
        try:os.link(source,temp)
        except OSError:atomic_write(target,source.read_bytes());return
        os.replace(temp,target)
    finally:temp.unlink(missing_ok=True)

def jpeg(raw):
    with Image.open(io.BytesIO(raw)) as image:
        if image.width*image.height>24000000:raise ValueError('image dimensions exceed budget')
        image.load();image=ImageOps.exif_transpose(image).convert('RGB')
        portrait=image.height>image.width
        image.thumbnail((720,1080) if portrait else (960,640),Image.Resampling.LANCZOS)
        # Keep detail in poster lettering and artwork at normal client sizes.
        # Highly detailed photos can use additional bytes up to this soft target.
        for quality in (82,76,70,64):
            out=io.BytesIO();image.save(out,'JPEG',quality=quality,optimize=True,progressive=True)
            if out.tell()<=96*1024:break
        return out.getvalue()

def ensure_portrait(path):
    from .media import atomic_write
    if not path.is_file():return False
    with Image.open(path) as image:
        if image.width<image.height:return False
        portrait=ImageOps.pad(image.convert('RGB'),(720,1080),color='#e7edf7')
    out=io.BytesIO();portrait.save(out,'JPEG',quality=87);atomic_write(path,out.getvalue());return True

def fetch(url,path,replace=False):
    from .media import atomic_write
    from .adapters import Deferred
    if path.is_file() and not replace:
        try:
            with Image.open(path) as image:image.verify()
            return True
        except Exception:pass
    cache=local_path(config.ROOT/'metadata'/'_images'/(digest(url)+'.jpg'),[config.ROOT/'metadata'],exists=False)
    if cache.is_file():
        try:
            with Image.open(cache) as image:image.verify()
            link_image(cache,path);return True
        except Deferred:raise
        except (OSError,ValueError):pass
    failure=cache.with_suffix('.retry.json')
    try:
        if failure.is_file() and json.loads(failure.read_text()).get('after',0)>time.time():return False
    except (OSError,ValueError):pass
    try:
        for hop in range(4):
            endpoint(url,hosts=HOSTS)
            with httpx.Client(timeout=25,trust_env=False,follow_redirects=False) as client:
                with client.stream('GET',url,headers={'User-Agent':'JianweiMedia/0.6 (self-hosted metadata)'}) as response:
                    if response.status_code in (301,302,307,308):
                        from urllib.parse import urljoin
                        url=urljoin(url,response.headers['location']);continue
                    response.raise_for_status();raw=bytearray()
                    for part in response.iter_bytes():
                        raw.extend(part)
                        if len(raw)>8*1024**2:raise ValueError('image exceeds budget')
                    content=jpeg(raw);atomic_write(path,content);link_image(path,cache);failure.unlink(missing_ok=True);return True
    except Deferred:raise
    except Exception as error:
        try:atomic_write(failure,json.dumps({'after':int(time.time())+1800,'error':type(error).__name__}).encode())
        except Deferred:pass
    return False

def tmdb_image(value,width='w1280'):
    return 'https://image.tmdb.org/t/p/'+width+value if isinstance(value,str) and re.fullmatch(r'/[A-Za-z0-9_-]+\.(jpg|png)',value) else ''


def landscape_urls(meta):
    path=meta.get('backdrop_path')
    return tuple(dict.fromkeys(url for url in (tmdb_image(path,'w780'),tmdb_image(path),meta.get('_backdrop_url')) if url))

def valid_shape(path,portrait):
    try:
        with Image.open(path) as image:
            matches=image.height>image.width if portrait else image.width>image.height
            image.verify()
        return matches
    except (OSError,ValueError):return False


def fetch_portrait(url,path,replace=False):
    """Check the downloaded image before replacing an existing portrait."""
    return fetch_shaped(url,path,portrait=True,replace=replace)


def fetch_shaped(url,path,*,portrait,replace=False):
    if not replace and valid_shape(path,portrait):return True
    candidate=path.with_name('.'+path.stem+'-'+uuid.uuid4().hex+'.jpg')
    try:
        if not fetch(url,candidate,replace=True) or not valid_shape(candidate,portrait):return False
        link_image(candidate,path)
        return True
    finally:candidate.unlink(missing_ok=True)


def season_metadata(meta,number):
    current=meta.get('_season') or {}
    if str(current.get('season_number'))==str(number):return current
    return next((season for season in meta.get('_seasons',[]) if str(season.get('season_number'))==str(number)),{})

def landscape(source,target,title='',placeholder=False):
    from .media import atomic_write
    canvas=Image.new('RGB',(1280,720),'#e7edf7')
    portrait=False
    if source and Path(source).is_file():
        with Image.open(source) as image:
            image=ImageOps.exif_transpose(image).convert('RGB')
            portrait=image.height>image.width
            if image.width>=image.height:canvas=ImageOps.fit(image,(1280,720))
            else:
                image.thumbnail((450,620));canvas.paste(image,(80,(720-image.height)//2))
    if placeholder or portrait:
        draw=ImageDraw.Draw(canvas);font_path='/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'
        font=ImageFont.truetype(font_path,40) if Path(font_path).is_file() else ImageFont.load_default(size=32)
        small=ImageFont.truetype(font_path,22) if Path(font_path).is_file() else ImageFont.load_default(size=18)
        draw.text((570 if source else 100,270),title[:18],fill='#394b67',font=font)
        draw.text((570 if source else 100,350),'见微 · 暂无横版资料图',fill='#687b97',font=small)
    out=io.BytesIO();canvas.save(out,'JPEG',quality=87);atomic_write(target,jpeg(out.getvalue()))

def first_frame(entry,target):
    from .background_budget import busy,playback_active
    if busy() or playback_active():return False
    with db.tx() as conn:
        if not conn.execute('SELECT pg_try_advisory_xact_lock(67922123) AS ok').fetchone()['ok']:return False
        return _first_frame(entry,target)

def _mp4_tail(client,url,path,total):
    """Complete only a bounded MP4 index range; preserve original file offsets."""
    head=path.stat().st_size
    if total<=head or total>1024**4:return False
    start=max(head,total-1024**2);end=total-1
    for hop in range(4):
        endpoint(url)
        with client.stream('GET',url,headers={'User-Agent':'JianweiArtwork/0.6','Range':f'bytes={start}-{end}'}) as response:
            if response.status_code in (301,302,307,308):
                from urllib.parse import urljoin
                url=urljoin(url,response.headers['location']);continue
            expected=f'bytes {start}-{end}/{total}'
            if response.status_code!=206 or response.headers.get('Content-Range')!=expected:return False
            raw=bytearray();began=time.monotonic()
            for chunk in response.iter_bytes(65536):
                raw.extend(chunk)
                if len(raw)>end-start+1 or time.monotonic()-began>20:return False
            if len(raw)!=end-start+1:return False
            # Sparse holes take no SSD blocks. An invalid or ignored Range never
            # creates a huge file or writes a full upstream response to disk.
            with path.open('r+b') as output:
                output.truncate(total);output.seek(start);output.write(raw)
            return True
    return False

def _first_frame(entry,target):
    from .resource_budget import heavy_lane,ResourceBusy
    from .adapters import Deferred
    try:
        # FFmpeg and its libraries can leave active, clean file-backed pages
        # in this container. Count reclaimable pages without lowering the RAM
        # threshold or bypassing the shared host budget.
        with heavy_lane(224,reclaim_clean_cache=True):return _decode_frame(entry,target)
    except ResourceBusy as error:raise Deferred(str(error),retry_after=60) from None


def _decode_frame(entry,target):
    """Decode one frame from at most 24 MiB; no video encoding or remux output."""
    from .adapters import OpenList,account_slot
    from .media import atomic_write
    if not shutil.which('ffmpeg'):return False
    try:
        with tempfile.TemporaryDirectory(prefix='artwork-',dir=config.ROOT/'staging') as temp:
            if entry.get('connector_id'):
                row=next(x for x in db.connectors('openlist') if str(x['id'])==str(entry['connector_id']))
                url=OpenList(row).link(entry['path'],'JianweiArtwork/0.6');path=Path(temp)/'source.part'
                with account_slot(row),httpx.Client(timeout=20,trust_env=False,follow_redirects=False) as client:
                    for hop in range(4):
                        endpoint(url)
                        with client.stream('GET',url,headers={'User-Agent':'JianweiArtwork/0.6','Range':'bytes=0-20971519'}) as response:
                            if response.status_code in (301,302,307,308):
                                from urllib.parse import urljoin
                                url=urljoin(url,response.headers['location']);continue
                            response.raise_for_status();remaining=20*1024**2;started=time.monotonic()
                            with path.open('wb') as output:
                                for chunk in response.iter_bytes(65536):
                                    output.write(chunk[:remaining]);remaining-=min(remaining,len(chunk))
                                    if remaining<=0:break
                                    if time.monotonic()-started>20:break
                            break
                    else:return False
            else:path=local_path(entry['path'],[config.ROOT/'downloads',config.ROOT/'staging',config.ROOT/'library'])
            args=[sys.executable,'-m','orchestrator.frame','-nostdin','-v','error','-max_alloc','33554432','-threads','1','-filter_threads','1','-protocol_whitelist','file,pipe','-analyzeduration','5000000','-probesize','5000000','-i',str(path),'-frames:v','1','-an','-vf','scale=960:-2','-f','image2pipe','-vcodec','mjpeg','-threads:v','1','pipe:1']
            result=subprocess.run(args,capture_output=True,timeout=30)
            if result.returncode and entry.get('connector_id') and b'moov atom not found' in result.stderr:
                with account_slot(row),httpx.Client(timeout=20,trust_env=False,follow_redirects=False) as client:
                    complete=_mp4_tail(client,url,path,int(entry.get('size') or 0))
                if complete:result=subprocess.run(args,capture_output=True,timeout=30)
            if result.returncode or not result.stdout or len(result.stdout)>8*1024**2:
                if os.getenv('JW_FRAME_DIAGNOSTICS')=='1':raise RuntimeError('frame decoder '+str(result.returncode)+': '+result.stderr.decode(errors='replace')[-3000:])
                return False
            raw=jpeg(result.stdout)
            with Image.open(io.BytesIO(raw)) as image:
                black=max(ImageStat.Stat(image).mean)<8
            if black:
                retry=args.copy();retry[retry.index('-i'):retry.index('-i')]=['-ss','1']
                result=subprocess.run(retry,capture_output=True,timeout=30)
                if result.returncode or not result.stdout or len(result.stdout)>8*1024**2:return False
                raw=jpeg(result.stdout)
                with Image.open(io.BytesIO(raw)) as image:
                    if max(ImageStat.Stat(image).mean)<8:return False
            atomic_write(target,raw);return True
    except Exception:
        if os.getenv('JW_FRAME_DIAGNOSTICS')=='1':raise
        return False

def series_backdrop(identity):
    from .media import asset_key
    series={key:value for key,value in identity.items() if key not in ('season','episode','season_start','season_end','episode_start','episode_end')}
    return config.ROOT/'metadata'/digest(asset_key(series))/'backdrop.jpg'


def prepare(meta,identity,entry=None):
    from .media import atomic_write,asset_key
    from .automation import settings
    directory=config.ROOT/'metadata'/digest(asset_key(identity))
    if not settings()['media_artwork']:return directory
    directory.mkdir(parents=True,exist_ok=True)
    manifest=directory/'artwork.json';saved=json.loads(manifest.read_text()) if manifest.is_file() else {}
    roles={}
    provider=meta.get('_provider',identity.get('source','tmdb'))
    movie=identity.get('media_type')=='movie'
    television=identity.get('media_type')=='tv'
    poster=directory/'poster.jpg'
    backdrop=series_backdrop(identity) if television else directory/'backdrop.jpg'
    poster_saved=saved.get('poster',{})
    for url in dict.fromkeys((tmdb_image(meta.get('poster_path'),'w780'),meta.get('_poster_url',''))):
        if not url:continue
        old_url=poster_saved.get('url','')
        same_tmdb=old_url.startswith('https://image.tmdb.org/t/p/') and url.startswith('https://image.tmdb.org/t/p/') and old_url.rsplit('/',1)[-1]==url.rsplit('/',1)[-1]
        if fetch_portrait(url,poster,replace=bool(poster_saved.get('aspect_adjusted')) or not (old_url==url or same_tmdb)):
            roles['poster']={'source':provider,'url':url};break
    if movie or television or not poster.is_file():
        if not television or not valid_shape(backdrop,False):
            urls=landscape_urls(meta)
            old_url=saved.get('backdrop',{}).get('url')
            if old_url in urls and valid_shape(backdrop,False):roles['backdrop']=saved['backdrop']
            else:
                for url in urls:
                    if fetch_shaped(url,backdrop,portrait=False,replace=True):
                        roles['backdrop']={'source':provider,'url':url};break
    if ensure_portrait(poster):roles.setdefault('poster',saved.get('poster',{}))['aspect_adjusted']=True
    season=int(identity.get('season') or 0);episode=int(identity.get('episode') or 0)
    season_meta=season_metadata(meta,season)
    season_path=directory/('season%02d-poster.jpg'%season)
    if identity.get('media_type')=='tv' and identity.get('season') is not None:
        url=tmdb_image(season_meta.get('poster_path'),'w780') or season_meta.get('_poster_url','')
        if url and fetch_portrait(url,season_path,replace=saved.get('season',{}).get('url')!=url or bool(saved.get('season',{}).get('aspect_adjusted'))):roles['season']={'source':meta.get('_provider',identity.get('source','tmdb')),'url':url}
        elif not season_path.exists() and (directory/'poster.jpg').exists():link_image(directory/'poster.jpg',season_path);roles['season']={'source':'series_poster_fallback'}
    still=directory/('S%02dE%04d.jpg'%(season,episode))
    if episode:
        data=next((x for x in season_meta.get('episodes',[]) if int(x.get('episode_number',0))==episode),{})
        url=tmdb_image(data.get('still_path')) or data.get('_still_url','')
        if url and fetch(url,still,replace=saved.get('episode',{}).get('url')!=url):roles['episode']={'source':meta.get('_provider',identity.get('source','tmdb'))+'_episode','url':url}
        elif not still.exists() or (entry and saved.get('episode',{}).get('source') in ('placeholder','series_art_fallback') and time.time()-saved.get('episode',{}).get('frame_attempt_at',0)>86400):
            if entry and db.setting('artwork_policy',{}).get('frame_fallback',True) and first_frame(entry,still):roles['episode']={'source':'first_frame','budget_bytes':24*1024**2}
            else:
                source=backdrop if backdrop.is_file() else poster
                landscape(source if source.exists() else None,still,meta.get('_title','媒体'),placeholder=not source.exists());roles['episode']={'source':'series_art_fallback' if source.exists() else 'placeholder','frame_attempt_at':int(time.time()) if entry else 0}
    improved=roles.get('episode',{}).get('source') in ('first_frame','tmdb_episode')
    if not poster.is_file():
        if not backdrop.is_file() or not television and improved and saved.get('backdrop',{}).get('source') in ('local_art_fallback','placeholder'):
            source=still if still.is_file() else None
            landscape(source,backdrop,meta.get('_title','媒体'),placeholder=source is None)
            roles['backdrop']={'source':'local_art_fallback' if source else 'placeholder'}
        with Image.open(backdrop) as image:
            image=ImageOps.pad(image.convert('RGB'),(720,1080),color='#e7edf7');out=io.BytesIO();image.save(out,'JPEG',quality=87);atomic_write(directory/'poster.jpg',out.getvalue())
        roles['poster']={'source':'local_frame_or_placeholder'}
    if (movie or television) and not backdrop.is_file():
        landscape(poster,backdrop,meta.get('_title','媒体'))
        roles['backdrop']={'source':'poster_fallback'}
    if identity.get('media_type')=='tv' and identity.get('season') is not None and not season_path.exists():
        link_image(directory/'poster.jpg',season_path)
    if ensure_portrait(season_path):roles.setdefault('season',saved.get('season',{}))['aspect_adjusted']=True
    current=directory/'metadata.json'
    if not current.exists():atomic_write(current,json.dumps(meta|{'_identity':identity},ensure_ascii=False).encode())
    atomic_write(manifest,json.dumps(saved|roles,ensure_ascii=False,indent=2).encode())
    return directory

def presentation_roles(directory,identity):
    roles={'Primary':directory/'poster.jpg'}
    if identity.get('media_type')=='movie':
        roles['Thumb']=directory/'backdrop.jpg'
    elif identity.get('media_type')=='tv':
        roles['Backdrop']=series_backdrop(identity)
    return roles


def sync_item(emby,item_id,roles,force=False):
    item=emby.api('GET','/Items',params={'Ids':str(item_id),'Fields':'ImageTags','Limit':1}).json().get('Items',[])
    if not item:return 0
    item=item[0];known=db.setting('artwork_sync:'+str(item_id),{});changed=0;refresh=False
    infos=emby.api('GET','/Items/'+str(item_id)+'/Images').json()
    for role,path in roles.items():
        if not path or not Path(path).is_file():continue
        exists=bool(item.get('BackdropImageTags')) if role=='Backdrop' else bool(item.get('ImageTags',{}).get(role))
        content=Path(path).read_bytes();sha=digest(content.hex())
        tag=(item.get('BackdropImageTags') or [''])[0] if role=='Backdrop' else item.get('ImageTags',{}).get(role,'')
        image=next((x for x in infos if x.get('ImageType')==role and (role!='Backdrop' or int(x.get('ImageIndex') or 0)==0)),{})
        native=image.get('Path','')
        owned=None
        if native.startswith('/media/jianwei/'):
            owned=local_path(config.ROOT/'library'/native.removeprefix('/media/jianwei/'),[config.ROOT/'library'],exists=False)
            if owned.suffix.lower() not in ('.jpg','.jpeg','.png','.webp'):raise ValueError('invalid owned artwork path')
        if exists and image and (owned is None or owned.is_file()) and (not force or known.get(role)==sha and known.get(role+':tag')==tag):continue
        if owned:
            # Emby reads the SSD mount. Lite repairs a missing sidecar at the
            # existing path before asking Emby to refresh its image tag.
            from .media import atomic_write
            link_image(path,owned);known[role]=sha;changed+=1;refresh=True
            db.save_setting('artwork_sync:'+str(item_id),known);continue
        from .adapters import UpstreamError
        for trial in range(2):
            try:
                emby.api('POST','/Items/'+str(item_id)+'/Images/'+role+('/0' if role=='Backdrop' else ''),headers={'Content-Type':'image/jpeg'},content=base64.b64encode(content));break
            except UpstreamError as error:
                if error.status not in (500,502,503,504) or trial:raise
                time.sleep(2)
        known[role]=sha;changed+=1
        db.save_setting('artwork_sync:'+str(item_id),known)
    if changed:db.save_setting('artwork_sync:'+str(item_id),known)
    if refresh:emby.api('POST','/Items/'+str(item_id)+'/Refresh',params={'Recursive':'false','MetadataRefreshMode':'Default','ImageRefreshMode':'Default','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})
    if changed:
        current=emby.api('GET','/Items',params={'Ids':str(item_id),'Fields':'ImageTags','Limit':1}).json().get('Items',[])
        if current:
            for role in roles:known[role+':tag']=(current[0].get('BackdropImageTags') or [''])[0] if role=='Backdrop' else current[0].get('ImageTags',{}).get(role,'')
            db.save_setting('artwork_sync:'+str(item_id),known)
    if 'Backdrop' in roles and known.get('Backdrop'):
        from .adapters import UpstreamError
        try:trim_backdrops(emby,item_id,infos)
        except UpstreamError:pass  # The verified primary artwork takes precedence over extra-image cleanup.
    return changed


def trim_backdrops(emby,item_id,infos):
    """Keep the verified first backdrop; leave local and unrelated art alone."""
    pictures={x.get('ImageIndex',0):x for x in infos if x.get('ImageType')=='Backdrop'}
    first=pictures.get(0,{})
    if not first.get('Path') or not first.get('Width') or not first.get('Height'):return 0
    extras=[index for index,row in pictures.items() if isinstance(index,int) and index>0
            and (row.get('Path') or '').startswith('/config/metadata/') and row['Path']!=first['Path']]
    for index in sorted(extras,reverse=True)[:4]:emby.api('DELETE',f'/Items/{item_id}/Images/Backdrop/{index}')
    return min(4,len(extras))

def sync_missing_overview(emby,item_id,overview):
    """Fill empty season text without replacing existing or manually locked text."""
    if not str(overview or '').strip():return False
    fields='Overview,ProviderIds,Genres,Tags,Taglines,People,Studios,ProductionLocations,DateCreated,SortName,OriginalTitle'
    items=emby.api('GET','/Items',params={'Ids':str(item_id),'Fields':fields,'Limit':1}).json().get('Items',[])
    if len(items)!=1:return False
    current=items[0]
    if str(current.get('Id'))!=str(item_id) or not current.get('Name') or current.get('Overview') or current.get('LockData') or 'Overview' in current.get('LockedFields',[]):return False
    updated=dict(current);updated['Overview']=str(overview).strip()[:50000]
    emby.api('POST','/Items/'+str(item_id),json=updated)
    db.save_setting('metadata_text_sync:'+str(item_id),{'field':'Overview','source':'season_or_series_fallback','sha256':digest(updated['Overview'])})
    return True

def require_primary(emby,item_id,portrait=True):
    """Image tags alone are insufficient: prove the exact native image exists."""
    from .adapters import Deferred
    infos=emby.api('GET','/Items/'+str(item_id)+'/Images').json()
    image=next((r for r in infos if r.get('ImageType')=='Primary'),{})
    if not image or (portrait and int(image.get('Width') or 0)>=int(image.get('Height') or 0)):
        raise Deferred('封面尚未就绪，保留入库任务并等待图片同步',retry_after=60)
    response=emby.api('GET','/Items/'+str(item_id)+'/Images/Primary',params={'MaxWidth':120,'Quality':70})
    try:
        with Image.open(io.BytesIO(response.content)) as actual:actual.verify()
    except Exception:raise Deferred('封面读取尚未通过，保留入库任务并稍后重试',retry_after=60) from None


def require_landscape(emby,item_id,role='Thumb'):
    from .adapters import Deferred
    response=emby.api('GET',f'/Items/{item_id}/Images/{role}',params={'MaxWidth':160,'Quality':70})
    try:
        with Image.open(io.BytesIO(response.content)) as image:
            if image.width<=image.height:raise ValueError('Expected landscape')
            image.verify()
    except (OSError,ValueError):raise Deferred('横版封面读取尚未通过，稍后重试',retry_after=60) from None

def tracking(emby,series_id,identity,files,meta,force=False):
    from . import automation,people
    policy=automation.settings()
    directory=prepare(meta,identity,files[0] if len(files)==1 else None)
    if not policy['media_artwork']:
        if identity.get('media_type') in ('movie','tv'):people.enqueue(series_id,meta)
        return {'ok':True,'directory':str(directory)}
    roles=presentation_roles(directory,identity)
    sync_item(emby,series_id,roles,force)
    if identity.get('media_type')=='movie':
        # Multiple versions can be separate native items in the same folder.
        # Every mapped file needs its own Primary, not only find()[0].
        with db.tx() as c:
            ids=[row['emby_item_id'] for row in c.execute('SELECT DISTINCT emby_item_id FROM resources WHERE id=ANY(%s) AND emby_item_id<>\'\'',([uuid.UUID(str(f['id'])) for f in files],)).fetchall()]
        for item_id in ids:
            if str(item_id)!=str(series_id):sync_item(emby,item_id,roles,force)
    if identity.get('media_type')=='tv':
        seasons=emby.api('GET','/Shows/'+str(series_id)+'/Seasons').json().get('Items',[])
        for season in seasons:
            n=int(season.get('IndexNumber',0))
            if identity.get('season') is not None and n!=int(identity['season']):continue
            season_meta=season_metadata(meta,n)
            poster=directory/('season%02d-poster.jpg'%n)
            if not poster.is_file():
                season_identity={k:v for k,v in identity.items() if k not in ('episode','episode_start','episode_end')}|{'season':n}
                poster=prepare(meta,season_identity)/poster.name
            sync_item(emby,season['Id'],{'Primary':poster},force)
            require_primary(emby,season['Id'],portrait=False)
            if policy['rich_metadata']:sync_missing_overview(emby,season['Id'],season_meta.get('overview') or meta.get('overview',''))
        for entry in files:
            with db.tx() as c:resource=c.execute('SELECT * FROM resources WHERE id=%s',(entry['id'],)).fetchone()
            if not resource or not resource['emby_item_id']:continue
            ident=resource['identity'];folder=prepare(meta,ident,entry)
            still=folder/('S%02dE%04d.jpg'%(int(ident.get('season') or 1),int(ident.get('episode') or 0)))
            sync_item(emby,resource['emby_item_id'],{'Primary':still},force)
    if identity.get('media_type') in ('movie','tv'):
        require_primary(emby,series_id)
        people.enqueue(series_id,meta)
        if identity.get('media_type')=='movie':
            for item_id in ids:
                if str(item_id)!=str(series_id):require_primary(emby,item_id)
    return {'ok':True,'directory':str(directory)}
