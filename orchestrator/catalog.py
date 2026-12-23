"""One metadata search catalog for search, subscriptions and safe recognition."""
import json
from fastapi import HTTPException
from . import db,media,providers
from .security import seal,unseal,digest

def normalized(value):
    import re,unicodedata
    return re.sub(r'[^\w]','',unicodedata.normalize('NFKC',str(value))).casefold()

def available():
    rows=db.connectors(enabled=False)
    return [{'id':kind,'name':data['name'],'types':data['types'],'canonical':kind in ('tmdb','tvdb','musicbrainz'),
             'configured':any(x['kind']==kind and x['enabled'] for x in rows) or kind=='musicbrainz',
             'hint':'可直接入库与追新' if kind in ('tmdb','tvdb') else '音乐专辑资料' if kind=='musicbrainz' else '辅助资料：选择后匹配影视身份，不能拿辅助编号冒充TMDB/TVDB'} for kind,data in providers.CATALOG.items()]

def search(q,kind='tv',source='tmdb',*,language='zh-CN',year=None):
    if not 2<=len(q)<=100 or kind not in ('tv','movie','animation','anime','documentary','variety','music','book','novel'):raise HTTPException(400,'请输入片名并选择类型')
    if kind in ('book','novel') and source=='tmdb':source='openlibrary'
    if kind=='music' and source=='tmdb':source='musicbrainz'
    if source not in providers.CATALOG:raise HTTPException(400,'资料源不在当前目录中')
    variant=f':{language}:{year or ""}' if language!='zh-CN' or year else ''
    key=digest('metadata-search:'+source+':'+kind+':'+normalized(q)+variant)
    with db.tx() as c:cached=c.execute('SELECT value FROM source_search_cache WHERE key=%s AND expires_at>now()',(key,)).fetchone()
    if cached:return unseal(cached['value'])
    rows=db.connectors(source)
    if source!='musicbrainz' and not rows:raise HTTPException(409,'请先在刮削资料源配置并启用 '+providers.CATALOG[source]['name'])
    if source in providers.REGISTRY:
        items=providers.REGISTRY[source](rows[0]).search(q,kind)
    elif source=='musicbrainz':
        from . import music
        items=music.search(q)
    elif source=='tvdb':items=media.TVDB(rows[0]).search(q,kind)
    else:
        search_kind='movie' if kind=='movie' else 'tv'
        date_filter={('primary_release_year' if kind=='movie' else 'first_air_date_year'):year} if year else {}
        data=media.TMDB(rows[0]).get('search/'+search_kind,language=language,query=q,include_adult='false',**date_filter)
        items=[{k:x.get(k) for k in ('id','name','title','original_name','original_title','overview','poster_path','first_air_date','release_date','genre_ids')}|{'source':'tmdb','canonical':True} for x in data.get('results',[])[:20]]
    result={'items':items,'source':source}
    with db.tx() as c:c.execute("INSERT INTO source_search_cache(key,value,expires_at) VALUES(%s,%s,now()+interval '6 hours') ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at",(key,seal(result)))
    return result

def canonical_search(q,kind='tv',source='auto'):
    from .metadata_policy import order
    from .adapters import UpstreamError, Deferred
    configured={row['kind'] for row in db.connectors()}
    candidates=[item for item in order() if item in ('tmdb','tvdb') and item in configured]
    if source!='auto':
        if source not in ('tmdb','tvdb'):raise HTTPException(400,'请选择 TMDB、TVDB 或自动选择')
        return search(q,kind,source)
    if not candidates:raise HTTPException(409,'请先配置 TMDB 或 TheTVDB 影视资料源')
    last_error=None;has_response=False
    for item in candidates:
        try:
            result=search(q,kind,item)
            has_response=True
            if result['items']:return result
        except (UpstreamError, Deferred) as error:
            last_error=error
    if not has_response and last_error:raise last_error
    return {'items':[],'source':'auto'}


def selection_sources():
    """Only video-capable sources are exposed by the movie/series pickers."""
    supported={'tmdb':['movie','tv'],'tvdb':['movie','tv'],'bangumi':['movie','tv'],'tvmaze':['tv']}
    return [row|{'kinds':supported[row['id']]} for row in available() if row['id'] in supported]


def selection_search(q,kind='tv',source='auto'):
    from .metadata_policy import order
    from .adapters import UpstreamError,Deferred
    options={row['id']:row for row in selection_sources() if kind in row['kinds']}
    if source!='auto':
        if source not in options:raise HTTPException(400,'该资料源不支持当前电影或剧集类型')
        return search(q,kind,source)
    candidates=[name for name in order() if name in options and options[name]['configured']]
    if not candidates:raise HTTPException(409,'请先启用支持当前类型的资料源')
    failed=None;answered=False
    for name in candidates:
        try:
            result=search(q,kind,name);answered=True
            if result['items']:return result
        except (UpstreamError,Deferred) as error:failed=error
    if not answered and failed:raise failed
    return {'items':[],'source':'auto'}


def resolve_aux(source,mid,kind='tv'):
    if source not in providers.REGISTRY:raise HTTPException(400,'请先选择辅助资料条目')
    rows=db.connectors(source)
    if not rows:raise HTTPException(409,'辅助资料源尚未启用')
    data=providers.REGISTRY[source](rows[0]).metadata({'media_id':mid})
    from . import title_identity
    names=list(dict.fromkeys(name for name in (data.get('title'),*data.get('_aliases',[])) if name))[:3]
    candidates=[];resolved_source='auto'
    for title in names:
        result=canonical_search(title,kind)
        resolved_source=result['source']
        for item in result['items']:
            titles=[item.get(k) for k in ('title','name','original_title','original_name') if item.get(k)]
            if not any(title_identity.matches_names(name,titles,None) for name in names):continue
            a=str(data.get('first_air_date',''))[:4];b=str(item.get('release_date') or item.get('first_air_date') or '')[:4]
            if kind=='movie' and a.isdigit() and b.isdigit() and abs(int(a)-int(b))>1:continue
            candidates.append(item|{'canonical':True,'metadata_links':{source:str(mid)}})
        if candidates:break
    return {'source':resolved_source,'items':candidates,
            'message':'请选择已核对的影视身份；辅助编号用于补充资料。' if candidates else '尚未核对到对应的影视身份，请换资料源或按其他片名查找。'}
