"""Public, session-bound stream references for native Emby media sources."""
import re
import time
from urllib.parse import unquote,urlencode,urlsplit
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from . import db
from .security import seal,unseal

ITEM=r'[A-Za-z0-9_-]{1,100}'
EXTENSIONS=('mkv','mp4','m4v','avi','mov','ts','m2ts','vob','webm','mpg','mpeg','wmv','asf','flv','flac','mp3','m4a','aac','wav','ogg','opus','alac','aiff','ape','dsf')
AUDIO=frozenset(('flac','mp3','m4a','aac','wav','ogg','opus','alac','aiff','ape','dsf'))
ORIGINAL=re.compile(r'(Videos?|Audio)/('+ITEM+r')/(?:stream|original)(?:\.('+'|'.join(EXTENSIONS)+r'))?|Items/('+ITEM+r')/Download|Audio/('+ITEM+r')/universal',re.I)
SUBTITLE=re.compile(r'(?:Videos?|Items)/('+ITEM+r')/('+ITEM+r')/Subtitles/(\d{1,5})(?:/\d{1,19})?/Stream\.(srt|vtt|ass|ssa|sub|idx|sup|ttml|smi)',re.I)
SUBTITLE_EXT={'subrip':'srt','srt':'srt','webvtt':'vtt','vtt':'vtt','ass':'ass','ssa':'ssa','vobsub':'sub','pgssub':'sup','microdvd':'sub'}
PLAYBACK_INFO=re.compile(r'Items/('+ITEM+r')/PlaybackInfo',re.I)
ITEM_DETAILS=re.compile(r'(?:Users/'+ITEM+r'/)?Items/(?!Resume\Z)('+ITEM+r')',re.I)
NATIVE_ITEM_ID=r'(?:[0-9]{1,20}|[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})'
USER_ITEM_ALIAS=re.compile(r'Items/('+NATIVE_ITEM_ID+r')',re.I)
USER_RESUME=re.compile(r'(?:Users/('+ITEM+r')/)?Items/Resume/*',re.I)
SIMILAR_ITEMS=re.compile(r'(?:(?:Items|Shows|Movies|Trailers)/'+ITEM+r'|Users/('+ITEM+r')/Items/('+ITEM+r'))/Similar/?',re.I)
MOVIE_RECOMMENDATIONS=re.compile(r'Movies/Recommendations/?',re.I)
APPENDED_URL=re.compile(r'(?:emby)?(https?):/{1,2}([^/]+)(/.*)',re.I)
NAMED_STREAM=re.compile(r'/emby/line/([a-z][a-z0-9-]{1,29})/(.+)')
STREAM_FIELDS=frozenset(('Type','Index','Codec','Profile','Level','Language','DisplayTitle','Title',
    'Width','Height','BitRate','BitDepth','PixelFormat','ColorSpace','ColorTransfer','ColorPrimaries',
    'RealFrameRate','AverageFrameRate','VideoRange','VideoRangeType','AspectRatio','IsInterlaced',
    'Channels','ChannelLayout','SampleRate','IsDefault','IsForced','IsExternal','IsTextSubtitleStream'))


def has_primary_track(tracks, *, audio=False):
    return any(track.get('Type')==('Audio' if audio else 'Video') and track.get('Codec')
               for track in tracks or [])


def complete_tracks(native,verified, *, audio=False):
    """Restore verified embedded tracks when Emby only reports sidecar subtitles."""
    native=native or []
    if has_primary_track(native,audio=audio) or not has_primary_track(verified,audio=audio):
        return native,{}
    merged=[dict(track) for track in verified]
    used={track['Index'] for track in merged}
    next_index=max(used,default=-1)+1
    aliases={}
    for track in native:
        if track.get('Type')!='Subtitle' or not track.get('IsExternal') or not isinstance(track.get('Index'),int):continue
        native_index=track['Index']
        projected=native_index
        if projected in used:
            while next_index in used:next_index+=1
            projected=next_index
        used.add(projected)
        aliases[projected]=native_index
        merged.append(dict(track,Index=projected))
    return merged,aliases


def hide_chapters(value):
    if isinstance(value,list):
        for item in value:hide_chapters(item)
    elif isinstance(value,dict):
        for key in ('Chapters','ChapterImages','ChapterImageTags'):value.pop(key,None)
        for key in ('Items','SearchHints','MediaSources','Recommendations'):hide_chapters(value.get(key))
    return value


def source_anchor(source,resource,*,legacy=False):
    """True for the exact Lite STRM target, None for native paths, False for other URLs."""
    path=source.get('Path') or ''
    if not isinstance(path,str):return False
    if path.startswith('/') and not path.startswith('//') and '/internal/source/' not in path:return None
    if not path:return None
    labels=resource.get('labels') or {}
    anchor=labels.get('strm_anchor') or labels.get('replica_of') or resource.get('id')
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',str(anchor)):return False
    try:url=urlsplit(path)
    except ValueError:return False
    if url.scheme!='http' or url.fragment:return False
    if legacy and (url.netloc,url.path) in {
            ('local','/'+str(anchor)),('jianwei-scheduler','/internal/source/'+str(anchor))}:return True
    if url.netloc!='lite:8080':return False
    prefix='/media/internal/source/'+str(anchor)+'/'
    if not url.path.startswith(prefix):return False
    name=unquote(url.path[len(prefix):])
    return name not in ('','.','..') and not re.search(r'[/\\\x00-\x1f]',name)


def mapped_source(sources,native,resource,*,repair=False):
    """A matching parent path cannot authorize an unrelated or ambiguous version."""
    matches=[s for s in sources if s.get('Path')==native or source_anchor(s,resource,legacy=repair) is True
             or (not repair and len(sources)==1 and not s.get('Path'))]
    if len(matches)!=1:return None
    selected=matches[0]
    if sum(s.get('Id')==selected.get('Id') for s in sources)!=1:return None
    return selected


def probe_source(sources,resource):
    """Only a unique matching STRM with an exact length can replace a provisional native ID."""
    from .disc import projection
    expected=resource['emby_source_id']
    candidates=[]
    for source in sources:
        anchor=source_anchor(source,resource)
        if expected and source.get('Id')==expected:
            if anchor is False:return None
            candidates.append(source)
        elif anchor is True:
            candidates.append(source)
    if len(candidates)!=1:return None
    source=candidates[0]
    if not isinstance(source.get('Id'),str) or not re.fullmatch(ITEM,source['Id']):return None
    if sum(s.get('Id')==source['Id'] for s in sources)!=1:return None
    if source['Id']!=expected:
        view=projection(resource)
        if source.get('Size')!=(view['length'] if view else resource['size']):return None
    return source


def verified_probe(source,resource):
    """Keep bounded, portable track data from a successful native probe."""
    from .disc import projection
    if resource.get('id') and source_anchor(source,resource) is False:return {}
    view=projection(resource)
    if source.get('Size') and source['Size']!=(view['length'] if view else resource['size']):
        return {}
    streams=[]
    for row in (source.get('MediaStreams') or [])[:64]:
        if (row.get('IsExternal') or row.get('Type') not in ('Video','Audio','Subtitle')
                or not isinstance(row.get('Index'),int) or not row.get('Codec')):
            continue
        streams.append({key:value for key,value in row.items() if key in STREAM_FIELDS
                        and isinstance(value,(str,int,float,bool)) and len(str(value))<=256})
    audio=str(resource.get('path','')).rsplit('.',1)[-1].lower() in AUDIO
    if not has_primary_track(streams,audio=audio):
        return {}
    return {'source':str(source['Id']),'bytes':resource['size'],'hash':resource['provider_hash'] or '',
            'streams':streams}


def stored_tracks(item,sources):
    if not item or not sources:
        return {}
    return {source:facts['tracks'] for source,facts in source_facts({item:set(sources)}).get(item,{}).items()
            if facts.get('tracks')}


def source_facts(items):
    """Use only exact, available mappings for cold STRM sources and recorded tracks."""
    if not items:return {}
    sources={source for values in items.values() for source in values}
    if not sources:return {}
    from .disc import projection
    with db.tx() as c:
        rows=c.execute("""SELECT emby_item_id,emby_source_id,path,size,provider_hash,connector_id,
            jsonb_build_object('disc_stream',labels->'disc_stream') AS labels,
            CASE WHEN labels#>>'{playback_tracks,source}'=emby_source_id
                AND labels#>>'{playback_tracks,bytes}'=size::text
                AND labels#>>'{playback_tracks,hash}'=coalesce(provider_hash,'')
                THEN labels#>'{playback_tracks,streams}' END AS tracks
          FROM resources WHERE emby_item_id=ANY(%s) AND emby_source_id=ANY(%s)
            AND available AND verified_at IS NOT NULL AND retired_at IS NULL AND NOT labels?'invalid_media'
            AND (expires_at IS NULL OR expires_at>now())
            AND labels->>'content_changed' IS DISTINCT FROM 'true'
            AND labels->>'library_detached' IS DISTINCT FROM 'true'
          ORDER BY updated_at""",(list(items),list(sources))).fetchall()
    result={}
    for row in rows:
        item,source=row['emby_item_id'],row['emby_source_id']
        if source not in items.get(item,()):continue
        facts=result.setdefault(item,{}).setdefault(source,{})
        if row['tracks']:facts['tracks']=row['tracks']
        if row['connector_id']:
            view=projection(row)
            ext=view['extension'] if view else row['path'].rsplit('.',1)[-1].lower()
            if ext in EXTENSIONS:
                facts.update(container=ext,size=view['length'] if view else row['size'])
    return result


def incomplete_sources(data,requested=''):
    items={}
    def walk(value):
        if isinstance(value,list):
            for item in value:walk(item)
        elif isinstance(value,dict):
            item=str(value.get('Id') or requested)
            if item:
                for s in value.get('MediaSources') or []:
                    container=str(s.get('Container') or '').lower()
                    audio=value.get('Type')=='Audio' or container in AUDIO
                    if s.get('Id') and (container in ('','strm') or not has_primary_track(s.get('MediaStreams'),audio=audio)):
                        items.setdefault(item,set()).add(s['Id'])
            for key in ('Items','SearchHints','Recommendations'):walk(value.get(key))
    walk(data)
    return items


def remove_unavailable(data, requested=''):
    """Omit dead Lite mappings while the native library processes file updates."""
    items=set()
    sources=set()

    def collect(value):
        if isinstance(value,list):
            for row in value:collect(row)
        elif isinstance(value,dict):
            item=str(value.get('ItemId') or value.get('Id') or requested)
            if item:items.add(item)
            for source in value.get('MediaSources') or []:
                if source.get('Id'):sources.add(str(source['Id']))
                if source.get('ItemId'):items.add(str(source['ItemId']))
            for key in ('Items','SearchHints','Recommendations'):collect(value.get(key))

    collect(data)
    if not items:return data
    with db.tx() as c:
        rows=c.execute("""WITH states AS (SELECT emby_item_id,emby_source_id,
            (available AND retired_at IS NULL AND (expires_at IS NULL OR expires_at>now())
                AND labels->>'content_changed' IS DISTINCT FROM 'true'
                AND labels->>'library_detached' IS DISTINCT FROM 'true'
                AND NOT labels?'invalid_media'
                AND (NOT labels?'disc_image' OR coalesce((SELECT value->>'mode' FROM settings WHERE key='disc_policy'),'process')='process')) AS playable
            FROM resources WHERE emby_source_id<>'' AND (emby_item_id=ANY(%s) OR emby_source_id=ANY(%s))
            UNION ALL SELECT emby_item_id,emby_source_id,false FROM resource_deletions
              WHERE state='completed' AND emby_item_id<>'' AND emby_item_id=ANY(%s))
            SELECT emby_item_id,emby_source_id,bool_or(playable) AS playable FROM states GROUP BY 1,2""",
            (list(items),list(sources),list(items))).fetchall()
    dead={(r['emby_item_id'],r['emby_source_id']) for r in rows if not r['playable']}
    if not dead:return data
    dead_items={item for item,_ in dead}-{r['emby_item_id'] for r in rows if r['playable']}
    live_sources={r['emby_source_id'] for r in rows if r['playable']}
    dead_sources={source for _,source in dead}-live_sources

    def prune(value):
        if isinstance(value,list):return [filtered for row in value if (filtered:=prune(row)) is not None]
        if not isinstance(value,dict):return value
        item=str(value.get('ItemId') or value.get('Id') or requested)
        original=value.get('MediaSources') or []
        if original:
            filtered=[s for s in original if (str(s.get('ItemId') or item),str(s.get('Id'))) not in dead
                      and str(s.get('Id')) not in dead_sources]
            if len(filtered)!=len(original):
                if not filtered and item in dead_items:return None
                value['MediaSources']=filtered
                if 'MediaSourceCount' in value:value['MediaSourceCount']=len(filtered)
                if value.get('MediaStreams') and filtered:value['MediaStreams']=filtered[0].get('MediaStreams',[])
        elif item in dead_items:return None
        for key in ('Items','SearchHints','Recommendations'):
            if isinstance(value.get(key),(dict,list)):
                prior=value[key]
                value[key]=prune(prior)
                if isinstance(prior,list) and value.get('TotalRecordCount')==len(prior):
                    value['TotalRecordCount']=len(value[key])
        return value

    return prune(data)


def private_path(value):
    if not isinstance(value,str):return False
    try:url=urlsplit(value)
    except ValueError:return False
    return (url.scheme=='http' and url.hostname=='lite' and url.path.startswith('/media/internal/source/'))


def playback_url(request,prefix,item,source,token, *, audio=False):
    sid=str(source.get('Id') or '')
    if not re.fullmatch(ITEM,item) or not re.fullmatch(ITEM,sid):return '',''
    # A media extension can make a CDN turn a metadata HEAD into a full
    # origin GET. The container is already carried in the native response.
    raw_path='/'+('Audio' if audio else 'Videos')+'/'+item+'/stream'
    address=prefix.rstrip('/')+raw_path
    origin=request.url
    claim={'purpose':'emby-stream-v1','host':origin.netloc.lower(),'path':address.lower(),
           'source':sid,'token':token,'until':int(time.time())+3600}
    def query(value):return urlencode({'Static':'true','MediaSourceId':sid,'jw_stream':seal(value)})
    canonical=query(claim)
    relative=query(claim|{'relative':True}) if prefix.startswith('/emby/line/') else canonical
    return f'{origin.scheme}://{origin.netloc}{address}?{canonical}',f'{raw_path}?{relative}'


def recover_appended_url(path,prefix,request):
    """Recover an older client that appended an absolute source to its base."""
    appended=APPENDED_URL.fullmatch(path)
    if not appended:
        return path
    scheme,host,address=appended.groups()
    if scheme.lower()!=request.url.scheme or host.lower()!=request.url.netloc.lower() or not address.startswith(prefix):
        raise HTTPException(403,'播放地址与当前域名或线路不匹配')
    original=address[len(prefix):]
    if not (ORIGINAL.fullmatch(original) or SUBTITLE.fullmatch(original)):
        raise HTTPException(403,'此播放地址不指向原文件或字幕')
    return original


def stream_reference(request,path):
    references=[v for k,v in request.query_params.multi_items() if k.casefold()=='jw_stream']
    if not references:return None
    subtitle=SUBTITLE.fullmatch(path)
    if not (ORIGINAL.fullmatch(path) or subtitle) or request.method not in ('GET','HEAD') or len(references)!=1 or len(references[0])>4096:
        raise HTTPException(403,'播放引用仅可用于原文件或字幕读取')
    try:claim=unseal(references[0])
    except (InvalidToken,ValueError,TypeError):claim={}
    purpose,source=('emby-subtitle-v1',subtitle[2]) if subtitle else ('emby-stream-v1',query_source(request))
    if (claim.get('purpose')!=purpose or not claim.get('token')
        or not time.time()<=claim.get('until',0)<=time.time()+3600
        or claim.get('host')!=request.url.netloc.lower()
        or claim.get('source')!=source):
        raise HTTPException(403,'播放引用已过期或与线路、文件版本不匹配')
    return claim


def recover_relative_line(reference,path):
    # Some clients resolve a leading slash against the host, dropping the
    # configured line. Only the separate, signed DirectStreamUrl can do that.
    if not reference or reference.get('relative') is not True:return None
    named=NAMED_STREAM.fullmatch(reference.get('path',''))
    if named and named[2]==path.lower():return named[1]


def restore_token(request,prefix,path,token,reference=None):
    if reference is None:reference=stream_reference(request,path)
    if reference is None:return token
    if reference.get('path')!=(prefix+path).lower() or token and token!=reference['token']:
        raise HTTPException(403,'播放引用已过期或与线路、文件版本不匹配')
    return reference['token']


def query_source(request):
    values={v for k,v in request.query_params.multi_items() if k.casefold()=='mediasourceid' and v}
    if len(values)>1:raise HTTPException(400,'重复指定了不同播放版本')
    return next(iter(values),'')


def subtitle_tracks(tracks,request,prefix,item,source,token):
    for track in tracks or []:
        if track.get('Type')!='Subtitle' or not track.get('IsExternal'):continue
        track.pop('Path',None)
        track.pop('DeliveryUrl',None)
        codec=SUBTITLE_EXT.get(str(track.get('Codec','')).lower())
        index=track.get('Index')
        if not codec or not isinstance(index,int) or not 0<=index<=99999 or not re.fullmatch(ITEM,item) or not re.fullmatch(ITEM,source):
            continue
        path=f'Videos/{item}/{source}/Subtitles/{index}/Stream.{codec}'
        proof=seal({'purpose':'emby-subtitle-v1','host':request.url.netloc.lower(),'path':(prefix+path).lower(),
                    'source':source,'token':token,'until':int(time.time())+3600,'relative':True})
        query=urlencode({'jw_stream':proof})
        track.update(DeliveryMethod='External',DeliveryUrl=f'/{path}?{query}',IsExternalUrl=True,
                     Path=f'{request.url.scheme}://{request.url.netloc}{prefix}{path}?{query}')


def personal_read(path,params,user_id):
    """Route short Emby item URLs to the authenticated user's native data."""
    similar=SIMILAR_ITEMS.fullmatch(path)
    if similar or MOVIE_RECOMMENDATIONS.fullmatch(path):
        if similar and similar[1] and similar[1]!=user_id:
            raise HTTPException(403,'推荐列表的账号与当前登录不一致')
        if any(k.casefold()=='userid' and v and v!=user_id for k,v in params):
            raise HTTPException(403,'推荐列表的账号与当前登录不一致')
        native_path='Items/'+similar[2]+'/Similar' if similar and similar[2] else path.rstrip('/')
        return native_path,[(k,v) for k,v in params if k.casefold()!='userid']+[('UserId',user_id)]
    alias=USER_ITEM_ALIAS.fullmatch(path)
    resume=USER_RESUME.fullmatch(path)
    if not alias and not resume:
        return path,params
    if resume and resume[1] and resume[1]!=user_id:
        raise HTTPException(403,'媒体进度请求的账号不一致')
    if any(k.casefold()=='userid' and v and v!=user_id for k,v in params):
        raise HTTPException(403,'媒体进度请求的账号不一致')
    params=[(k,v) for k,v in params if k.casefold()!='userid']
    if resume:
        path='Items/Resume'
        supplied={k.casefold() for k,_ in params}
        defaults=(('Recursive','true'),('EnableUserData','true'),('MediaTypes','Video,Audio'))
        params.extend((key,value) for key,value in defaults if key.casefold() not in supplied)
    return 'Users/'+user_id+'/'+path,params


def project(data,request,prefix,token,requested='',playback=False,facts_by_item=None):
    """Keep native IDs and media metadata, replacing internal stream addresses."""
    def walk(value):
        if isinstance(value,list):
            for row in value:walk(row)
            return
        if not isinstance(value,dict):return
        item=str(value.get('Id') or requested)
        known=(facts_by_item or {}).get(item,{})
        sources=value.get('MediaSources') or []
        for source in sources:
            managed=private_path(source.get('Path')) or private_path(value.get('Path'))
            if not managed and not playback:continue
            facts=known.get(source.get('Id'),{})
            if facts.get('container') and str(source.get('Container') or '').lower() in ('','strm'):
                source.update(Container=facts['container'],Size=facts['size'])
            audio=value.get('Type')=='Audio' or str(source.get('Container','')).lower() in AUDIO
            public,direct=playback_url(request,prefix,item,source,token,audio=audio)
            for key in ('ProbePath','ProbeProtocol','EncoderPath','TranscodingUrl','TranscodingContainer','TranscodingSubProtocol'):
                source.pop(key,None)
            source['SupportsTranscoding']=False
            if public:
                source.update(Path=public,DirectStreamUrl=direct,Protocol='Http',IsRemote=True,
                              SupportsDirectPlay=True,SupportsDirectStream=True)
                if facts.get('tracks') and not has_primary_track(source.get('MediaStreams'),audio=audio):
                    merged,_=complete_tracks(source.get('MediaStreams'),facts['tracks'],audio=audio)
                    source['MediaStreams']=merged
                    if len(sources)==1:value['MediaStreams']=[dict(track) for track in merged]
                    audio_indexes=[track['Index'] for track in merged if track.get('Type')=='Audio']
                    if audio_indexes and source.get('DefaultAudioStreamIndex') not in audio_indexes:
                        source['DefaultAudioStreamIndex']=audio_indexes[0]
                subtitle_tracks(source.get('MediaStreams'),request,prefix,item,str(source.get('Id') or ''),token)
            else:
                source.pop('DirectStreamUrl',None)
                source.pop('Path',None)
                source.update(SupportsDirectPlay=False,SupportsDirectStream=False)
        if private_path(value.get('Path')):value['Path']=''
        if len(sources)==1:
            subtitle_tracks(value.get('MediaStreams'),request,prefix,item,str(sources[0].get('Id') or ''),token)
        for key in ('Items','SearchHints','Recommendations'):walk(value.get(key))
    walk(data)
    hide_chapters(data)
    return data
