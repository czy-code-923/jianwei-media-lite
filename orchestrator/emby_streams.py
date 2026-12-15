"""Public, session-bound stream references for native Emby media sources."""
import re
import time
from urllib.parse import urlencode,urlsplit
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from .security import seal,unseal

ITEM=r'[A-Za-z0-9_-]{1,100}'
EXTENSIONS=('mkv','mp4','m4v','avi','mov','ts','m2ts','webm','mpg','mpeg','wmv','asf','flv','flac','mp3','m4a','aac','wav','ogg','opus','alac','aiff','ape')
AUDIO=frozenset(('flac','mp3','m4a','aac','wav','ogg','opus','alac','aiff','ape'))
ORIGINAL=re.compile(r'(Videos|Audio)/('+ITEM+r')/(?:stream|original)(?:\.('+'|'.join(EXTENSIONS)+r'))?|Items/('+ITEM+r')/Download|Audio/('+ITEM+r')/universal',re.I)
PLAYBACK_INFO=re.compile(r'Items/('+ITEM+r')/PlaybackInfo',re.I)


def private_path(value):
    if not isinstance(value,str):return False
    try:url=urlsplit(value)
    except ValueError:return False
    return (url.scheme=='http' and url.hostname=='lite' and url.path.startswith('/media/internal/source/'))


def playback_url(request,prefix,item,source,token, *, audio=False):
    sid=str(source.get('Id') or '')
    if not re.fullmatch(ITEM,item) or not re.fullmatch(ITEM,sid):return ''
    # A media extension can make a CDN turn a metadata HEAD into a full
    # origin GET. The container is already carried in the native response.
    raw_path='/'+('Audio' if audio else 'Videos')+'/'+item+'/stream'
    address=prefix.rstrip('/')+raw_path
    origin=request.url
    proof=seal({'purpose':'emby-stream-v1','host':origin.netloc.lower(),'path':address.lower(),
                'source':sid,'token':token,'until':int(time.time())+3600})
    return f'{origin.scheme}://{origin.netloc}{address}?'+urlencode({'Static':'true','MediaSourceId':sid,'jw_stream':proof})


def restore_token(request,prefix,path,token):
    references=[v for k,v in request.query_params.multi_items() if k.casefold()=='jw_stream']
    if not references:return token
    media=ORIGINAL.fullmatch(path)
    if not media or request.method not in ('GET','HEAD') or len(references)!=1 or len(references[0])>4096:
        raise HTTPException(403,'播放引用仅可用于原文件读取')
    try:claim=unseal(references[0])
    except (InvalidToken,ValueError,TypeError):claim={}
    source_id=query_source(request)
    if (claim.get('purpose')!='emby-stream-v1' or not claim.get('token')
        or not time.time()<=claim.get('until',0)<=time.time()+3600
        or claim.get('host')!=request.url.netloc.lower()
        or claim.get('path')!=(prefix+path).lower() or claim.get('source')!=source_id
        or token and token!=claim['token']):
        raise HTTPException(403,'播放引用已过期或与线路、文件版本不匹配')
    return claim['token']


def query_source(request):
    values={v for k,v in request.query_params.multi_items() if k.casefold()=='mediasourceid' and v}
    if len(values)>1:raise HTTPException(400,'重复指定了不同播放版本')
    return next(iter(values),'')


def project(data,request,prefix,token,requested='',playback=False):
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
            public=playback_url(request,prefix,item,source,token,
                                audio=value.get('Type')=='Audio' or str(source.get('Container','')).lower() in AUDIO)
            for key in ('ProbePath','ProbeProtocol','EncoderPath','TranscodingUrl','TranscodingContainer','TranscodingSubProtocol'):
                source.pop(key,None)
            source['SupportsTranscoding']=False
            if public:
                source.update(Path=public,DirectStreamUrl=public,Protocol='Http',IsRemote=True,
                              SupportsDirectPlay=True,SupportsDirectStream=True)
            else:
                source.pop('DirectStreamUrl',None)
                source.pop('Path',None)
                source.update(SupportsDirectPlay=False,SupportsDirectStream=False)
        if private_path(value.get('Path')):value['Path']=''
        for key in ('Items','SearchHints'):walk(value.get(key))
    walk(data)
    return data
