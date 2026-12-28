"""分类库与入库路径：不移动既有媒体，不改变旧库授权。"""
import os,re,uuid
from pathlib import Path
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from . import config,db
from .adapters import adapter

CATALOG=[
 ('chinese_movies','华语电影','movies'),('chinese_tv','国产剧','tvshows'),('chinese_animation','国漫','tvshows'),
 ('western_movies','欧美电影','movies'),('western_tv','欧美剧','tvshows'),
 ('asian_movies','日韩电影','movies'),('japanese_tv','日剧','tvshows'),('korean_tv','韩剧','tvshows'),('japanese_animation','日番','tvshows'),
 ('other_movies','其他电影','movies'),('other_tv','其他剧集','tvshows'),('other_animation','其他动画','tvshows'),
 ('variety','综艺','tvshows'),('documentary','纪录片',''),('concerts','演唱会','movies'),('music','音乐','music')]

def concert(meta):
    import re
    title=' '.join(str(meta.get(k) or '') for k in ('_title','title','original_title','name','original_name')).strip()
    if re.search(r'(幕后|幕後|制作特辑|製作特輯|behind the scenes|making of)',title,re.I):return False
    if re.search(r'(演唱[会會]|音[乐樂][会會]|世界巡[回迴演]|巡[回迴]演出|巡演)',title):return True
    titles=[str(meta.get(k) or '').strip() for k in ('_title','title','original_title')]
    if any(re.search(r'\bconcert\b',v,re.I) and v.casefold() not in ('concert','the concert') for v in titles):return True
    if re.search(r'\b(live\s+(at|in)|the eras tour|world tour|concert film)\b',title,re.I):return True
    raw=meta.get('genres') or []
    if not isinstance(raw,(list,tuple,set)):raw=[raw]
    genres={int(v.get('id',0) if isinstance(v,dict) else v) for v in raw if str(v.get('id',0) if isinstance(v,dict) else v).isdigit()}
    return 10402 in genres and not genres.intersection({18,35}) and bool(re.search(r'(现场演唱|現場演唱|演唱会电影|concert film|live concert)',str(meta.get('overview') or ''),re.I))

class LibraryBinding(BaseModel):
    category:str=Field(max_length=100)
    library_id:str=Field(default='',max_length=128)

class NewLibrary(BaseModel):
    name:str=Field(min_length=1,max_length=60)
    kind:str=Field(pattern='^(movies|tvshows|music|mixed)$')
    cover:bool=True
    dedicated:bool=False
    user_ids:list[str]=Field(default_factory=list,max_length=200)


class RemoveLibrary(BaseModel):
    name:str=Field(min_length=1,max_length=60)

class ProvisionLibraries(BaseModel):
    basic:bool=False
    switch_default_bindings:bool=False
    cover:bool=True


def automatic_target(key,catalog,explicit=None):
    if explicit:return next((row for row in catalog if row['id']==explicit),None)
    paths=['/media/jianwei/catalog/'+key]
    if key in {'documentary','variety','music'}:paths.append('/media/jianwei/basic/'+key)
    for path in paths:
        matches=[row for row in catalog if path in row['paths']]
        if len(matches)==1:return matches[0]
        if matches:return None
    return None

BASIC_LIBRARIES=[
    ('movies','电影','movies',('chinese_movies','western_movies','asian_movies','other_movies','concerts')),
    ('tv','剧集','tvshows',('chinese_tv','western_tv','korean_tv','japanese_tv','other_tv')),
    ('animation','动画','tvshows',('chinese_animation','japanese_animation','other_animation')),
    ('variety','综艺','tvshows',('variety',)),('documentary','纪录片','',('documentary',)),
    ('music','音乐','music',('music',))]

def classify(identity,meta=None):
    from .adapters import UpstreamError
    meta=meta or {};chosen=identity.get('category','');kind=identity.get('media_type')
    if kind=='series':kind='tv'
    if kind not in ('movie','tv','music'):raise UpstreamError('媒体类型尚未确认，请先匹配资料',permanent=True)
    if chosen in ('documentary_movies','documentary_tv'):chosen='documentary'
    types={k:t for k,_,t in CATALOG}
    if chosen and chosen not in types:raise UpstreamError('未知手动分类，请重新选择媒体库分类',permanent=True)
    if chosen in types:
        expected={'movie':'movies','tv':'tvshows','music':'music'}[kind]
        if types[chosen] and types[chosen]!=expected:raise UpstreamError('手动分类与电影/剧集/音乐类型不兼容，请调整分类',permanent=True)
        return chosen
    if kind=='music':return 'music'
    if kind=='movie' and concert(meta):return 'concerts'
    names=set();genre=set()
    raw=meta.get('genres') or []
    if not isinstance(raw,(list,tuple,set)):raw=[raw]
    for value in raw:
        if isinstance(value,dict):
            names.add(str(value.get('name','')).strip().casefold())
            try:genre.add(int(value.get('id',0)))
            except (TypeError,ValueError):pass
        elif isinstance(value,int) or isinstance(value,str) and value.isdigit():genre.add(int(value))
        elif isinstance(value,str):names.add(value.strip().casefold())
    origin=meta.get('origin_country') or meta.get('production_countries') or meta.get('country') or []
    if isinstance(origin,(str,dict)):origin=[origin]
    aliases={'CHINA':'CN','CHN':'CN','中国':'CN','中华人民共和国':'CN','中国大陆':'CN','JAPAN':'JP','日本':'JP','KOREA':'KR','SOUTH KOREA':'KR','韩国':'KR','UNITED STATES':'US','USA':'US','UNITED KINGDOM':'GB','UK':'GB','TAIWAN':'TW','HONG KONG':'HK','香港':'HK','台湾':'TW','MACAO':'MO','澳门':'MO'}
    aliases.update(dict(zip(('DEU','FRA','SWE','NOR','DNK','FIN','ITA','ESP','CAN','AUS','NZL','IRL','NLD','BEL','CHE','AUT','PRT','POL','CZE','GRC','RUS','GBR','JPN','KOR'),('DE','FR','SE','NO','DK','FI','IT','ES','CA','AU','NZ','IE','NL','BE','CH','AT','PT','PL','CZ','GR','RU','GB','JP','KR'))))
    countries=set()
    for value in origin:
        value=(value.get('iso_3166_1') or value.get('name') or '') if isinstance(value,dict) else str(value)
        value=value.strip().upper()
        if value:countries.add(aliases.get(value,value))
    language=str(meta.get('original_language') or '').replace('_','-').casefold().split('-')[0]
    cn=bool(countries&{'CN','TW','HK','MO'}) or language in ('zh','cn','cmn','yue')
    jp='JP' in countries or language=='ja';kr='KR' in countries or language=='ko'
    # TMDB numeric genres are canonicalized by our TVDB adapter too. Names
    # additionally cover manual and supplemental metadata without int crashes.
    if 99 in genre or names&{'documentary','纪录片','紀錄片','ドキュメンタリー','다큐멘터리'}:return 'documentary'
    if kind=='tv' and (16 in genre or names&{'animation','动画','動畫','アニメーション','애니메이션'}):return 'chinese_animation' if cn else 'japanese_animation' if jp else 'other_animation'
    if kind=='tv' and (genre&{10764,10767} or names&{'reality','talk','talk show','综艺','綜藝','真人秀'}):return 'variety'
    western=bool(countries&{'US','GB','FR','DE','CA','AU','IT','ES','NZ','IE','NL','BE','SE','NO','DK','FI','IS','CH','AT','PT','PL','CZ','GR','RU'}) or (not countries and language in ('en','fr','de','es','it','pt','ru'))
    if kind=='movie':return 'chinese_movies' if cn else 'asian_movies' if jp or kr else 'western_movies' if western else 'other_movies'
    return 'chinese_tv' if cn else 'japanese_tv' if jp else 'korean_tv' if kr else 'western_tv' if western else 'other_tv'


def record_catalog(raw,*,confirmed_empty=False):
    import time
    from .adapters import Deferred
    if (not isinstance(raw,list) or any(not isinstance(x,dict) or not x.get('ItemId') or not x.get('Name')
        or not isinstance(x.get('Locations'),list) or any(not isinstance(p,str) or not p for p in x['Locations']) for x in raw)
        or len({str(x['ItemId']) for x in raw})!=len(raw)):
        raise Deferred('媒体库目录尚未就绪，保留原绑定',retry_after=120)
    previous=db.setting('library_catalog_live',[])
    seen=float(db.setting('library_catalog_empty_seen',0) or 0)
    if not raw and previous and not confirmed_empty and (not seen or time.time()-seen<900):
        if not seen:db.save_setting('library_catalog_empty_seen',time.time())
        db.save_setting('library_catalog_checked',int(time.time()))
        raise Deferred('空媒体库目录需低频二次复核，保留现有绑定',retry_after=900)
    live=[{'id':str(x['ItemId']),'name':x['Name'],'paths':x.get('Locations',[]),'type':x.get('CollectionType') or ''} for x in ordered(raw)]
    detach_removed_paths(previous,live)
    retired=db.setting('library_catalog_retired',{})
    for old in previous:
        if old['id'] not in {x['id'] for x in live}:retired[old['id']]=old|{'retired_at':int(time.time())}
    for row in live:retired.pop(row['id'],None)
    db.save_setting('library_catalog_retired',retired);db.save_setting('library_catalog_live',live)
    db.save_setting('library_catalog_empty_seen',0);db.save_setting('library_catalog_checked',int(time.time()))
    return live


def detach_removed_paths(previous,live):
    """Archive obsolete native mappings locally; never touch cloud/source files."""
    from psycopg.types.json import Jsonb
    def owned(rows):
        return [(r['id'],config.ROOT/'library'/Path(p).relative_to('/media/jianwei'))
                for r in rows for p in r.get('paths',[])
                if p.startswith('/media/jianwei/') and '..' not in Path(p).parts]
    current=owned(live)
    for lid,root in owned(previous):
        if any(root.is_relative_to(p) for _,p in current):continue
        prefix=str(root)+os.sep
        with db.tx() as c:
            c.execute("""UPDATE resources SET labels=labels||jsonb_build_object(
              'library_detached',%s::text,'previous_emby_item_id',emby_item_id,'previous_emby_source_id',emby_source_id),
              emby_item_id='',emby_source_id='',mapping_version=mapping_version+1
              WHERE starts_with(labels->>'library_path',%s) AND emby_item_id<>''
              AND NOT EXISTS(SELECT 1 FROM unnest(%s::text[]) p WHERE starts_with(labels->>'library_path',p))""",
              (lid,prefix,[str(p)+os.sep for _,p in current]))


def binding(identity,meta=None):
    from .adapters import Deferred
    from . import library_routes
    dedicated=library_routes.target(identity)
    if dedicated:return dedicated
    key=classify(identity,meta);catalog=db.setting('library_catalog_live',None)
    if catalog is None:return None  # Legacy/bootstrap installation, before first catalog tracking.
    explicit=db.setting('library_bindings',{}).get(key)
    row=automatic_target(key,catalog,explicit)
    if not row:raise Deferred('分类媒体库已移除或未绑定，请在媒体库分类重新绑定；资源文件保持',retry_after=900)
    if library_routes.dedicated(row):raise Deferred('专属媒体库仅接收明确绑定的网盘目录，请调整分类',retry_after=900)
    if str(row['id']) in db.setting('paused_library_ids',[]):raise Deferred('目标媒体库已停用，保留资源且不进行自动入库',retry_after=3600)
    if key=='documentary' and row.get('type'):raise Deferred('纪录片需要影视混合媒体库，请调整绑定',retry_after=900)
    kind={'movie':'movies','tv':'tvshows','series':'tvshows','music':'music'}[identity['media_type']]
    if (row.get('type') or kind=='music') and row['type']!=kind:raise Deferred('目标媒体库类型与资源不兼容，请重新绑定；未整理资源',retry_after=900)
    paths=library_routes.owned_paths(row,catalog)
    if not paths:raise Deferred('分类媒体库需要独占的媒体管家目录，请解除重叠绑定',retry_after=900)
    if len(paths)>1:
        standard=[p for p in paths if p=='/media/jianwei/catalog/'+key]
        if len(standard)!=1:raise Deferred('目标媒体库有多个可写目录，无法自动选定唯一入库根目录',retry_after=900)
        paths=standard
    return row|{'paths':paths}


def refresh_for_import(emby):
    import time
    if db.setting('library_catalog_live',None) is not None and time.time()-db.setting('library_catalog_checked',0)>60:
        # Native catalog metadata only; no source probing or cloud scan.
        with db.tx() as c:
            if not c.execute("SELECT pg_try_advisory_xact_lock(67922172) AS ok").fetchone()['ok']:return
            record_catalog(emby.api('GET','/Library/VirtualFolders').json())


def schedule_deleted_directories(conn,directories):
    if not directories:return
    from .library_routes import owned_paths
    catalog=db.setting('library_catalog_live',[])
    roots=[(row['id'],path) for row in catalog for path in owned_paths(row,catalog)]
    for folder in directories:
        descendant=(Path('/media/jianwei')/Path(folder).relative_to(config.ROOT/'library')).as_posix()
        matches=[(lid,root) for lid,root in roots if descendant.startswith(root.rstrip('/')+'/')]
        if len(matches)!=1:continue
        lid,root=matches[0]
        conn.execute("""INSERT INTO library_root_refresh(library_id,root,descendant,next_run)
          VALUES(%s,%s,%s,now()+interval '30 seconds') ON CONFLICT(library_id,root) DO UPDATE
          SET descendant=excluded.descendant,revision=library_root_refresh.revision+1,next_run=least(library_root_refresh.next_run,excluded.next_run)""",(lid,root,descendant))


def refresh_deleted_directories():
    from .adapters import UpstreamError
    from .background_budget import busy
    from .library_routes import owned_paths
    from .workflow import refresh_import_root
    if busy():return False
    with db.tx() as c:
        task=c.execute('SELECT * FROM library_root_refresh WHERE next_run<=now() ORDER BY next_run LIMIT 1 FOR UPDATE SKIP LOCKED').fetchone()
        if not task:return False
        identity=(task['library_id'],task['root'],task['revision'])
        c.execute("UPDATE library_root_refresh SET next_run=now()+interval '3 minutes' WHERE library_id=%s AND root=%s AND revision=%s",identity)
    catalog=db.setting('library_catalog_live',[])
    row=next((r for r in catalog if r['id']==task['library_id']),None)
    if row and task['root'] in owned_paths(row,catalog):
        accounts=db.connectors('emby')
        if len(accounts)!=1:return False
        try:refresh_import_root(adapter(accounts[0]),row|{'paths':[task['root']]},{task['descendant']})
        except UpstreamError as error:
            with db.tx() as c:
                c.execute("UPDATE library_root_refresh SET next_run=now()+%s*interval '1 second' WHERE library_id=%s AND root=%s AND revision=%s",(max(30,error.retry_after),*identity))
            return False
    with db.tx() as c:c.execute('DELETE FROM library_root_refresh WHERE library_id=%s AND root=%s AND revision=%s',identity)
    return True

def location(identity,meta,folder):
    target=binding(identity,meta)
    # A known legacy folder stays stable so native IDs / UserData survive.
    legacy=config.ROOT/'library'/('movies' if identity['media_type']=='movie' else 'tv')/folder
    if legacy.is_dir() and (not target or any(legacy.is_relative_to(config.ROOT/'library'/Path(p).relative_to('/media/jianwei')) for p in target.get('paths',[]) if p.startswith('/media/jianwei/') and '..' not in Path(p).parts)):return legacy
    if target:
        path=next((p for p in target.get('paths',[]) if p.startswith('/media/jianwei/') and '..' not in Path(p).parts),None)
        if path is None:
            from .adapters import Deferred
            raise Deferred('绑定媒体库没有媒体管家SSD目录，请调整目录绑定',retry_after=900)
        return config.ROOT/'library'/Path(path).relative_to('/media/jianwei')/folder
    return config.ROOT/'library'/'catalog'/classify(identity,meta)/folder

def definitions():
    return [{'key':k,'name':n,'type':t,'local_path':str(config.ROOT/'library'/'catalog'/k),'emby_path':'/media/jianwei/catalog/'+k} for k,n,t in CATALOG]

def ordered(items):
    order={name:i for i,(_,name,_) in enumerate(CATALOG)}
    # Keep custom folders in their relative order before the four specialty views.
    keys={key:i for i,(key,_,_) in enumerate(CATALOG)}
    def rank(row):
        if not isinstance(row,dict):return len(order)-4.5
        name=row.get('Name',row.get('name',''))
        if name in order:return order[name]
        paths=row.get('Locations') or row.get('paths') or []
        if isinstance(paths,(list,tuple)) and len(paths)==1 and str(paths[0]).rstrip('/').rsplit('/',1)[0] in ('/media/jianwei/catalog','/media/jianwei/basic'):
            return keys.get(str(paths[0]).rstrip('/').split('/')[-1],len(order)-4.5)
        return len(order)-4.5
    return sorted(items,key=rank)

def apply_order(emby):
    """Keep library IDs, names, paths and user exclusions; order presentation only."""
    native=emby.api('GET','/Library/VirtualFolders').json()
    from .adapters import Deferred
    record_catalog(native)
    if not native:raise HTTPException(409,'Emby 媒体库为空，已保留账号原顺序')
    ids=[str(x['ItemId']) for x in ordered(native)]
    checked=0
    for user in emby.api('GET','/Users').json():
        path='/Users/'+user['Id']
        # Emby folder policy keys can be GUIDs rather than item IDs. Use only
        # the native views returned for this account; never post a policy.
        def read_views():
            return [str(v['Id']) for v in emby.api('GET',path+'/Views').json()['Items']]
        visible=read_views()
        desired=[i for i in ids if i in visible]
        if not desired:continue
        account=emby.api('GET',path).json()
        if not isinstance(account.get('Configuration'),dict):
            raise HTTPException(409,'Emby 未返回账号配置，未覆盖该账号')
        options=dict(account['Configuration'])
        previous=options.get('OrderedViews') or []
        options['OrderedViews']=desired+[x for x in previous if str(x) not in ids]
        if options['OrderedViews']!=previous:
            emby.api('POST',path+'/Configuration',json=options)
        if [x for x in read_views() if x in ids]!=desired:
            raise Deferred('Emby 原生媒体库顺序尚未生效，请稍后重新同步',retry_after=30)
        checked+=1
    message=f'已核对 {checked} 个账号的 Emby 服务端媒体库顺序，保留原有权限'
    db.audit('library_order',message)
    return {'ok':True,'order':[x['Name'] for x in ordered(native)],'message':message}

def create_native(emby,item,existing):
    from .security import local_path
    from .library_routes import owned_paths
    if any(item['emby_path'] in x.get('Locations',[]) for x in existing):return False
    if any(x['Name'].casefold()==item['name'].casefold() for x in existing):
        raise HTTPException(409,'同名媒体库已存在，请先手动绑定目录：'+item['name'])
    catalog=[{'id':str(x['ItemId']),'paths':x['Locations']} for x in existing]
    if not owned_paths({'id':None,'paths':[item['emby_path']]},catalog):
        raise HTTPException(409,'新增媒体库目录与已有 Emby 媒体库重叠，请先核对目录')
    root=config.ROOT/'library'
    directory=local_path(root/Path(item['emby_path']).relative_to('/media/jianwei'),[root],exists=False)
    if item['emby_path'].startswith(('/media/jianwei/custom/','/media/jianwei/private/')) and directory.exists():
        raise HTTPException(409,'新增媒体库的 SSD 目录已存在，未复用旧目录')
    directory.mkdir(parents=True,exist_ok=True)
    kind=item['type']
    types={'movies':('Movie',),'tvshows':('Series','Season','Episode'),'music':('MusicAlbum','MusicArtist','Audio')}
    opts={'ContentType':kind,'PreferredMetadataLanguage':'zh','MetadataCountryCode':'CN',
          'EnableRealtimeMonitor':False,'EnableChapterImageExtraction':False,'ExtractChapterImagesDuringLibraryScan':False,
          'EnableMarkerDetection':False,'EnableMarkerDetectionDuringLibraryScan':False,'AutoGenerateChapters':False,
          'SaveLocalThumbnailSets':False,'ThumbnailImagesIntervalSeconds':-1,'SaveLocalMetadata':False,
          'PathInfos':[{'Path':item['emby_path']}],'EnableAutomaticSeriesGrouping':True,
          'TypeOptions':[{'Type':t,'MetadataFetchers':[],'ImageFetchers':[],'MetadataFetcherOrder':[],'ImageFetcherOrder':[]}
                         for t in types.get(kind,('Movie','Series','Season','Episode'))]}
    emby.api('POST','/Library/VirtualFolders',json={'Name':item['name'],'CollectionType':kind,'RefreshLibrary':False,'Paths':[item['emby_path']],'LibraryOptions':opts})
    return True


def disable_chapter_task():
    """Disable Emby's chapter/preview extraction schedule without touching scans."""
    from .adapters import Emby
    accounts=db.connectors('emby')
    if len(accounts)!=1:return False
    emby=Emby(accounts[0])
    tasks=emby.api('GET','/ScheduledTasks').json()
    for task in tasks:
        if task.get('Key')=='RefreshChapterImages' and task.get('Triggers'):
            emby.api('POST','/ScheduledTasks/'+task['Id']+'/Triggers',json=[])
            db.audit('chapter_policy','已关闭 Emby 章节预览图定时提取',task['Id'])
            return True
    return False

def provision(basic=False,switch_default_bindings=False,cover=True):
    rows=db.connectors('emby')
    if not rows:raise HTTPException(409,'请先连接 Emby')
    emby=adapter(rows[0]);made=[];conflicts=[];target_paths={}
    items=([{'key':key,'name':name,'type':kind,'emby_path':'/media/jianwei/basic/'+key} for key,name,kind,_ in BASIC_LIBRARIES]
           if basic else definitions())
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922516)')
        existing=emby.api('GET','/Library/VirtualFolders').json()
        current=record_catalog(existing)
        if basic and catalog_complete(current):
            raise HTTPException(409,'当前已使用完整分类库，无需再创建基础库')
        for item in items:
            claim=next((x for x in current if item['emby_path'] in x['paths']),None)
            if claim and claim['type']!=item['type']:
                conflicts.append(item['name']);continue
            twin=next((x for x in existing if x['Name'].casefold()==item['name'].casefold()),None)
            if twin and item['emby_path'] not in twin.get('Locations',[]):
                prefix='/media/jianwei/catalog/' if basic else '/media/jianwei/basic/'
                alternative=prefix+item['key']
                if alternative in twin.get('Locations',[]) and (twin.get('CollectionType') or '')==item['type']:
                    target_paths[item['key']]=alternative
                else:conflicts.append(item['name'])
                continue
            if create_native(emby,item,existing):made.append(item['name'])
            target_paths[item['key']]=item['emby_path']
    db.audit('libraries','分类媒体库已按独立目录建立，已有媒体文件未搬移',details={'created':made})
    actual=record_catalog(emby.api('GET','/Library/VirtualFolders').json())
    paths={path:row['id'] for row in actual for path in row['paths']}
    existing_paths={row['key']:row['emby_path'] for row in definitions()}
    bindings=db.setting('library_bindings',{})
    if basic:
        for key,_,_,categories in BASIC_LIBRARIES:
            native=paths.get(target_paths.get(key))
            if not native:continue
            for category in categories:
                if existing_paths[category] not in paths:bindings.setdefault(category,native)
        db.save_setting('library_bindings',bindings)
    switched=0
    if not basic and switch_default_bindings:
        for key,_,_,categories in BASIC_LIBRARIES:
            generic=paths.get('/media/jianwei/basic/'+key)
            if not generic:continue
            for category in categories:
                target=paths.get(existing_paths[category])
                if target and bindings.get(category)==generic:
                    bindings.pop(category);switched+=1
        db.save_setting('library_bindings',bindings)
    jobs=[(paths[path],key,'') for key,path in target_paths.items() if path in paths]
    if cover:
        from . import library_art
        library_art.queue(jobs)
    return {'ok':True,'created':made,'available':len(jobs),'switched':switched,'cover_queued':len(jobs) if cover else 0,'conflicts':conflicts,
            'message':f'已核对 {len(jobs)} 个媒体库，新建 {len(made)} 个'+(f'，已安排 {len(jobs)} 个封面' if cover else '')+
                ('。同名库需手动绑定：'+'、'.join(conflicts) if conflicts else '')}


def catalog_complete(catalog):
    from . import library_routes
    targets=[automatic_target(key,catalog) for key,_,_ in CATALOG]
    return (all(targets) and len({row['id'] for row in targets})==len(CATALOG)
            and all(row['type']==definition[2] and library_routes.owned_paths(row,catalog) for row,definition in zip(targets,CATALOG)))


def managed_custom(row):
    """Only single-root libraries created by Lite qualify for removal."""
    if len(row['paths'])!=1:return False
    return bool(re.fullmatch(r'/media/jianwei/(?:custom/(?:[a-f0-9]{20}|[a-f0-9]{32})|private/[a-f0-9]{32})',row['paths'][0]))


def removal_blocker(c,emby,native,catalog,users,folders):
    from .library_routes import owned_paths,rules
    from .lite_emby import folder_key
    from .security import local_path
    lid=native['id']
    if len(native['paths'])!=1 or owned_paths(native,catalog)!=native['paths']:return '目录与其他库重叠或包含多个目录'
    if lid in db.setting('library_bindings',{}).values() or any(route['library_id']==lid for route in rules()):return '仍有入库绑定'
    if users and lid not in folders:return '无法确认原生观看权限编号'
    keys={folder_key(lid),folder_key(folders.get(lid,''))}
    for user in users:
        policy=user.get('Policy')
        if not isinstance(policy,dict):return '无法确认原生观看权限'
        if keys.intersection(folder_key(x) for x in policy.get('EnabledFolders') or []):return '仍有用户单独授权到该库'
    root=native['paths'][0]
    directory=local_path(config.ROOT/'library'/Path(root).relative_to('/media/jianwei'),[config.ROOT/'library'],exists=False)
    if directory.exists() and (not directory.is_dir() or next(directory.iterdir(),None) is not None):return 'SSD 目录包含内容'
    if c.execute("""SELECT 1 FROM resources WHERE retired_at IS NULL AND
            (starts_with(labels->>'library_path',%s) OR identity->>'library_id'=%s) LIMIT 1""",(str(directory)+os.sep,lid)).fetchone():
        return '仍有关联资源或映射'
    if c.execute("""SELECT 1 FROM jobs WHERE identity->>'library_id'=%s
            AND state NOT IN ('completed','cancelled','failed') LIMIT 1""",(lid,)).fetchone():return '仍有未完成入库任务'
    reply=emby.api('GET','/Items',params={'ParentId':lid,'Recursive':'true','Limit':2,'Fields':'Path','EnableTotalRecordCount':'true'}).json()
    items=reply.get('Items') if isinstance(reply,dict) else None
    # Native Emby can retain placeholder folders after their files are gone.
    if not (isinstance(items,list) and reply.get('TotalRecordCount')==len(items) and all(
        item.get('Type')=='Folder' and '..' not in Path(item.get('Path') or '').parts
        and (item.get('Path')==root or (item.get('Path') or '').startswith(root+'/')) for item in items)):
        return 'Emby 库存在条目或暂时无法确认空库'
    return ''


def remove_empty(emby,custom_id=None,name=None):
    from psycopg.types.json import Jsonb
    from .lite_emby import library_policy_ids
    removed=[];retained=[]
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922516)')
        catalog=record_catalog(emby.api('GET','/Library/VirtualFolders').json())
        candidates=[]
        if custom_id is not None:
            row=next((x for x in catalog if x['id']==custom_id),None)
            if not row:raise HTTPException(404,'媒体库已移除')
            if row['name']!=name or not managed_custom(row):raise HTTPException(409,'名称不一致或不是 Lite 创建的独立媒体库')
            candidates.append(row)
        else:
            if not catalog_complete(catalog):raise HTTPException(409,'请先确认 16 个分类都有独立入库库')
            for key,title,kind,_ in BASIC_LIBRARIES:
                if key not in ('movies','tv','animation'):continue
                root='/media/jianwei/basic/'+key
                native=next((row for row in catalog if root in row['paths']),None)
                if not native:continue
                if native['name']!=title or native['type']!=kind or native['paths']!=[root]:
                    retained.append({'name':native['name'],'reason':'目录或设置与 Lite 基础库不符'});continue
                candidates.append(native)
        users=emby.api('GET','/Users').json()
        if not isinstance(users,list):raise HTTPException(409,'Emby 未返回用户库权限，稍后重试')
        folders=library_policy_ids(emby) if users else {}
        for native in candidates:
            reason=removal_blocker(c,emby,native,catalog,users,folders)
            if reason:
                if custom_id is not None:raise HTTPException(409,reason+'，已保留媒体库')
                retained.append({'name':native['name'],'reason':reason});continue
            emby.api('POST','/Library/VirtualFolders/Delete',json={'Id':native['id'],'RefreshLibrary':False})
            removed.append(native)
        if removed:
            raw=emby.api('GET','/Library/VirtualFolders').json()
            if not isinstance(raw,list) or {str(x.get('ItemId')) for x in raw}!={r['id'] for r in catalog if r not in removed}:
                raise HTTPException(409,'Emby 目录列表已变化，尚未确认移除，请刷新检查')
            record_catalog(raw,confirmed_empty=True)
            ids=[row['id'] for row in removed]
            c.execute('DELETE FROM library_cover_tasks WHERE library_id=ANY(%s)',(ids,))
            c.execute("UPDATE settings SET value=value-%s::text[],updated_at=now() WHERE key='paused_library_ids'",(ids,))
            if custom_id is None:
                c.execute("INSERT INTO settings(key,value) VALUES('retired_basic_views',%s) ON CONFLICT(key) DO UPDATE SET value=settings.value||excluded.value",(Jsonb({row['id']:row for row in removed}),))
            db.audit('library_cleanup','已移除已验证的空库入口，未操作媒体文件',details={'removed':[row['name'] for row in removed]},conn=c)
    return {'ok':True,'removed':[row['name'] for row in removed],'retained':retained,
            'message':'已移除空库入口，未删除 SSD 或网盘文件' if custom_id else f'已移除 {len(removed)} 个重复空库，{len(retained)} 个需保留'}


def retire_empty_basic(emby):
    return remove_empty(emby)


def install(app,admin):
    @app.get('/api/libraries',dependencies=[Depends(admin)])
    def libraries():
        # Reading a settings page must not race bulk imports for Emby's API
        # slot. The worker refreshes this local catalog; tracking only queues it.
        catalog=db.setting('library_catalog_live',None)
        if catalog is None:
            rows=db.connectors('emby');existing=adapter(rows[0]).api('GET','/Library/VirtualFolders').json() if rows else []
            if existing:record_catalog(existing)
        else:existing=[{'Name':x['name'],'ItemId':x['id'],'Locations':x['paths'],'CollectionType':x['type']} for x in catalog]
        catalog=[{'name':x['Name'],'id':str(x['ItemId']),'paths':x.get('Locations',[]),'type':x.get('CollectionType') or ''} for x in existing]
        bindings=db.setting('library_bindings',{})
        from .library_routes import owned_paths,dedicated
        paused=db.setting('paused_library_ids',[])
        items=[]
        for item in definitions():
            selected=bindings.get(item['key'])
            linked=automatic_target(item['key'],catalog,selected)
            paths=owned_paths(linked,catalog) if linked else []
            owned=paths[0] if len(paths)==1 else item['emby_path'] if item['emby_path'] in paths else None
            actual=(linked or {}).get('type') or ''
            expected=item['type']
            compatible=bool(owned and not dedicated(linked) and ((not expected and not actual) or (expected=='music' and actual=='music') or (expected and expected!='music' and actual in ('',expected))))
            if owned:item=item|{'emby_path':owned,'local_path':str(config.ROOT/'library'/Path(owned).relative_to('/media/jianwei'))}
            items.append(item|{'compatible':compatible,'library_id':linked['id'] if linked else '', 'explicit_library_id':selected or '', 'library_name':linked['name'] if linked else '', 'native_type':actual if linked else None})
        from .library_art import cover_state
        covers=cover_state()
        return {'items':items,'complete_catalog':catalog_complete(catalog),'tracking':db.setting('library_sync_status',{}),
            'retired':db.setting('library_catalog_retired',{}),'emby':[x|{'cover':covers.get(x['id']),
            'owned':owned_paths(x,catalog),'custom':managed_custom(x),'dedicated':dedicated(x),'paused':x['id'] in paused} for x in ordered(catalog)]}
    @app.put('/api/libraries/bindings',dependencies=[Depends(admin)])
    def bind(body:LibraryBinding):
        expected=next((t for k,n,t in CATALOG if k==body.category),None)
        if expected is None:raise HTTPException(400,'请选择有效分类')
        from .lite_emby import HouseholdEmby,connection
        from .library_routes import dedicated,owned_paths
        emby=HouseholdEmby(connection())
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922516)')
            live=record_catalog(emby.api('GET','/Library/VirtualFolders').json())
            if body.library_id:
                target=next((r for r in live if r['id']==body.library_id),None)
                if not target:raise HTTPException(409,'媒体库已移除，请刷新后选择')
                if dedicated(target):raise HTTPException(409,'专属媒体库只接收绑定目录，不能用作公共分类目标')
                actual=target['type']
                if (not expected and actual) or (expected=='music' and actual!='music') or (expected and actual and actual!=expected):raise HTTPException(409,'分类与媒体库类型不兼容；纪录片应保留影视混合类型')
                paths=owned_paths(target,live)
                if len(paths)!=1 and '/media/jianwei/catalog/'+body.category not in paths:raise HTTPException(409,'请选择含唯一独占 SSD 入库目录的库')
            saved=db.setting('library_bindings',{})
            if body.library_id:saved[body.category]=body.library_id
            else:saved.pop(body.category,None)
            db.save_setting('library_bindings',saved)
            db.audit('library_binding','已更新分类入库目标；现有媒体、路径和观看记录未改动',body.category,{'library_id':body.library_id},conn=c)
        return {'ok':True,'message':'绑定已保存，仅后续整理使用；已入库资源保持原位置'}
    @app.post('/api/libraries/order',dependencies=[Depends(admin)])
    def order():
        rows=db.connectors('emby')
        if not rows:raise HTTPException(409,'请先连接 Emby')
        return apply_order(adapter(rows[0]))
    @app.post('/api/libraries/provision',dependencies=[Depends(admin)])
    def create(body:ProvisionLibraries|None=None):
        body=body or ProvisionLibraries()
        return provision(body.basic,body.switch_default_bindings,body.cover)
    @app.post('/api/libraries/retire-empty-basic',dependencies=[Depends(admin)])
    def retire():
        from .lite_emby import HouseholdEmby,connection
        return retire_empty_basic(HouseholdEmby(connection()))
    @app.post('/api/libraries/{lid}/remove-empty',dependencies=[Depends(admin)])
    def remove(lid:str,body:RemoveLibrary):
        from .lite_emby import HouseholdEmby,connection
        return remove_empty(HouseholdEmby(connection()),lid,body.name)
    @app.post('/api/libraries/custom',dependencies=[Depends(admin)])
    def custom(body:NewLibrary):
        from .lite_emby import HouseholdEmby,connection,apply_library_viewers
        from .library_routes import owned_paths
        name=' '.join(body.name.split())
        if not name or name in ('.','..') or any(x in name for x in ('/','\\','\x00')):raise HTTPException(400,'请输入不含路径符号的媒体库名称')
        if body.user_ids and not body.dedicated:raise HTTPException(400,'请在专属媒体库中指定家庭账号')
        emby=HouseholdEmby(connection())
        # Name reuse must never reattach a retired SSD folder and its media.
        path='/media/jianwei/'+('private/' if body.dedicated else 'custom/')+uuid.uuid4().hex
        item={'name':name,'type':'' if body.kind=='mixed' else body.kind,'emby_path':path}
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922516)')
            existing=emby.api('GET','/Library/VirtualFolders').json()
            record_catalog(existing)
            if body.dedicated:
                users=emby.api('GET','/Users').json()
                if not isinstance(users,list) or set(body.user_ids)-{u['Id'] for u in users if u.get('Policy') and not u['Policy'].get('IsAdministrator')}:
                    raise HTTPException(409,'家庭账号列表已更新，请刷新后选择')
            if not create_native(emby,item,existing):raise HTTPException(409,'目录已存在，请重新核对')
            catalog=record_catalog(emby.api('GET','/Library/VirtualFolders').json())
            result=next((row for row in catalog if path in row['paths']),None)
            if not result or result['name']!=name or result['type']!=item['type'] or owned_paths(result,catalog)!=[path]:
                raise HTTPException(409,'Emby 尚未确认新媒体库名称、类型和独占目录，请刷新核对')
            if body.dedicated:
                try:apply_library_viewers(emby,result['id'],set(body.user_ids))
                except Exception as error:
                    # Keep this empty library fenced until an administrator
                    # reviews access and explicitly resumes imports.
                    db.save_setting('paused_library_ids',list(dict.fromkeys(db.setting('paused_library_ids',[])+[result['id']])))
                    db.audit('library_access_pending','新建专属空库的权限尚未核实，已暂停入库',result['id'])
                    raise HTTPException(409,'专属空库已建立，权限未全部确认，已暂停入库。请刷新后核对观看权限再恢复入库') from error
            db.audit('library_custom','已创建独立媒体库目录',result['id'],conn=c)
        if body.cover:
            from . import library_art
            key={'movies':'movies','tvshows':'tv','music':'music','mixed':'documentary'}[body.kind]
            library_art.queue([(result['id'],key,name)])
        return {'ok':True,'library':result,'message':'专属库已建立，观看权限已核对，请绑定所需网盘目录' if body.dedicated else '已新增媒体库，可绑定分类或网盘目录'}
    @app.post('/api/libraries/covers',dependencies=[Depends(admin)])
    def covers():
        rows=db.connectors('emby')
        if not rows:raise HTTPException(409,'请先连接 Emby')
        from . import library_art
        catalog=record_catalog(adapter(rows[0]).api('GET','/Library/VirtualFolders').json())
        jobs=[]
        for row in catalog:
            path=next((p for p in row['paths'] if p.startswith(('/media/jianwei/catalog/','/media/jianwei/basic/','/media/jianwei/custom/','/media/jianwei/private/'))),'')
            if not path:continue
            key=Path(path).name;title=''
            if key not in library_art.TITLES:
                key={'movies':'movies','tvshows':'tv','music':'music','':'documentary'}.get(row['type'],'documentary');title=row['name']
            jobs.append((row['id'],key,title))
        library_art.queue(jobs)
        return {'ok':True,'message':f'已安排补齐 {len(jobs)} 个媒体库的封面'}
    @app.post('/api/libraries/tracking',dependencies=[Depends(admin)])
    def synchronize():
        import time
        db.save_setting('library_catalog_checked',0)
        db.save_setting('library_sync_status',{'state':'queued','requested_at':int(time.time()),'message':'已排队检查Emby分类目录；每次只核对一个网盘文件夹，播放优先'})
        return {'ok':True,'state':'queued','message':'已排队同步分类文件夹，后台自动继续；旧目录和资源保留'}


def cloud_directory(account,identity,meta,title):
    """Readable provider folders, independent from SSD artwork storage."""
    from .security import safe_name,cloud_path
    from .adapters import Deferred
    from . import library_routes
    key=classify(identity,meta);target=binding(identity,meta);name=target['name'] if target else next(n for k,n,t in CATALOG if k==key)
    standard=account['config']['root'].rstrip('/')+'/见微媒体库/'+safe_name(name)
    if target and account.get('id'):
        standard=cloud_folders(account,db.setting('library_catalog_live',[])).get(target['id'],standard)
    prefix=standard+'/'
    routes=library_routes.rules() if account.get('id') else []
    if identity.get('library_route_id') or target and library_routes.dedicated(target):
        route=next((x for x in routes if x['id']==identity.get('library_route_id') and x['account_id']==str(account['id'])
                    and x['library_id']==identity.get('library_id') and x.get('enabled',True)),None)
        if not route:raise Deferred('目标网盘与专属目录绑定不一致，未移动文件',retry_after=900)
        prefix=cloud_path(route['path'],account['config']['root']).rstrip('/')+'/'
    def checked(path):
        actual=library_routes.for_resource({'connector_id':account.get('id'),'path':path},routes)
        if (actual or {}).get('id')!=identity.get('library_route_id'):
            raise Deferred('目标目录与其他专属规则重叠，未移动文件',retry_after=900)
        return path
    if identity.get('media_type')=='tv' and account.get('id'):
        import posixpath,re
        from collections import Counter
        from .security import cloud_path
        # Reuse a verified same-show folder, including custom year/ID names and
        # Season 1 spelling. No directory discovery calls or title-only guessing.
        with db.tx() as c:
            rows=c.execute("""SELECT path,identity FROM resources WHERE connector_id=%s AND available AND retired_at IS NULL
              AND verified_at IS NOT NULL AND emby_item_id<>'' AND identity->>'source'=%s AND identity->>'media_id'=%s
              AND identity->>'media_type' IN ('tv','series') ORDER BY last_seen_at DESC LIMIT 200""",(account['id'],identity.get('source','tmdb'),str(identity['media_id']))).fetchall()
        existing=[];bases=[]
        for row in rows:
            path=cloud_path(row['path'],account['config']['root']);parent=posixpath.dirname(path)
            if not parent.startswith(prefix):continue
            relative=parent[len(prefix):].split('/')
            if len(relative)==2 and re.fullmatch(r'Season\s*\d{1,3}',relative[1],re.I):
                bases.append(prefix+relative[0])
                if int(row['identity'].get('season') or 0)==int(identity.get('season') or 0):existing.append(parent)
        if existing:return checked(Counter(existing).most_common(1)[0][0])
        if bases:
            path=Counter(bases).most_common(1)[0][0]
            return checked(path+('/Season %02d'%int(identity['season']) if identity.get('season') else ''))
    path=prefix+safe_name(title)
    if identity.get('media_type')=='tv' and identity.get('season'):path+='/Season %02d'%int(identity['season'])
    return checked(path)

def ensure_directory(cloud,path):
    from .security import cloud_path
    from .adapters import UpstreamError
    root=cloud.cfg['root'].rstrip('/') or '/';cloud_path(path,root)
    current=root.rstrip('/')
    for part in filter(None,path[len(root):].strip('/').split('/')):
        current+='/'+part
        try:
            result=cloud.stat(current)
            if not result.get('is_dir'):raise UpstreamError('分类目录与已有文件重名，请修正',permanent=True)
        except UpstreamError as e:
            if e.status!=404:raise
            try:cloud.call('mkdir',{'path':current})
            except UpstreamError as conflict:
                # The folder may have been created by a concurrent import.
                if conflict.status!=409 or not cloud.stat(current).get('is_dir'):raise

def place_resource(job,entry,meta):
    if not entry.get('connector_id'):return
    from .adapters import Deferred
    from .media_move import move
    account=next((x for x in db.connectors('openlist') if str(x['id'])==entry['connector_id']),None)
    if not account:raise Deferred('等待恢复网盘连接后整理文件',retry_after=300)
    from . import library_routes
    route=library_routes.for_resource(entry)
    identity=job['identity']
    if route:
        if identity.get('library_id')!=route['library_id']:raise Deferred('入库目录规则已变化，未移动文件',retry_after=900)
        identity=identity|{'library_route_id':route['id']}
    elif identity.get('library_route_id'):
        raise Deferred('原专属目录绑定已变化，未移动文件',retry_after=900)
    directory=cloud_directory(account,identity,meta,meta['_title'])
    entry['path']=move(entry['id'],account,directory,create_directory=True,allow_alternate=True)


def cloud_folders(account,catalog):
    """Give two same-name native libraries distinct, stable cloud paths."""
    import unicodedata
    from .security import digest,safe_name
    def fingerprint(path):return unicodedata.normalize('NFKC',path).casefold()
    prefix=account['config']['root'].rstrip('/')+'/见微媒体库/'
    saved=db.setting('cloud_folders:'+str(account['id']),{})
    from .library_routes import dedicated
    desired={item['id']:prefix+safe_name(item['name']) for item in catalog if not dedicated(item)}
    occupied=set()
    # Existing assignments take precedence, including a persisted suffix.
    for lid,path in sorted(desired.items(),key=lambda entry:(entry[0] not in saved,entry[0])):
        fallback=path[:len(prefix)+146]+' ['+digest(lid)[:10]+']'
        previous=saved.get(lid)
        if previous in (path,fallback) and fingerprint(previous) not in occupied:path=previous
        elif fingerprint(path) in occupied:path=fallback
        occupied.add(fingerprint(path));desired[lid]=path
    return desired


def _sync_one():
    """One bounded folder mutation per pass; never recursively delete media."""
    import time
    from psycopg.types.json import Jsonb
    from .adapters import OpenList,UpstreamError
    rows=db.connectors('emby')
    if not rows:return False
    if time.time()-db.setting('library_catalog_checked',0)>900:
        raw=adapter(rows[0]).api('GET','/Library/VirtualFolders').json()
        record_catalog(raw)
    # Creating a missing category directory never moves existing media. The
    # normal account gate gives playback priority; continuous imports must not
    # postpone this local catalog / bounded directory work forever.
    libraries=db.setting('library_catalog_live',[])
    for account in db.connectors('openlist'):
        if account['config'].get('read_only') or account['config'].get('driver') in ('QuarkTV','UCTV'):continue
        key='cloud_folders:'+str(account['id']);saved=db.setting(key,{})
        desired=cloud_folders(account,libraries)
        error_key='cloud_folder_retry:'+str(account['id'])
        retries=db.setting(error_key,{})
        for lid,path in desired.items():
            if saved.get(lid)==path:continue
            prior=retries.get(lid,{})
            if prior.get('path')==path and prior.get('retry_at',0)>time.time():continue
            try:ensure_directory(OpenList(account),path)
            except UpstreamError as error:
                delay=max(60,error.retry_after or 0,21600 if error.permanent else 0)
                retries[lid]={'path':path,'retry_at':int(time.time())+delay,'message':error.safe_message}
                db.save_setting(error_key,retries)
                return True
            saved[lid]=path
            with db.tx() as c:
                c.execute("INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(key,Jsonb(saved)))
                c.execute("INSERT INTO index_cursors(connector_id,path) VALUES(%s,%s) ON CONFLICT DO NOTHING",(account['id'],path))
            if retries.pop(lid,None):db.save_setting(error_key,retries)
            return True
        for lid,path in list(saved.items()):
            if lid in desired:continue
            # Removing an Emby library removes a catalog entry, not its source
            # media. Never move/remove remote folders or rewrite resource paths.
            retired=db.setting('cloud_folders_retired:'+str(account['id']),{})
            retired[lid]=path;db.save_setting('cloud_folders_retired:'+str(account['id']),retired)
            saved.pop(lid);db.save_setting(key,saved)
            db.audit('library_cloud_sync','媒体库已移除；网盘目录、资源及映射保留，后续入库等待重新绑定',account['id'])
            return True
    return False


def sync_one():
    import time
    from .adapters import Deferred
    try:
        changed=_sync_one()
        state=db.setting('library_sync_status',{})
        if changed or state.get('state') in ('queued','running','waiting'):
            # Active imports deliberately defer cloud mutations. Only call a
            # queued tracking complete after all desired paths are recorded.
            catalog=db.setting('library_catalog_live',[])
            ready=db.setting('library_catalog_checked',0)>state.get('requested_at',0)
            errors=[]
            for account in db.connectors('openlist'):
                if account['config'].get('read_only') or account['config'].get('driver') in ('QuarkTV','UCTV'):continue
                saved=db.setting('cloud_folders:'+str(account['id']),{})
                desired=cloud_folders(account,catalog)
                ready=ready and all(saved.get(lid)==path for lid,path in desired.items())
                for lid,error in db.setting('cloud_folder_retry:'+str(account['id']),{}).items():
                    if desired.get(lid)==error['path'] and saved.get(lid)!=error['path']:
                        errors.append(account['name']+' · '+error['path']+' · '+error['message'])
            message='分类文件夹同步完成，已有文件保留' if ready else '按账号预算逐目录同步，播放优先'
            db.save_setting('library_sync_status',state|{'state':'completed' if ready else 'waiting' if errors else 'running','updated_at':int(time.time()),'message':message,'errors':errors[:12]})
        return changed
    except Deferred as error:
        state=db.setting('library_sync_status',{})
        if state:db.save_setting('library_sync_status',state|{'state':'waiting','message':error.safe_message,'updated_at':int(time.time())})
        return False
