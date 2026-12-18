"""Public, session-bound stream references for native Emby media sources."""
import re
import time
from urllib.parse import urlencode,urlsplit
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from . import db
from .security import seal,unseal

ITEM=r'[A-Za-z0-9_-]{1,100}'
EXTENSIONS=('mkv','mp4','m4v','avi','mov','ts','m2ts','webm','mpg','mpeg','wmv','asf','flv','flac','mp3','m4a','aac','wav','ogg','opus','alac','aiff','ape')
AUDIO=frozenset(('flac','mp3','m4a','aac','wav','ogg','opus','alac','aiff','ape'))
ORIGINAL=re.compile(r'(Videos?|Audio)/('+ITEM+r')/(?:stream|original)(?:\.('+'|'.join(EXTENSIONS)+r'))?|Items/('+ITEM+r')/Download|Audio/('+ITEM+r')/universal',re.I)
SUBTITLE=re.compile(r'(?:Videos?|Items)/('+ITEM+r')/('+ITEM+r')/Subtitles/(\d{1,5})(?:/\d{1,19})?/Stream\.(srt|vtt|ass|ssa|sub|idx|sup|ttml|smi)',re.I)
SUBTITLE_EXT={'subrip':'srt','srt':'srt','webvtt':'vtt','vtt':'vtt','ass':'ass','ssa':'ssa','vobsub':'sub','pgssub':'sup','microdvd':'sub'}
PLAYBACK_INFO=re.compile(r'Items/('+ITEM+r')/PlaybackInfo',re.I)
ITEM_DETAILS=re.compile(r'(?:Users/'+ITEM+r'/)?Items/('+ITEM+r')',re.I)
NATIVE_ITEM_ID=r'(?:[0-9]{1,20}|[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})'
USER_ITEM_ALIAS=re.compile(r'Items/(Resume|'+NATIVE_ITEM_ID+r')',re.I)
USER_RESUME=re.compile(r'Users/('+ITEM+r')/Items/Resume',re.I)
SIMILAR_ITEMS=re.compile(r'(?:(?:Items|Shows|Movies|Trailers)/'+ITEM+r'|Users/('+ITEM+r')/Items/('+ITEM+r'))/Similar/?',re.I)
MOVIE_RECOMMENDATIONS=re.compile(r'Movies/Recommendations/?',re.I)
APPENDED_URL=re.compile(r'(?:emby)?(https?):/{1,2}([^/]+)(/.*)',re.I)
NAMED_STREAM=re.compile(r'/emby/line/([a-z][a-z0-9-]{1,29})/(.+)')
STREAM_FIELDS=frozenset(('Type','Index','Codec','Profile','Level','Language','DisplayTitle','Title',
    'Width','Height','BitRate','BitDepth','PixelFormat','ColorSpace','ColorTransfer','ColorPrimaries',
    'RealFrameRate','AverageFrameRate','VideoRange','VideoRangeType','AspectRatio','IsInterlaced',
    'Channels','ChannelLayout','SampleRate','IsDefault','IsForced','IsExternal','IsTextSubtitleStream'))


def verified_probe(source,resource):
    """Keep bounded, portable track data from a successful native probe."""
    if source.get('Size') and source['Size']!=resource['size']:
        return {}
    streams=[]
    for row in (source.get('MediaStreams') or [])[:64]:
        if (row.get('IsExternal') or row.get('Type') not in ('Video','Audio','Subtitle')
                or not isinstance(row.get('Index'),int) or not row.get('Codec')):
            continue
        streams.append({key:value for key,value in row.items() if key in STREAM_FIELDS
                        and isinstance(value,(str,int,float,bool)) and len(str(value))<=256})
    if not any(x['Type'] in ('Video','Audio') for x in streams):
        return {}
    return {'source':str(source['Id']),'bytes':resource['size'],'hash':resource['provider_hash'] or '',
            'streams':streams}


def stored_tracks(item,sources):
    if not item or not sources:
        return {}
    with db.tx() as c:
        rows=c.execute("""SELECT emby_source_id,labels->'playback_tracks' AS probe
          FROM resources WHERE emby_item_id=%s AND emby_source_id=ANY(%s)
            AND available AND verified_at IS NOT NULL AND retired_at IS NULL
            AND (expires_at IS NULL OR expires_at>now()) AND labels?'playback_tracks'
            AND labels#>>'{playback_tracks,source}'=emby_source_id
            AND labels#>>'{playback_tracks,bytes}'=size::text
            AND labels#>>'{playback_tracks,hash}'=coalesce(provider_hash,'')
          ORDER BY updated_at""",(item,list(sources))).fetchall()
    return {row['emby_source_id']:row['probe']['streams'] for row in rows}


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
    expected=user_id if alias else resume[1]
    if any(k.casefold()=='userid' and v and v!=expected for k,v in params):
        raise HTTPException(403,'媒体进度请求的账号不一致')
    params=[(k,v) for k,v in params if k.casefold()!='userid']
    if alias:
        path='Users/'+user_id+'/'+path
    if path.casefold().endswith('/resume'):
        supplied={k.casefold() for k,_ in params}
        defaults=(('Recursive','true'),('EnableUserData','true'),('MediaTypes','Video,Audio'))
        params.extend((key,value) for key,value in defaults if key.casefold() not in supplied)
    return path,params


def project(data,request,prefix,token,requested='',playback=False,tracks=None):
    """Keep native IDs and media metadata, replacing internal stream addresses."""
    def walk(value):
        if isinstance(value,list):
            for row in value:walk(row)
            return
        if not isinstance(value,dict):return
        item=str(value.get('Id') or requested)
        sources=value.get('MediaSources') or []
        for source in sources:
            managed=private_path(source.get('Path')) or private_path(value.get('Path'))
            if not managed and not playback:continue
            public,direct=playback_url(request,prefix,item,source,token,
                                      audio=value.get('Type')=='Audio' or str(source.get('Container','')).lower() in AUDIO)
            for key in ('ProbePath','ProbeProtocol','EncoderPath','TranscodingUrl','TranscodingContainer','TranscodingSubProtocol'):
                source.pop(key,None)
            source['SupportsTranscoding']=False
            if public:
                source.update(Path=public,DirectStreamUrl=direct,Protocol='Http',IsRemote=True,
                              SupportsDirectPlay=True,SupportsDirectStream=True)
                if tracks and not source.get('MediaStreams') and source.get('Id') in tracks:
                    source['MediaStreams']=tracks[source['Id']]
                subtitle_tracks(source.get('MediaStreams'),request,prefix,item,str(source.get('Id') or ''),token)
            else:
                source.pop('DirectStreamUrl',None)
                source.pop('Path',None)
                source.update(SupportsDirectPlay=False,SupportsDirectStream=False)
        if private_path(value.get('Path')):value['Path']=''
        if len(sources)==1:
            subtitle_tracks(value.get('MediaStreams'),request,prefix,item,str(sources[0].get('Id') or ''),token)
        for key in ('Items','SearchHints'):walk(value.get(key))
    walk(data)
    return data
