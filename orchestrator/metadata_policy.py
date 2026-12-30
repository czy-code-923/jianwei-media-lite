"""Ordered registry discovery; auxiliary IDs must resolve a canonical identity."""
import re
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from . import db,providers,catalog,media
from .adapters import UpstreamError,Deferred

def order():
    saved=db.setting('metadata_policy',{}).get('priority',[])
    return list(dict.fromkeys([x for x in saved if x in providers.CATALOG]+list(providers.CATALOG)))

def supports(kind,source):
    types=providers.CATALOG[source]['types']
    return kind in types or kind=='tv' and 'animation' in types

def release_year(value,parsed,source):
    """Festival and theatrical years differ. Require provider release evidence."""
    year=parsed.get('year');date=str(value.get('release_date') or '')
    if not year or date.startswith(str(year)):return True
    if source!='tmdb' or not date[:4].isdigit() or abs(int(date[:4])-int(year))>1:return False
    rows=db.connectors('tmdb')
    if not rows:return False
    releases=media.TMDB(rows[0]).get('movie/'+str(value['id'])+'/release_dates')
    return any(str(d.get('release_date','')).startswith(str(year)) for country in releases.get('results',[]) for d in country.get('release_dates',[]))

def exact(values,parsed,source):
    from . import title_identity
    values=list({str(v['id']):v for v in values}.values())
    matches=[]
    years=parsed.get('year_candidates') or [parsed.get('year')]
    names_for=lambda v:[v.get(k,'') for k in ('title','name','original_title','original_name')]
    year_for=lambda v:str(v.get('first_air_date') or v.get('release_date') or '')[:4]
    values_in_year=[v for v in values if any(y and str(y)==year_for(v) for y in years)]
    year_anchored={v['id'] for v in values_in_year} if len(values_in_year)<=3 else set()
    exact_count=sum(title_identity.matches_names(parsed['title'],names_for(v),parsed.get('year')) for v in values)
    title_parts={title_identity.key(x) for x in title_identity.parts(parsed['title'],parsed.get('year'))}
    anchored={v['id'] for v in values if {title_identity.key(x) for x in names_for(v) if x}&title_parts}
    for value in values:
        date=str(value.get('first_air_date') or value.get('release_date') or '')
        season_year_check=bool(parsed.get('year') and not date.startswith(str(parsed['year'])) and parsed['media_type']=='tv' and parsed.get('season'))
        movie_year_check=bool(parsed.get('year') and not date.startswith(str(parsed['year'])) and parsed['media_type']=='movie' and source=='tmdb' and date[:4].isdigit() and abs(int(date[:4])-int(parsed['year']))<=1)
        if parsed.get('year') and not any(date.startswith(str(y)) for y in years) and not season_year_check and not movie_year_check:continue
        names=names_for(value)
        hit=title_identity.matches_names(parsed['title'],names,parsed.get('year'))
        metadata=None
        if source in ('tmdb','tvdb') and (not hit and (len(values)<=3 or value['id'] in year_anchored or (len(title_parts)>1 and 0<len(anchored)<=3 and value['id'] in anchored)) or hit and season_year_check and exact_count<=3):
            try:
                metadata=media.metadata({'source':source,'media_id':int(value['id']),'media_type':parsed['media_type'],**({'season':parsed['season']} if parsed.get('season') is not None else {})},parsed['title'])
            except UpstreamError as error:
                if error.status==404:continue
                raise
            hit=title_identity.compatible(parsed['title'],metadata,{'source':source,'media_id':int(value['id']),'media_type':parsed['media_type']})
        date=str(value.get('first_air_date') or value.get('release_date') or '')
        valid_year=not parsed.get('year') or any(date.startswith(str(y)) for y in years)
        if hit and movie_year_check and exact_count<=3:valid_year=release_year(value,parsed,source)
        if season_year_check and metadata:
            season=metadata.get('_season') or next((x for x in metadata.get('_seasons',[]) if int(x.get('season_number',0))==int(parsed['season'])),{})
            valid_year=valid_year or str(season.get('air_date','')).startswith(str(parsed['year']))
        if hit and valid_year:matches.append(value)
    # A translated folder can return several same-name films. The actual
    # filename is independent evidence; never pick a fuzzy search first hit.
    leaf=parsed.get('file_title')
    if len(matches)>1 and leaf and title_identity.key(leaf)!=title_identity.key(parsed['title']):
        narrowed=[]
        for value in matches[:8]:
            aliases=[value.get(k,'') for k in ('title','name','original_title','original_name')]
            hit=title_identity.matches_names(leaf,aliases,parsed.get('year'))
            if not hit and source in ('tmdb','tvdb'):
                ident={'source':source,'media_id':int(value['id']),'media_type':parsed['media_type']}
                meta=media.metadata(ident,parsed['title']);hit=title_identity.compatible(leaf,meta,ident)
            if hit:narrowed.append(value)
        if narrowed:matches=narrowed
    if source in ('tmdb','tvdb') and parsed.get('release_region') and 1<len(matches)<=4:
        # Resolve remakes only from explicit provider origin, never language,
        # folder country, or a missing season on a competing search result.
        from .series_release import region_matches
        regional=[]
        for value in matches:
            meta=value if value.get('origin_country') else media.search_metadata(
                {'source':source,'media_type':'tv','media_id':int(value['id'])},parsed['title'])
            if not meta.get('origin_country') or len(meta['origin_country'])!=1:return matches
            if region_matches(meta,parsed['release_region']):regional.append(value)
        if regional:matches=regional
    if (source=='tmdb' and parsed['media_type']=='tv' and parsed.get('category') in
            {'japanese_animation','chinese_animation','other_animation'} and 1<len(matches)<=4):
        # Only exclude an untyped result when its provider explicitly lists
        # seasons and the requested season is absent. An empty list is unknown.
        typed=[]
        for value in matches:
            ids=value.get('genre_ids')
            if not ids:
                identity={'source':source,'media_id':int(value['id']),'media_type':'tv'}
                try:meta=media.search_metadata(identity,parsed['title'])
                except UpstreamError as error:
                    if error.status==404:return matches
                    raise
                seasons={s['season_number'] for s in meta.get('seasons',[]) if isinstance(s.get('season_number'),int)}
                if parsed.get('season') and seasons and int(parsed['season']) not in seasons:continue
                ids=[x['id'] for x in meta.get('genres',[]) if isinstance(x,dict) and isinstance(x.get('id'),int)]
            typed.append((value,set(ids)))
        animation=[value for value,ids in typed if 16 in ids]
        if all(ids for _,ids in typed) and len(animation)==1:matches=animation
    return matches

def match(parsed,source=''):
    from . import title_identity
    available={x['id']:x for x in catalog.available()};errors=[]
    for source in ([source] if source else order()):
        if not available[source]['configured'] or not (supports(parsed['media_type'],source) or source=='bangumi' and parsed['media_type']=='movie'):continue
        try:
            found=[];observations=[]
            queries=[q for q in dict.fromkeys([*title_identity.queries(parsed['title']),*title_identity.queries(parsed.get('file_title') or parsed['title'])]) if 2<=len(q)<=100][:6]
            for query in queries:
                items=catalog.search(query,parsed['media_type'],source)['items']
                observations.append((query,items))
                found=exact(items,parsed,source)
                if found:break
            if not found and source in ('tmdb','tvdb') and parsed.get('file_title'):
                # A provider may find a regional translation without listing it
                # in aliases. Require the SAME canonical ID in an independent
                # folder-title query and an exact filename-title query.
                leaf=parsed['file_title'];leaf_key=title_identity.key(leaf)
                alternatives=[v for q,items in observations if leaf_key and leaf_key not in title_identity.key(q) for v in items]
                other_ids={int(v['id']) for v in alternatives}
                if other_ids:
                    values=next((items for q,items in observations if title_identity.key(q)==leaf_key),None)
                    if values is None:values=catalog.search(leaf,parsed['media_type'],source)['items'] if 2<=len(leaf)<=100 else []
                    strict=exact([v for v in values if int(v['id']) in other_ids],parsed|{'title':leaf},source)
                    if len(strict)==1:found=strict
            if not found and source=='tmdb':
                # Localized results may hide an international title below the
                # first page. Ask once with the original release year and use
                # the same exact-alias and season/year checks on the results.
                year=parsed.get('year') if parsed['media_type']=='movie' or not parsed.get('season') else None
                foreign=next((q for q in queries if re.search('['+title_identity.LATIN_CYRILLIC+']',q) and not re.search('['+title_identity.CJK+']',q)),None)
                query=foreign or (queries[0] if queries and year else None)
                if query:
                    items=catalog.search(query,parsed['media_type'],source,language='en-US' if foreign else 'zh-CN',year=year)['items']
                    found=exact(items,parsed,source)
            if len(found)>1:return None,'资料源 '+source+' 返回同名多部，请手动指定，未使用后续资料源猜测'
            if not found:continue
            if source in ('tmdb','tvdb'):return {'source':source,'media_id':int(found[0]['id'])},''
            candidates=catalog.resolve_aux(source,found[0]['id'],parsed['media_type'])
            resolved=candidates['items']
            if not resolved:continue
            canonical=resolved[0].get('source',candidates.get('source','tmdb'))
            found_canonical=exact(resolved,parsed,canonical)
            if len(found_canonical)==1:return {'source':canonical,'media_id':int(found_canonical[0]['id']),'metadata_links':{source:str(found[0]['id'])}},''
            if len(found_canonical)>1:return None,'辅助资料对应多个影视身份，请手动指定'
        except Deferred:
            # Local concurrency/spacing is not a failed metadata provider. Keep
            # the current resource queued without misleading failure alerts.
            raise
        except (UpstreamError,HTTPException) as error:
            errors.append(source)
            db.audit('metadata_source_fallback','资料源暂不可用，尝试下一个已配置且适用的资料源',source)
    if errors:raise UpstreamError('已配置资料源暂未完成匹配：'+', '.join(errors),retry_after=600)
    return None,'已按资料源优先级检索，未唯一确认片名；请手动指定资料'

class Policy(BaseModel):
    priority:list[str]=Field(default_factory=list,max_length=100)

def install(app,admin):
    @app.get('/api/metadata/policy',dependencies=[Depends(admin)])
    def view():return {'priority':order(),'sources':catalog.available(),'note':'只使用已配置且适用此媒体类型的资料源；辅助资料必须核实 TMDB/TVDB 身份，不能冒充影视编号。新增已支持的资料源自动加入队尾。'}
    @app.put('/api/metadata/policy',dependencies=[Depends(admin)])
    def save(body:Policy):
        if len(set(body.priority))!=len(body.priority) or any(x not in providers.CATALOG for x in body.priority):raise HTTPException(400,'资料源重复或尚无对应适配器')
        db.save_setting('metadata_policy',body.model_dump());db.audit('metadata_priority','已更新自动识别和补充资料源的优先级')
        with db.tx() as c:c.execute("UPDATE resources SET labels=labels-'automation_snapshot' WHERE emby_item_id='' AND retired_at IS NULL AND NOT(identity ? 'media_id')")
        return {'ok':True}
