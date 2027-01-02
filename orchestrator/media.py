import json
import httpx
import os
import re
import shutil
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from . import storage_meter, joined_episode
from . import config, db
from .adapters import Adapter, UpstreamError, Deferred
from .security import digest, local_path, safe_name
from .records import tracked

AUDIO={'.flac','.mp3','.m4a','.aac','.wav','.ape','.ogg','.opus','.dsf'}
VIDEO = AUDIO | {'.mkv','.mp4','.avi','.m4v','.ts','.m2ts','.mov','.vob'}
DISC_IMAGES = {'.iso'}
DISC_IMAGE_NOTE = '已发现 ISO 原盘，将自动识别作品并核对原盘中的正片。原盘保留在网盘。'

def valid_identity(identity):
    if 'joined_through' in identity and not joined_episode.span(identity):return False
    links=identity.get('metadata_links',{})
    if not isinstance(links,dict) or any(key not in ('bangumi','tvmaze','openlibrary')
            or key=='tvmaze' and identity.get('media_type') not in ('tv','series')
            or key in ('bangumi','tvmaze') and not re.fullmatch(r'[1-9][0-9]{0,9}',str(value))
            or key=='openlibrary' and not re.fullmatch(r'OL\d{1,12}W',str(value)) for key,value in links.items()):return False
    if identity.get('source') in ('musicbrainz','local_music'):
        try:uuid.UUID(str(identity.get('media_id','')));return identity.get('media_type')=='music'
        except ValueError:return False
    try:return identity.get('source') in ('tmdb','tvdb') and int(identity.get('media_id',0))>0
    except (ValueError,TypeError):return False

def normalize_identity(identity):
    result=dict(identity)
    if result.get('media_type')=='tv' and result.get('episode') and not result.get('season'):
        data=metadata(result,str(result['media_id']))
        seasons=[s for s in data.get('_seasons',[]) if any(int(x.get('episode_number',0))==int(result['episode']) for x in s.get('episodes',[]))]
        if len(seasons)!=1:raise UpstreamError('指定单集时需选择季数，当前资料无法唯一判断所属季',permanent=True)
        result['season']=int(seasons[0]['season_number'])
    if result.get('episode'):
        result.pop('episode_start',None);result.pop('episode_end',None)
    return result

def season_scope(identity):
    """Normalize the public form and keep exact-season identities backward compatible."""
    result=dict(identity)
    raw=result.pop('season',None)
    bounds=(result.pop('season_start',None),result.pop('season_end',None))
    if raw not in (None,'',0) or any(x is not None for x in bounds):
        if result.get('media_type') not in ('tv','series'):
            raise ValueError('电影不能填写季集')
        match=re.fullmatch(r'([0-9]{1,3})(?:\s*[-–—]\s*([0-9]{1,3}))?',str(raw).strip()) if raw not in (None,'',0) else None
        if match and not any(x is not None for x in bounds):
            first=int(match[1]);last=int(match[2] or first)
        elif raw in (None,'',0) and all(type(x) is int for x in bounds):
            first,last=bounds
        else:
            raise ValueError('季数请填写一个数字或范围，例如 1 或 1-3')
        if not 1<=first<=last<=999:
            raise ValueError('季数须在 1 到 999 之间，起始季不能大于结束季')
        if first==last:result['season']=first
        else:result.update(season_start=first,season_end=last)
    if any(result.get(k) is not None for k in ('episode','episode_start','episode_end')):
        if result.get('media_type') not in ('tv','series'):raise ValueError('电影不能填写季集')
        if not result.get('season'):raise ValueError('填写单集或合集集数时，请选定一个具体的季')
    return result

def season_in_scope(identity, number):
    if exact:=identity.get('season'):return number==int(exact)
    return int(identity.get('season_start',1))<=number<=int(identity.get('season_end',999))

def season_identity(identity, number):
    """Narrow a validated TV scope to a single provider season."""
    return {k:v for k,v in identity.items() if k not in ('season_start','season_end')}|{'season':number}

def asset_key(identity):
    base=':'.join(str(identity.get(k,'')) for k in ('source','media_id','media_type','season','episode'))
    if pair:=joined_episode.span(identity):base+=':joined-'+str(pair[2])
    if identity.get('season_start'):base+=f":seasons-{identity['season_start']}-{identity['season_end']}"
    if identity.get('episode_start') or identity.get('episode_end'):base+=':'+str(identity.get('episode_start',''))+'-'+str(identity.get('episode_end',''))
    return base

def episode_number(name):
    from .release_names import scope
    value=scope(name)
    if value.get('season') is not None and value.get('start') and not value.get('pack'):
        return value['season'],value['start']
    return None


def file_episode(name,identity):
    """Use the leading episode for naming/art only after verifying the pair."""
    if 'joined_through' in identity:
        if joined_episode.matches(identity,name):return int(identity['season']),int(identity['episode'])
        return None
    return episode_number(name)

def release_scope(name):
    from .release_names import scope
    return scope(name)

def _dian_label(text):
    # The card can omit 集 on all but the last segment. Parse only the
    # episode field, so a date, video resolution or file count cannot fill gaps.
    from .release_names import normalize
    text=normalize(text)
    label=release_scope(text)
    if label.get('conflict'):return label
    if label.get('start') and label.get('start')==label.get('end'):label['pack']=False
    field=re.search(r'第\s*\d{1,3}\s*季[\s·•・:|]*(.*)$',text)
    if not field:return label
    parts=re.split(r'[,、/;·|+]',field[1].strip())
    if len(parts)<2 or not field[1].rstrip().endswith('集'):return label
    episodes=set()
    for part in parts:
        m=re.fullmatch(r'\s*第?\s*(\d{1,4})(?:\s*(?:集\s*)?[-~至到]\s*第?\s*(\d{1,4}))?\s*集?\s*',part)
        if not m:return label
        lo,hi=int(m[1]),int(m[2] or m[1])
        if not 1<=lo<=hi<=9999:return {'conflict':True}
        episodes.update(range(lo,hi+1))
    return {'season':label.get('season'),'start':min(episodes),'end':max(episodes),
            'episodes':sorted(episodes),'pack':len(episodes)>1}


def bound_episode(leaf,titles):
    """Only accept an absolute number following an exact bound series name."""
    from .release_names import normalize
    from .naming import NUMBERED_EPISODE
    stem=Path(normalize(leaf)).stem
    for title in sorted({normalize(t).strip() for t in titles if t},key=len,reverse=True):
        if not title or not stem.casefold().startswith(title.casefold()):continue
        rest=stem[len(title):].lstrip(' ._-')
        rest=re.sub(r'^\((?:19|20)\d{2}\)[ ._-]*','',rest)
        rest=re.sub(r'^第\s*(\d{1,4})\s*[集话話]\s*',r'\1 ',rest).strip()
        number=NUMBERED_EPISODE.fullmatch(rest)
        if number and 1<=int(number[1])<=9999 and int(number[1]) not in (240,360,480,576,720,1080,1440,2160,4320) and not 1900<=int(number[1])<=2099:
            return int(number[1])
    return None


def candidate_scope(candidate):
    title=candidate.get('title','')
    if candidate.get('kind')!='cloud_share' or not ('dian_unlocked' in candidate or candidate.get('dian_scope')):
        return release_scope(title)
    label=_dian_label(candidate.get('dian_scope') or candidate.get('alt_title',''))
    if label.get('conflict'):return label
    # A collection often advertises just its first file (S01E01 etc 23 files).
    # The explicit list determines coverage. A bare season label, on the other
    # hand, must not turn a lone S01E114 file into a match for every episode.
    raw=candidate.get('dian_raw_title') or title
    file_scope=release_scope(raw)
    if file_scope.get('conflict'):return file_scope
    season=label.get('season')
    if season is not None and file_scope.get('season') not in (None,season):return {'conflict':True}
    if season is None:season=file_scope.get('season')
    if season and not file_scope.get('start') and Path(raw).suffix.lower() in VIDEO-AUDIO:
        from .naming import NUMBERED_EPISODE
        number=NUMBERED_EPISODE.fullmatch(Path(raw).stem)
        if number and 1<=int(number[1])<1000 and int(number[1]) not in (240,360,480,576,720):
            file_scope={'start':int(number[1]),'end':int(number[1]),'pack':False}
    if season and not file_scope.get('start') and candidate.get('dian_series_title'):
        ep=bound_episode(raw,[re.sub(r'\s*\(\d{4}\)\s*$','',candidate['dian_series_title'])])
        if ep:file_scope={'start':ep,'end':ep,'pack':False}
    sample=re.search(r'(?i)(?:\betc\.?|等)\s*(\d{1,6})\s*(?:files?\b|个文件)',raw)
    multi=sample and int(sample[1])>1
    if label.get('start'):
        if (not multi and not label.get('pack') and not file_scope.get('pack')
                and file_scope.get('start') and file_scope['start']!=label['start']):
            return {'conflict':True}
        return label|{'season':season}
    if multi and not file_scope.get('pack'):
        return {'season':season,'pack':True}
    if file_scope.get('start'):return file_scope|{'season':season}
    return label or file_scope

def entry_name(name,identity,title):
    if joined_episode.span(identity):return name
    if identity.get('media_type')=='tv' and identity.get('episode') and not episode_number(name):
        return safe_name(title)+'.S'+str(int(identity.get('season') or 1)).zfill(2)+'E'+str(int(identity['episode'])).zfill(2)+Path(name).suffix.lower()
    return name

def matches(candidate, identity, titles):
    name=candidate['title']
    from .release_names import title_matches
    if candidate.get('kind')=='cloud_share' and identity.get('media_id'):
        from .naming import PROVIDER_TAG
        if any(source.lower()==identity.get('source') and mid.lstrip('0')!=str(identity['media_id']).lstrip('0')
               for source,mid in PROVIDER_TAG.findall(candidate.get('dian_raw_title') or name)):return False
    alt_title=re.split(r'(?i)导演\s*[:：]|主演\s*[:：]|演员\s*[:：]|类别\s*[:：]|类型\s*[:：]|\b(?:Cast|Director)\s*:',candidate.get('alt_title',''))[0][:500]
    if not any(title_matches(name,t) or title_matches(alt_title,t) for t in titles if t):
        return False
    if identity.get('media_type')=='movie' and identity.get('year') and str(identity['year']) not in name:
        return False
    if identity.get('media_type') in ('tv','series'):
        season=int(identity.get('season') or 0)
        scope=candidate_scope(candidate)
        if scope.get('conflict'):return False
        if not scope or not scope.get('start') and not scope.get('pack'):
            scope=release_scope(candidate.get('alt_title','')) or scope
        if scope.get('conflict'):return False
        m=re.search(r'(?i)S(\d{1,3})(?:\D|$)|第\s*(\d{1,3})\s*季',name)
        candidate_season=scope.get('season') if scope else int(m[1] or m[2]) if m else None
        if season and candidate_season!=season:
            return False
        if identity.get('season_start') and (not candidate_season or not season_in_scope(identity,candidate_season)):
            return False
        if (candidate.get('kind')=='cloud_share' and candidate.get('dian_unlocked') is not True
                and not scope.get('start')):
            # A locked season without explicit coverage cannot justify a charge.
            # An already unlocked pack may still be inspected for the exact file.
            return False
        if identity.get('episode'):
            return int(identity['episode']) in scope['episodes'] if scope.get('episodes') else scope.get('start',0)<=int(identity['episode'])<=scope.get('end',0) if scope.get('start') else bool(scope.get('pack') and scope.get('season')==season)
        if identity.get('episode_start') or identity.get('episode_end'):
            low=int(identity.get('episode_start') or 1);high=int(identity.get('episode_end') or low)
            if scope.get('episodes'):
                covered=set(scope['episodes'])
                return all(x in covered for x in range(low,high+1))
            if scope.get('pack'):return not scope.get('start') or scope['start']<=low and scope['end']>=high
            return bool(scope.get('start') and low<=scope['start']<=high)
    return True

def browse_targets(candidate,identity,titles):
    """A cloud share may fill part of a search. Never widen an execution receipt."""
    if matches(candidate,identity,titles):return [identity]
    if (candidate.get('kind')!='cloud_share' or identity.get('media_type')!='tv'
            or not identity.get('season') or identity.get('episode')
            or not (identity.get('episode_start') or identity.get('episode_end'))):
        return []
    scope=candidate_scope(candidate)
    if not scope.get('pack') or not scope.get('start') or scope.get('conflict'):return []
    low=int(identity.get('episode_start') or 1)
    high=int(identity.get('episode_end') or low)
    if not 1<=low<=high<=10000 or high-low>=2000:return []
    first=max(low,scope['start']);last=min(high,scope['end'])
    if first>last:return []
    # Split sparse lists so each click authorizes only a contiguous, advertised
    # interval. The ordinary strict matcher still checks season, title and ID.
    episodes=scope.get('episodes')
    if episodes:
        numbers=sorted({n for n in episodes if first<=n<=last})
        if not numbers:return []
        runs=[]
        for n in numbers:
            if runs and n==runs[-1][1]+1:runs[-1][1]=n
            elif len(runs)>=100:break
            else:runs.append([n,n])
    else:runs=[(first,last)]
    targets=[identity|{'episode_start':a,'episode_end':b} for a,b in runs]
    return targets if matches(candidate,targets[0],titles) else []

def quality(name):
    n=name.lower()
    resolution=next((str(x)+'p' for x in (4320,2160,1440,1080,720,576,480,360,240,180) if re.search(r'(?<!\d)'+str(x)+r'[pi](?![a-z0-9])',n)),'4320p' if re.search(r'(?<![a-z0-9])8k(?![a-z0-9])',n) else '2160p' if re.search(r'(?<![a-z0-9])(?:4k|uhd)(?![a-z0-9])',n) else 'unknown')
    return {'resolution': resolution,
            'hdr':bool(re.search('hdr|dolby.vision|dovi',n)), 'codec':'hevc' if re.search(r'hevc|x265|h[ ._-]?265',n) else 'h264' if re.search(r'avc|x264|h[ ._-]?264',n) else 'unknown', 'bitrate':None}

def resolution_rank(value):
    match=re.match(r'(\d+)p$',value or '')
    return int(match[1]) if match else 0

def native_labels(labels,item):
    result=dict(labels)
    source=next(iter(item.get('MediaSources') or []),{})
    streams=item.get('MediaStreams') or source.get('MediaStreams') or []
    video=next((x for x in streams if x.get('Type')=='Video'),{})
    if video.get('Height'):
        width,height=int(video.get('Width') or 0),int(video['Height'])
        # Scope films may be cropped vertically; keep their encoded width tier.
        tier=next((h for w,h in ((7200,4320),(3600,2160),(2400,1440),(1800,1080),(1200,720)) if width>=w),height)
        result.update(resolution=str(tier)+'p',width=width,height=height)
    if video.get('Codec'):result['codec']=video['Codec']
    bitrate=source.get('Bitrate') or source.get('BitRate') or video.get('BitRate')
    if bitrate:result['bitrate']=int(bitrate)
    runtime=item.get('RunTimeTicks') or source.get('RunTimeTicks')
    if runtime:result['runtime_ticks']=int(runtime)
    return result

def atomic_write(path, data):
    if not path.is_symlink() and path.is_file() and path.stat().st_size==len(data) and len(data)<=8*1024**2 and path.read_bytes()==data:return
    if any(path.absolute().is_relative_to((config.ROOT/folder).absolute()) for folder in ('metadata','library')):
        from .lite_storage import admit,BUDGET_WAIT
        previous=path.stat() if path.is_file() else None
        delta=max(0,len(data)-(previous.st_size if previous and previous.st_nlink==1 else 0))
        if delta and not admit(delta):raise Deferred(BUDGET_WAIT,retry_after=600)
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    with temp.open('wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp,path)
    storage_meter.changed(path)

class TMDB(Adapter):
    def get(self,path,language='zh-CN',**query):
        key=digest('tmdb-data:'+str(self.row['id'])+':'+path+':'+language+':'+json.dumps(query,sort_keys=True))
        from .security import unseal,seal
        with db.tx() as c:cached=c.execute('SELECT value FROM source_search_cache WHERE key=%s AND expires_at>now()',(key,)).fetchone()
        if cached and not getattr(self,'refresh',False):return unseal(cached['value'])
        token=self.secret.get('token','')
        headers={'Authorization':'Bearer '+token} if len(token)>45 else {}
        params={'language':language,**query}
        if not headers:
            params['api_key']=token
        value=self.json('GET','/3/'+path,headers=headers,params=params)
        with db.tx() as c:c.execute("INSERT INTO source_search_cache(key,value,expires_at) VALUES(%s,%s,now()+interval '15 minutes') ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at",(key,seal(value)))
        return value

    def test(self):
        self.get('configuration')
        return {'ok':True,'language':'zh-CN'}

    def cast(self,identity):
        kind='movie' if identity['media_type']=='movie' else 'tv'
        return self.get(kind+'/'+str(identity['media_id'])+'/credits')

    def metadata(self, identity, *, season_details=True):
        kind='movie' if identity['media_type']=='movie' else 'tv'
        from .automation import settings
        policy=settings()
        includes='external_ids,credits' if season_details and policy['people_images'] else 'external_ids'
        try:data=self.get(kind+'/'+str(identity['media_id']),append_to_response=includes)
        except UpstreamError as error:
            if error.status!=404:raise
            from .adapters import MetadataIdentityMissing
            raise MetadataIdentityMissing('tmdb',identity['media_id']) from None
        english=self.get(kind+'/'+str(identity['media_id']),language='en-US')
        data['_aliases']=list(dict.fromkeys(x for x in (english.get('title'),english.get('name'),english.get('original_title'),english.get('original_name')) if x))
        if kind=='tv' and season_details:
            if identity.get('season'):
                data['_season']=self.get('tv/'+str(identity['media_id'])+'/season/'+str(identity['season']))
            else:
                from datetime import date
                today=date.today().isoformat()
                aired=sorted({int(s['season_number']) for s in data.get('seasons',[])
                    if season_in_scope(identity,int(s.get('season_number',0))) and (s.get('air_date') or '9999')<=today})
                data['_seasons_complete']=len(aired)<=100
                data['_seasons']=[self.get('tv/'+str(identity['media_id'])+'/season/'+str(number)) for number in aired[:100]]
        return data

from .tvdb import TVDB


def search_metadata(identity,title):
    if identity['source']=='tmdb' and identity['media_type']=='tv' and not identity.get('season'):
        rows=db.connectors('tmdb')
        if not rows:raise UpstreamError('尚未配置 TMDB 元数据账号',permanent=True)
        data=TMDB(rows[0]).metadata(identity,season_details=False)
        if str(data.get('id'))!=str(identity['media_id']):
            raise UpstreamError('资料源未核实媒体身份',permanent=True)
        return data|{'_title':data.get('name') or title}
    return metadata(identity,title)


@contextmanager
def metadata_guard(identity):
    with db.tx() as connection:
        locked=connection.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,7)) AS locked',(asset_key(identity),)).fetchone()['locked']
        if not locked:raise Deferred('该媒体资料正在更新，请稍后重试',retry_after=5)
        yield


def snapshot_metadata(directory):
    current=local_path(directory/'metadata.json',[config.ROOT/'metadata'])
    if current.stat().st_size>4*1024*1024:raise UpstreamError('元数据快照超出容量限制',permanent=True)
    version=str(time.time_ns())
    poster=directory/'poster.jpg'
    if poster.exists():
        poster=local_path(poster,[config.ROOT/'metadata'])
        if poster.stat().st_size>8*1024*1024:raise UpstreamError('海报快照超出容量限制',permanent=True)
        # The poster is replaced atomically, so the historical hardlink remains
        # a separate immutable version without duplicating identical bytes.
        from .artwork import link_image
        link_image(poster,directory/'history'/(version+'.jpg'))
    # JSON written last is the commit marker for this bounded snapshot.
    atomic_write(directory/'history'/(version+'.json'),current.read_bytes())
    return version+'.json'


@tracked('scrape')
def metadata(identity, title, force=False):
    with metadata_guard(identity):
        return _metadata(identity,title,force)


def episode_snapshot(data,identity):
    """Keep full schedules on the season, never duplicate long seasons per episode."""
    if not (identity.get('source')=='tmdb' and identity.get('media_type')=='tv'
            and identity.get('season') and identity.get('episode')):return data
    season=data.get('_season') or {}
    entries=season.get('episodes') or []
    if len(entries)<100 or str(season.get('season_number'))!=str(identity['season']):return data
    wanted={str(n) for n in joined_episode.numbers(identity)}
    target=[x for x in entries if str(x.get('episode_number')) in wanted
            and str(x.get('season_number',identity['season']))==str(identity['season'])]
    if len(target)!=len(wanted) or {str(x['episode_number']) for x in target}!=wanted:return data
    return data|{'_season':season|{'episodes':target},'_single_episode_snapshot':True}


def from_season(identity,cast):
    if not (identity.get('source')=='tmdb' and identity.get('media_type')=='tv'
            and identity.get('season') and identity.get('episode') and not identity.get('metadata_links')):return None
    parent={k:v for k,v in identity.items() if k not in ('episode','joined_through')}
    path=config.ROOT/'metadata'/digest(asset_key(parent))/'metadata.json'
    try:
        stat=path.stat()
        if stat.st_size>4*1024*1024 or not 0<=time.time()-stat.st_mtime<21600:return None
        data=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):return None
    if not isinstance(data,dict) or not isinstance(data.get('_identity'),dict):return None
    if (asset_key(data['_identity'])!=asset_key(parent) or data['_identity'].get('metadata_links')
            or str(data.get('id'))!=str(identity['media_id']) or bool(data.get('_people_complete'))!=cast):return None
    projected=episode_snapshot(data,identity)
    if projected is data:return None
    return projected|{'_identity':identity}


def _metadata(identity, title, force=False):
    key=digest(asset_key(identity))
    directory=config.ROOT/'metadata'/key
    current=directory/'metadata.json'
    from . import people
    cast_enabled=people.enabled()
    if current.exists() and not force:
        cached=json.loads(current.read_text(encoding='utf-8'))
        if (identity.get('media_type')=='tv' and not identity.get('episode') and cached.get('status') not in ('Ended','Canceled')
                and time.time()-current.stat().st_mtime>21600):
            return _metadata(identity,title,True)
        dirty=False
        if not cast_enabled:
            dirty=people.strip_credits(cached) or cached.pop('_people_complete',False)
            cached.pop('_people_complete',None)
        elif not cached.get('_people_complete') and identity.get('media_type') in ('movie','tv'):
            rows=db.connectors(identity.get('source','tmdb'))
            if rows:
                if identity.get('source','tmdb')=='tmdb':
                    credits=TMDB(rows[0]).cast(identity)
                else:
                    credits=TVDB(rows[0]).cast(identity)
                cached.update(credits=credits,_people_complete=True)
                dirty=True
        if cached.get('_identity',{}).get('metadata_links',{})!=identity.get('metadata_links',{}):
            from .providers import supplement
            cached=supplement(cached,identity);cached['_identity']=identity
            dirty=True
        if identity.get('source','tmdb')=='tmdb' and '_aliases' not in cached:
            rows=db.connectors('tmdb')
            if rows:
                kind='movie' if identity['media_type']=='movie' else 'tv'
                english=TMDB(rows[0]).get(kind+'/'+str(identity['media_id']),language='en-US')
                cached['_aliases']=list(dict.fromkeys(x for x in (english.get('title'),english.get('name'),english.get('original_title'),english.get('original_name')) if x))
                dirty=True
        if dirty:atomic_write(current,json.dumps(cached,ensure_ascii=False,separators=(',',':')).encode())
        return cached
    source=identity.get('source','tmdb')
    projection=None if force else from_season(identity,cast_enabled)
    if projection:
        if not cast_enabled:people.strip_credits(projection)
        atomic_write(current,json.dumps(projection,ensure_ascii=False,separators=(',',':')).encode())
        from . import artwork
        artwork.prepare(projection,identity)
        return projection
    rows=db.connectors(source)
    if source in ('musicbrainz','local_music'):
        from . import music
        data=music.local_metadata(identity) if source=='local_music' else music.metadata(identity)
    elif not rows:
        raise UpstreamError('尚未配置 '+source.upper()+' 元数据账号',permanent=True)
    if source not in ('tmdb','tvdb','musicbrainz','local_music'):
        raise UpstreamError('该资料源尚不支持自动匹配，请指定 TMDB/TVDB ID',permanent=True)
    if source not in ('musicbrainz','local_music'):
        provider=TMDB(rows[0]) if source=='tmdb' else TVDB(rows[0])
        provider.refresh=force
        data=provider.metadata(identity)
    if not data.get('id'):
        raise UpstreamError('资料源未核实媒体身份',permanent=True)
    from .providers import supplement
    data=supplement(data,identity)
    if cast_enabled and identity.get('media_type') in ('movie','tv'):
        data['_people_complete']=True
    else:
        people.strip_credits(data)
    data=episode_snapshot(data,identity)
    data['_identity']=identity
    data['_title']=data.get('title') or data.get('name') or title
    content=json.dumps(data,ensure_ascii=False,separators=(',',':')).encode()
    if current.exists() and current.read_bytes()!=content:
        snapshot_metadata(directory)
    atomic_write(current,content)
    from . import artwork
    artwork.prepare(data,identity)

    return data

def expected_episodes(meta, identity):
    if identity.get('media_type') in ('movie','music'):
        return set()
    if identity.get('episode'):
        return set(joined_episode.numbers(identity))
    if identity.get('season') and identity.get('episode_start') and identity.get('episode_end'):
        return set(range(int(identity['episode_start']),int(identity['episode_end'])+1))
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    seasons=[meta['_season']] if meta.get('_season') else meta.get('_seasons',[])
    episodes=[x for s in seasons for x in s.get('episodes',[]) if x.get('air_date') and x['air_date']<=today]
    low=int(identity.get('episode_start') or 1);high=int(identity.get('episode_end') or identity.get('episode_start') or 10000)
    if not identity.get('season'):
        return {int(s['season_number'])*100000+int(x['episode_number']) for s in seasons
                if season_in_scope(identity,int(s.get('season_number',0))) for x in s.get('episodes',[])
                if x.get('air_date') and x['air_date']<=today and low<=int(x['episode_number'])<=high}
    return {int(x['episode_number']) for x in episodes if low<=int(x['episode_number'])<=high}


def sync_season_covers(emby,series_id,identity,force=False):
    """Virtual seasons have no folder; explicitly attach persisted local art."""
    import base64
    from .automation import settings
    if identity.get('media_type')!='tv' or not settings()['media_artwork']:return 0
    directory=config.ROOT/'metadata'/digest(asset_key(identity))
    seasons=emby.api('GET','/Shows/'+str(series_id)+'/Seasons',params={'Fields':'ImageTags'}).json().get('Items',[])
    count=0
    for season in seasons[:100]:
        number=int(season.get('IndexNumber',0))
        if identity.get('season') and number!=int(identity['season']):continue
        poster=directory/('season%02d-poster.jpg'%number)
        if not poster.is_file() or season.get('ImageTags',{}).get('Primary') and not force:continue
        poster=local_path(poster,[config.ROOT/'metadata'])
        if poster.stat().st_size>8*1024*1024:raise UpstreamError('季海报超出容量限制',permanent=True)
        emby.api('POST','/Items/'+str(season['Id'])+'/Images/Primary',headers={'Content-Type':'image/jpeg'},content=base64.b64encode(poster.read_bytes()))
        count+=1
    return count

def nfo(meta, identity, filename=None,size=0, *, rich=True, covers=True, people_enabled=False):
    kind='album' if identity.get('media_type')=='music' else 'movie' if identity.get('media_type')=='movie' else 'episodedetails' if filename else 'tvshow'
    root=ET.Element(kind)
    episode=file_episode(filename,identity) if filename else None
    pair=joined_episode.span(identity) if episode else None
    season_meta=meta.get('_season') or next((s for s in meta.get('_seasons',[]) if episode and s.get('season_number')==episode[0]),{})
    episode_meta=next((x for x in season_meta.get('episodes',[]) if episode and int(x.get('episode_number',0))==episode[1]),{})
    label=episode_meta.get('name') or (meta['_title']+' 第'+str(episode[1])+'集' if episode else meta['_title'])
    if pair:
        other=next((x for x in season_meta.get('episodes',[]) if int(x.get('episode_number',0))==pair[2]),{})
        label=label+' / '+(other.get('name') or '第'+str(pair[2])+'集')
    ET.SubElement(root,'title').text=label
    if rich:ET.SubElement(root,'plot').text=episode_meta.get('overview') or meta.get('overview','')
    original=meta.get('original_title') or meta.get('original_name')
    if original:ET.SubElement(root,'originaltitle').text=original
    date=episode_meta.get('air_date') or meta.get('release_date') or meta.get('first_air_date') or ''
    if date:
        ET.SubElement(root,'year').text=date[:4]
        ET.SubElement(root,'aired' if filename else 'premiered').text=date
    if rich and meta.get('vote_average') is not None:
        ET.SubElement(root,'rating').text=str(meta['vote_average'])
        ET.SubElement(root,'votes').text=str(meta.get('vote_count',0))
    for genre in meta.get('genres',[]) if rich else ():
        if genre.get('name'):ET.SubElement(root,'genre').text=genre['name']
    for company in meta.get('production_companies',[])[:8] if rich else ():
        if company.get('name'):ET.SubElement(root,'studio').text=company['name']
    for country in meta.get('production_countries',[]) if rich else ():
        if country.get('name'):ET.SubElement(root,'country').text=country['name']
    if size>0:ET.SubElement(root,'filesize').text=str(int(size))
    if people_enabled:
        from .people import set_nfo_cast
        set_nfo_cast(root,meta)
    if not filename and covers:
        ET.SubElement(root,'thumb',aspect='poster').text='poster.jpg'
    provider_id=episode_meta.get('id') if filename else identity['media_id']
    if provider_id:
        ET.SubElement(root,'uniqueid',type='MusicBrainzReleaseGroup' if identity.get('source')=='musicbrainz' else identity.get('source','tmdb'),default='true').text=str(provider_id)
    if episode:
        ET.SubElement(root,'season').text=str(episode[0])
        ET.SubElement(root,'episode').text=str(episode[1])
        if pair:ET.SubElement(root,'episodenumberend').text=str(pair[2])
    return ET.tostring(root,encoding='utf-8',xml_declaration=True)

def _reserve_stream(base,entry,content):
    """Keep offline versions' names reserved, even between hide and restore."""
    from psycopg.types.json import Jsonb
    rid=str(entry['id'])
    with db.tx() as c:
        saved=c.execute("SELECT * FROM resources WHERE id=%s FOR UPDATE",(rid,)).fetchone()
        if saved and (saved['retired_at'] or not saved['available'] or saved['labels'].get('content_changed')
                or saved['labels'].get('mapping_quarantine') or saved['size']!=entry['size']
                or (entry.get('provider_hash') and saved['provider_hash']!=entry['provider_hash'])):
            raise Deferred('映射已变化或正在恢复，暂缓生成播放文件',retry_after=60)
        for suffix in ('','.'+rid[:8],'.'+rid):
            candidate=base.with_name(base.stem+suffix+base.suffix)
            target=local_path(candidate,[config.ROOT/'library'],exists=False)
            c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,52))',(str(target),))
            if target.exists():
                if (not target.is_file() or target.stat().st_size>65536
                        or ('/internal/source/'+rid+'/').encode() not in target.read_bytes()):continue
            elif c.execute("""SELECT 1 FROM resources WHERE id<>%s AND labels?'library_path'
                    AND labels->>'library_path'=%s LIMIT 1""",(rid,str(target))).fetchone():continue
            atomic_write(target,content)
            if suffix:entry['name']=target.stem+Path(entry['name']).suffix
            if saved:
                c.execute("UPDATE resources SET labels=labels||%s WHERE id=%s",
                          (Jsonb({'library_path':str(target)}),rid))
            return target
        raise UpstreamError('本地播放路径存在其他版本，未覆盖原映射',permanent=True)


@tracked('organize')
def organize(job, files, meta):
    with _organize_guard(job):
        return _organize(job,files,meta)


@contextmanager
def _organize_guard(job):
    # Independent queue lanes may target episodes of the same show. Serialize
    # its file decisions and manifest merge across processes; crash closes flock.
    import fcntl
    identity=job['identity']
    key=':'.join(str(identity.get(k,'')) for k in ('library_id','source','media_id','media_type'))
    locks=local_path(config.ROOT/'metadata'/'_locks',[config.ROOT/'metadata'],exists=False)
    locks.mkdir(parents=True,exist_ok=True)
    fd=os.open(locks/(digest(key)+'.lock'),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'a') as guard:
        try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise Deferred('同一作品正在整理，稍后自动合并文件清单',retry_after=5)
        yield


def _file_images(art,identity,target,base,ep,*,missing_only=False):
    from . import artwork
    roles=artwork.presentation_roles(art,identity)
    def attach(image,path):
        if image and image.is_file() and not (missing_only and path.exists()):
            artwork.link_image(image,path)
    if identity['media_type']=='movie':
        # Emby ignores folder-wide art for some multi-movie directories.
        for role,suffix in artwork.MOVIE_ART_SUFFIXES.items():
            attach(roles.get(role),target.with_name(target.stem+suffix))
        if not (base/'backdrop.jpg').exists():attach(roles.get('Backdrop'),base/'backdrop.jpg')
    if identity['media_type']=='tv':
        attach(art/('S%02dE%04d.jpg'%ep),target.with_name(target.stem+'-thumb.jpg'))
        attach(roles['Backdrop'],base/'backdrop.jpg')


def _folder_images(art,identity,meta,base,rich,*,missing_only=False):
    from . import artwork
    def attach(image,path):
        if not (missing_only and path.exists()):artwork.link_image(image,path)
    poster=config.ROOT/'metadata'/digest(asset_key(identity))/'poster.jpg'
    if not poster.is_file() and art:poster=art/'poster.jpg'
    if poster.is_file():attach(poster,base/'poster.jpg')
    for season in ([meta['_season']] if meta.get('_season') else meta.get('_seasons',[])):
        number=int(season.get('season_number',0));saved=config.ROOT/'metadata'/digest(asset_key(identity))/('season%02d-poster.jpg'%number)
        if not saved.is_file():continue
        attach(saved,base/('season%02d-poster.jpg'%number))
        season_folder=base/('Season %02d'%number)
        if season_folder.is_dir():
            attach(saved,season_folder/'poster.jpg')
            if missing_only and (season_folder/'season.nfo').exists():continue
            detail=ET.Element('season');ET.SubElement(detail,'title').text=season.get('name') or '第'+str(number)+'季';ET.SubElement(detail,'seasonnumber').text=str(number)
            if rich:ET.SubElement(detail,'plot').text=season.get('overview') or meta.get('overview','')
            ET.SubElement(detail,'thumb',aspect='poster').text='poster.jpg'
            atomic_write(season_folder/'season.nfo',ET.tostring(detail,encoding='utf-8',xml_declaration=True))


def finish_proxy_artwork(job,meta):
    """Bind missing artwork to the exact saved STRM, never reorganize it."""
    from . import artwork,automation,playback_intake
    ctx=job['context'];identity=job['identity']
    if len(ctx['files'])!=1 or len(ctx['organized'])!=1:
        raise UpstreamError('待补图文件与整理路径数量不一致，等待核实',permanent=True)
    entry=ctx['files'][0]
    target=local_path(ctx['organized'][0],[config.ROOT/'library'],exists=False)
    ep=(int(identity['season']),int(identity['episode'])) if identity['media_type']=='tv' else None
    base=target.parent
    if ep and base.name=='Season %02d'%ep[0]:base=base.parent
    def validate():
        with db.tx() as c:
            row=c.execute("""SELECT * FROM resources WHERE id=%s AND available AND retired_at IS NULL
                AND verified_at IS NOT NULL AND missing_since IS NULL AND (expires_at IS NULL OR expires_at>now())
                AND NOT labels ?| array['content_changed','mapping_quarantine','invalid_media']""",(entry['id'],)).fetchone()
        if (not row or row['labels'].get('library_path')!=str(target)
                or str(row['connector_id'])!=str(entry.get('connector_id')) or row['size']!=entry['size']
                or row['provider_hash']!=entry.get('provider_hash','') or asset_key(row['identity'])!=asset_key(identity)
                or row['identity'].get('library_id')!=identity.get('library_id')
                or target.suffix.lower()!='.strm' or not target.is_file() or target.stat().st_size>65536
                or ('/internal/source/'+str(entry['id'])+'/').encode() not in target.read_bytes()):
            raise UpstreamError('待补图的媒体版本或整理路径已变化，未覆盖现有文件',permanent=True)
    with _organize_guard(job):
        validate()
        cfg=automation.settings()
        if not cfg['media_artwork']:return
        art=artwork.prepare(meta,identity,entry)
        playback_intake.checkpoint()
        validate()
        _file_images(art,identity,target,base,ep,missing_only=True)
        _folder_images(art,identity,meta,base,cfg['rich_metadata'],missing_only=True)


def _organize(job,files,meta):
    identity=job['identity']
    folder=safe_name(meta['_title'])+' ['+identity.get('source','tmdb')+'id='+str(identity['media_id'])+']'
    from . import libraries,artwork,automation,playback_intake
    settings=automation.settings()
    rich,covers=settings['rich_metadata'],settings['media_artwork']
    people_enabled=settings['people_images']
    base=libraries.location(identity,meta,folder)
    context=job.get('context')
    later=covers and playback_intake.active.get()=='proxy'
    new_episode_folders=[]
    if context is not None and identity['media_type']=='tv' and not (base/'tvshow.nfo').is_file():
        new_episode_folders.append(str(base))
    base.mkdir(parents=True,exist_ok=True)
    paths=[]
    for entry in files:
        filename=safe_name(entry['name'])
        if identity['media_type']=='tv':
            ep=file_episode(filename,identity)
            if not ep or (identity.get('season') and ep[0]!=int(identity['season'])):
                raise UpstreamError('剧集文件没有明确的季集标记，需人工整理',permanent=True)
        season_dir=base/('Season %02d'%ep[0]) if identity['media_type']=='tv' else base
        if context is not None and identity['media_type']=='tv' and not season_dir.is_dir() and str(season_dir) not in new_episode_folders:
            new_episode_folders.append(str(season_dir))
        target=base/filename if (base/filename).exists() or (base/filename).with_suffix('.strm').exists() else season_dir/filename
        with db.tx() as c:saved=c.execute('SELECT labels,emby_item_id,verified_at FROM resources WHERE id=%s',(entry['id'],)).fetchone()
        existing=(saved or {}).get('labels',{}).get('library_path')
        if existing and Path(existing).is_relative_to(base):
            existing=local_path(existing,[config.ROOT/'library'],exists=False)
            target=existing
        if entry.get('connector_id'):
            target=target.with_suffix('.strm')
            reuse=bool(existing and saved['emby_item_id'] and saved['verified_at'] and saved['labels'].get('replica_of') and target.is_file())
            # 网关内部源入口不会发布到管理域名。原始客户端仍先走旧后台鉴权。
            from .security import unseal
            import hmac, hashlib
            secret=unseal(db.setting('gateway_secret','')).get('token','')
            if len(secret)<32:
                raise UpstreamError('内部网关尚未绑定',permanent=True)
            sig=hmac.new(secret.encode(),entry['id'].encode(),hashlib.sha256).hexdigest()
            from urllib.parse import quote
            if not reuse:
                content=('http://lite:8080/media/internal/source/'+entry['id']+'/'+quote(filename,safe='')+'?sig='+sig+'\n').encode()
                target=_reserve_stream(target,entry,content)
        else:
            source=local_path(entry['path'],[config.ROOT/'downloads',config.ROOT/'library'])
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists() and not source.samefile(target):
                # Distinct encodes can have the same normalized title and quality.
                # A local entry must never be mapped to another version's bytes.
                target=target.with_name(target.stem+'.'+entry['id'][:8]+target.suffix)
                entry['name']=target.name
            target=local_path(target,[config.ROOT/'library'],exists=False)
            try:os.link(source,target)  # 保留独立保种源。
            except FileExistsError:
                if not source.samefile(target):
                    raise UpstreamError('目标路径已被其他媒体版本占用，原文件保留',permanent=True)
        atomic_write(target.with_suffix('.nfo'),nfo(meta,identity,filename if identity['media_type']=='tv' else None,int(entry.get('size',0)),rich=rich,covers=covers,people_enabled=people_enabled))
        art_identity=dict(identity)
        if identity['media_type']=='tv':
            for key in ('episode_start','episode_end'):art_identity.pop(key,None)
            art_identity.update(season=ep[0],episode=ep[1])
        art=artwork.prepare(meta,art_identity,entry)
        if covers and not later:
            _file_images(art,art_identity,target,base,ep if identity['media_type']=='tv' else None)
        paths.append(str(target))
        with db.tx() as c:
            c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(__import__('psycopg.types.json',fromlist=['Jsonb']).Jsonb({'library_path':str(target),'metadata_path':str(art),'category':libraries.classify(identity,meta)}),entry['id']))
    atomic_write(base/('album.nfo' if identity['media_type']=='music' else 'movie.nfo' if identity['media_type']=='movie' else 'tvshow.nfo'),nfo(meta,identity,size=sum(int(f['size']) for f in files) if identity['media_type']=='movie' else 0,rich=rich,covers=covers,people_enabled=people_enabled))
    if covers and not later:_folder_images(art if paths else None,identity,meta,base,rich)
    manifest=base/'resource-manifest.json';previous=json.loads(manifest.read_text(encoding='utf-8')).get('files',[]) if manifest.is_file() else []
    merged={f.get('id') or f['name']:f for f in previous}
    merged.update({f['id']:{'id':f['id'],'name':f['name'],'size':int(f['size']),'labels':quality(f['name'])} for f in files})
    atomic_write(manifest,json.dumps({'identity':{k:v for k,v in identity.items() if k not in ('episode','joined_through')},'files':list(merged.values())},ensure_ascii=False,indent=2).encode())
    from . import subtitles
    for entry in files:subtitles.enqueue(uuid.UUID(entry['id']))
    if new_episode_folders:context['new_episode_folders']=new_episode_folders
    if later:context['artwork_when_idle']=True
    return paths

def cleanup(job, source, remote, resource_id, adapter):
    """校验回执先落库；硬链接、保种源和路径异常一律保留。"""
    p=local_path(source,[config.ROOT/'staging'])
    info=p.stat()
    if job['policy'].get('retain_seeding',True) and job['context'].get('seeding'):
        copy=next((f for f in job['context'].get('files',[]) if f.get('staging')==str(p) and f.get('source')),None)
        if not copy:return 'retained_seeding'
        original=local_path(copy['source'],[config.ROOT/'downloads',config.ROOT/'staging'])
        if os.path.samefile(original,p) or original.stat().st_size!=info.st_size:return 'retained_seeding'
    if info.st_nlink!=1:
        return 'retained_hardlink'
    if time.time()-info.st_mtime<30:
        raise UpstreamError('暂存文件仍在变化，延后安全清理')
    remote_info=adapter.stat(remote)
    if int(remote_info.get('size',-1))!=info.st_size or remote_info.get('is_dir'):
        raise UpstreamError('远端文件校验失败，保留本地文件')
    with db.tx() as c:
        resource=c.execute('SELECT * FROM resources WHERE id=%s AND available AND verified_at IS NOT NULL',(resource_id,)).fetchone()
        if not resource or resource['size']!=info.st_size:
            raise UpstreamError('资源映射尚未持久化，保留本地文件')
        meta=config.ROOT/'metadata'/digest(asset_key(job['identity']))/'metadata.json'
        if not meta.exists():
            raise UpstreamError('元数据尚未持久化，保留本地文件')
        proof={'size':info.st_size,'mtime_ns':info.st_mtime_ns,'inode':info.st_ino,'device':info.st_dev,
               'remote':remote,'resource_id':str(resource_id),'metadata':digest(meta.read_text(encoding='utf-8'))}
        from psycopg.types.json import Jsonb
        c.execute("INSERT INTO cleanup_receipts(job_id,path,proof) VALUES(%s,%s,%s) ON CONFLICT(job_id,path) DO NOTHING",(job['id'],str(p),Jsonb(proof)))
    # 删除前再次检查同一 inode/mtime/size；不遍历目录，也不触碰下载/保种目录。
    now=p.stat()
    if (now.st_ino,now.st_dev,now.st_size,now.st_mtime_ns,now.st_nlink)!=(info.st_ino,info.st_dev,info.st_size,info.st_mtime_ns,1):
        raise UpstreamError('文件在安全清理前发生变化')
    p.unlink()
    with db.tx() as c:
        c.execute("UPDATE cleanup_receipts SET state='deleted',completed_at=now() WHERE job_id=%s AND path=%s",(job['id'],str(p)))
    return 'deleted'
