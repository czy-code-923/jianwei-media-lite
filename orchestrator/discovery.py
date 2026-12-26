"""Title search combining the viewer's native library and canonical metadata."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import BoundedSemaphore

from fastapi import HTTPException

from . import catalog, db
from .adapters import Deferred, Emby, UpstreamError

KINDS={'movie':'Movie','tv':'Series'}


def year(value):
    text=str(value or '')[:4]
    return int(text) if text.isdigit() and 1888<=int(text)<=2200 else None


def provider_ids(item):
    kind={'Movie':'movie','Series':'tv'}.get(item.get('Type'))
    return {(k.lower(),kind,int(v)) for k,v in (item.get('ProviderIds') or {}).items()
            if kind and k.lower() in ('tmdb','tvdb') and str(v).isascii() and str(v).isdigit() and 0<int(v)<=2147483647}


def native_lookup(viewer):
    accounts=db.connectors('emby')
    if len(accounts)!=1:return None,None
    account=accounts[0]
    try:client=Emby(account)
    except (UpstreamError,ValueError):return None,None
    if viewer['role']=='admin':return client,'/Items'
    prefix=f'emby:{account["id"]}:'
    owner=viewer.get('owner_key','')
    if not owner.startswith(prefix) or not owner[len(prefix):]:return None,None
    return client,'/Users/'+owner[len(prefix):]+'/Items'


def library_total(viewer):
    client,path=native_lookup(viewer)
    if not client:return None
    try:
        value=client.api('GET',path,params={'IncludeItemTypes':'Movie,Episode,Video,Audio','Recursive':'true',
            'EnableTotalRecordCount':'true','EnableImages':'false','EnableUserData':'false','Limit':1}).json().get('TotalRecordCount')
    except (Deferred,UpstreamError):return None
    return value if type(value) is int and value>=0 else None


def recent(viewer):
    client,path=native_lookup(viewer)
    if not client:return []
    try:
        data=client.api('GET',path,params={'IncludeItemTypes':'Movie,Series,Episode','Recursive':'true','SortBy':'DateCreated',
                         'Fields':'ProviderIds',
                         'SortOrder':'Descending','EnableUserData':'false','EnableImages':'false','Limit':10}).json()
    except (Deferred,UpstreamError):return []
    result=[]
    items=data.get('Items',[])
    with db.tx() as c:
        identities={r['emby_item_id']:r['identity'] for r in c.execute("""SELECT DISTINCT ON (emby_item_id) emby_item_id,identity
            FROM resources WHERE available AND retired_at IS NULL AND emby_item_id=ANY(%s)
            ORDER BY emby_item_id,verified_at DESC NULLS LAST""",([str(item.get('Id','')) for item in items],)).fetchall()}
    for item in items:
        if not item.get('Name'):continue
        key=next(iter(sorted(provider_ids(item))),None)
        identity=identities.get(str(item.get('Id'))) or ({'source':key[0],'media_type':key[1],'media_id':key[2]} if key else {})
        identity={k:identity[k] for k in ('source','media_type','media_id','season','episode') if k in identity}
        result.append({'title':item['Name'],'type':item.get('Type'),'series':item.get('SeriesName'),
            'season':item.get('ParentIndexNumber'),'episode':item.get('IndexNumber'),'year':item.get('ProductionYear'),'identity':identity})
    return result

# One extra native lookup at most, never two concurrent metadata searches
# against the same provider. A second viewer keeps the normal serial path.
_native_slot=BoundedSemaphore(1)
_native_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='library-lookup')


def _owned(client,path,parameters,query):
    try:
        return client.api('GET',path,params=parameters|{'SearchTerm':query}).json().get('Items',[]),True
    except UpstreamError:
        return [],False


def _matches(query,kind,source,kinds):
    external={};auxiliary=[];catalog_partial=False
    for media_type in kinds:
        try:
            matches=(catalog.canonical_search(query,media_type) if source=='auto' else catalog.selection_search(query,media_type,source))['items']
        except HTTPException:
            if source!='auto' and kind!='all':raise
            catalog_partial=True
            continue
        except UpstreamError:
            catalog_partial=True
            continue
        for item in matches[:14]:
            result_source=item.get('source')
            value=str(item.get('id',''))
            title=item.get('title') or item.get('name')
            if not title or not value.isascii() or not value.isdigit() or not 0<int(value)<=2147483647:continue
            if result_source in ('bangumi','tvmaze'):
                auxiliary.append({'title':title,'source':result_source,'media_id':int(value),'media_type':media_type,
                    'year':year(item.get('first_air_date')),'canonical':False,'available':None})
                continue
            if result_source not in ('tmdb','tvdb'):continue
            external.setdefault((result_source,media_type,int(value)),{'title':title,'original':item.get('original_title') or item.get('original_name'),
                'year':year(item.get('release_date') or item.get('first_air_date') or item.get('year')),
                'source':result_source,'media_type':media_type,'media_id':int(value),'poster_path':item.get('poster_path') if result_source=='tmdb' else None})
    return external,auxiliary,catalog_partial


def titles(query,kind,viewer,source='auto'):
    if kind not in ('all',*KINDS) or not 2<=len(query)<=100:raise HTTPException(400,'请输入 2–100 字的片名并选择类型')
    kinds=list(KINDS) if kind=='all' else [kind]
    client,path=native_lookup(viewer)
    parameters={'IncludeItemTypes':','.join(KINDS[k] for k in kinds),'Recursive':'true',
                'Fields':'ProviderIds,OriginalTitle','EnableUserData':'false','EnableImages':'false','Limit':24}
    pending=None
    owned,library_checked=[],False
    if client and _native_slot.acquire(blocking=False):
        try:
            pending=_native_pool.submit(copy_context().run,_owned,client,path,parameters,query)
        except BaseException:
            _native_slot.release()
            raise
        pending.add_done_callback(lambda _: _native_slot.release())
    elif client:
        owned,library_checked=_owned(client,path,parameters,query)
    external,auxiliary,catalog_partial=_matches(query,kind,source,kinds)
    if pending is not None:owned,library_checked=pending.result()
    # Translated titles can differ from Emby's display name. Verify candidates
    # using provider identity in the same authorized native library scope.
    ids=set().union(*(provider_ids(item) for item in owned))
    missing=sorted(external.keys()-ids)
    if client and library_checked and missing:
        try:
            proven=client.api('GET',path,params=parameters|{'AnyProviderIdEquals':','.join(f'{source}.{value}' for source,_,value in missing)}).json().get('Items',[])
            owned.extend(item for item in proven if provider_ids(item).intersection(missing))
        except UpstreamError:library_checked=False
    result=[];native_seen=set();identities_seen=set()
    for item in owned:
        uid=item.get('Id');identities=provider_ids(item)
        media_type={'Movie':'movie','Series':'tv'}.get(item.get('Type'))
        if not uid or uid in native_seen or not item.get('Name') or media_type not in kinds:continue
        native_seen.add(uid)
        identities_seen.update(identities)
        key=next(iter(sorted(identities)),None)
        result.append({'title':item['Name'],'original':item.get('OriginalTitle'),'year':year(item.get('ProductionYear')),
                       'source':key[0] if key else None,'media_id':key[2] if key else None,'media_type':media_type,'available':True,
                       'poster_path':external.get(key,{}).get('poster_path')})
    result.extend(item|{'available':False if library_checked else None} for key,item in external.items() if key not in identities_seen)
    result.extend(auxiliary)
    return {'items':result[:48],'catalog_partial':catalog_partial,'library_checked':library_checked}
