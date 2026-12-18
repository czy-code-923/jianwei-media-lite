"""Managed cast metadata and bounded SSD portraits for native Emby."""
import json,re,time,uuid,shutil
from pathlib import Path
from xml.etree import ElementTree as ET
from psycopg.types.json import Jsonb
from . import db,config,artwork
from .security import digest,local_path,redacted_error
from .adapters import Emby,Deferred,UpstreamError

_usage_cache={}
FIELDS='Path,People,ProviderIds,Overview,Genres,Studios,Tags,Taglines,SortName,OriginalTitle,DateCreated,ProductionLocations,DisplayPreferencesId,CustomRating,LockedFields'
PROVIDERS={'tmdb':'Tmdb','tvdb':'Tvdb'}
POLICY_KEY='people_policy_v1'


def enabled():
    return bool(db.setting('automation',{}).get('people_images'))


def strip_credits(value):
    changed=False
    if isinstance(value,dict):
        for key in list(value):
            if key in ('credits','aggregate_credits','cast','crew','guest_stars','characters'):
                del value[key]
                changed=True
            elif strip_credits(value[key]):changed=True
    elif isinstance(value,list):
        for item in value:
            if strip_credits(item):changed=True
    return changed


def cast(meta):
    result=[]
    for p in (meta.get('credits') or {}).get('cast',[])[:30]:
        if not p.get('name'):continue
        pid=str(p.get('id') or '')
        source=p.get('source','tmdb')
        result.append({'id':pid if pid.isdigit() else '', 'name':p['name'],'character':p.get('character') or '',
                       'source':source,'profile_url':p.get('profile_url') if source=='tvdb' else artwork.tmdb_image(p.get('profile_path'),'w185')})
    return result


def set_nfo_cast(root,meta):
    for node in root.findall('actor'):root.remove(node)
    for person in cast(meta):
        actor=ET.SubElement(root,'actor')
        ET.SubElement(actor,'name').text=person['name']
        ET.SubElement(actor,'role').text=person['character']
        if person['id'] and person['source'] in PROVIDERS:
            ET.SubElement(actor,person['source']+'id').text=person['id']


def native_cast(actors):
    return [{'Name':p['name'],'Role':p['character'],'Type':'Actor',
             'ProviderIds':{PROVIDERS[p['source']]:p['id']} if p['id'] and p['source'] in PROVIDERS else {}} for p in actors]


def native_items(emby,ids):
    return emby.api('GET','/Items',params={'Ids':','.join(ids),'Fields':FIELDS,'Limit':len(ids)}).json().get('Items',[])


def policy_one():
    """Revisit owned mappings one at a time after installation or a toggle."""
    from .background_budget import busy
    active=enabled()
    state=db.setting(POLICY_KEY,{})
    if state.get('enabled')!=active:
        state={'enabled':active,'cursor':str(uuid.UUID(int=0))}
        db.save_setting(POLICY_KEY,state)
    if state.get('complete') or busy() or state.get('retry_at',0)>time.time():return False
    accounts=db.connectors('emby')
    if not accounts:return False
    with db.tx() as c:
        row=c.execute("""SELECT id,identity,emby_item_id,labels FROM resources WHERE id>%s AND retired_at IS NULL
          AND verified_at IS NOT NULL AND emby_item_id<>'' AND labels ? 'library_path' AND identity->>'media_type' IN ('movie','tv')
          AND NOT labels ? 'replica_of' ORDER BY id LIMIT 1""",(state['cursor'],)).fetchone()
    if not row:
        db.save_setting(POLICY_KEY,state|{'complete':True})
        return False
    try:
        sync_owned(Emby(accounts[0]),row,active)
    except (UpstreamError,Deferred) as exc:
        if isinstance(exc,Deferred) or not exc.permanent:
            db.save_setting(POLICY_KEY,state|{'retry_at':int(time.time())+max(30,getattr(exc,'retry_after',0) or 0)})
            return False
        db.audit('people_policy_error',redacted_error(exc),row['id'])
    if enabled()==active:db.save_setting(POLICY_KEY,{'enabled':active,'cursor':str(row['id'])})
    return True


def sync_owned(emby,row,active):
    from . import media,workflow
    from .security import GuardError
    root=config.ROOT/'library'
    try:path=local_path(row['labels']['library_path'],[root])
    except (FileNotFoundError,GuardError):return
    ident=row['identity'];native=workflow.emby_paths([str(path)])[0]
    is_tv=ident['media_type']=='tv'
    base=path.parent.parent if is_tv and re.fullmatch(r'Season \d{1,3}',path.parent.name) else path.parent
    if not (base/'resource-manifest.json').is_file():return
    if active:
        meta=media.metadata(ident,path.stem)
    else:
        meta={}
        asset={k:v for k,v in ident.items() if k!='episode'}
        for identity in (ident,asset) if ident!=asset else (ident,):
            cache=config.ROOT/'metadata'/digest(media.asset_key(identity))/'metadata.json'
            if cache.is_file():
                with media.metadata_guard(identity):
                    cache=local_path(cache,[config.ROOT/'metadata'])
                    saved=json.loads(cache.read_text(encoding='utf-8'))
                    changed=strip_credits(saved)
                    if saved.pop('_people_complete',None) is not None:changed=True
                    if changed:media.atomic_write(cache,json.dumps(saved,ensure_ascii=False,indent=2).encode())
    files={path.with_suffix('.nfo'),base/('tvshow.nfo' if is_tv else 'movie.nfo')}
    if is_tv and path.parent!=base:files.add(path.parent/'season.nfo')
    for file in files:
        if file.is_file():
            file=local_path(file,[root])
            if file.stat().st_size>1024*1024:continue
            try:xml=ET.parse(file).getroot()
            except ET.ParseError:continue
            if active and not cast(meta) or not active and not xml.findall('actor'):continue
            set_nfo_cast(xml,meta)
            media.atomic_write(file,ET.tostring(xml,encoding='utf-8',xml_declaration=True))
    items=native_items(emby,[row['emby_item_id']])
    if len(items)!=1 or items[0].get('Path')!=native:return
    item=items[0];targets=[item]
    if is_tv:
        parent_ids=[str(item[k]) for k in ('SeriesId','SeasonId') if item.get(k)]
        if parent_ids:
            series_path=workflow.emby_paths([str(base)])[0]
            targets.extend(parent for parent in native_items(emby,parent_ids)
                           if (parent.get('Type')=='Series' and parent.get('Path')==series_path)
                           or (parent.get('Type')=='Season' and str(parent.get('SeriesId'))==str(item.get('SeriesId'))
                               and (not parent.get('Path') or parent['Path']==workflow.emby_paths([str(path.parent)])[0])))
    for target in targets:
        if active and target.get('Type') in ('Movie','Series'):
            enqueue(target['Id'],meta)
        if not active and target.get('People'):
            emby.api('POST','/Items/'+str(target['Id']),json=target|{'People':[]})

def usage():
    path=config.ROOT/'metadata'/'_people'
    key=str(path);saved=_usage_cache.get(key,{})
    if time.monotonic()-saved.get('at',-120)<60:return saved['bytes']
    total=0
    for p in path.glob('*.jpg'):
        try:
            if p.is_file() and not p.is_symlink():total+=p.stat().st_size
        except FileNotFoundError:pass
    _usage_cache.clear();_usage_cache[key]={'at':time.monotonic(),'bytes':total}
    return total

def capacity():
    from .automation import settings
    disk=shutil.disk_usage(config.ROOT)
    reserve=float((config.DEFAULT_POLICY|db.setting('policy',{})).get('min_free_gb',50))*1024**3
    return {'people_owned_bytes':usage(),'people_reserved_bytes':usage()*4,'people_budget_mib':settings()['people_budget_mib'],
            'disk_total_bytes':disk.total,'disk_free_bytes':disk.free,'reserve_bytes':int(reserve),
            'note':'人物预算仅限演职员小图，已预留缓存与Emby原生副本余量，不是全部海报的容量上限。电影、剧集、季、单集图片存于本地SSD；人物按资料ID复用。低于磁盘安全水位时暂停新增人物图。'}

def allowed():
    from .automation import settings
    policy=settings()
    # Images are duplicated into the URL cache and native Emby store. Reserve
    # four times owned bytes rather than pretending only this directory exists.
    return policy['people_images'] and usage()*4+1024**2<=policy['people_budget_mib']*1024**2 and shutil.disk_usage(config.ROOT).free>float((config.DEFAULT_POLICY|db.setting('policy',{})).get('min_free_gb',50))*1024**3

def enqueue(item_id,meta):
    if not enabled():return
    actors=cast(meta)
    if not actors:return
    key='people_queue:'+str(item_id);signature=digest(json.dumps(actors,sort_keys=True))
    with db.tx() as c:
        prior=c.execute('SELECT value FROM settings WHERE key=%s FOR UPDATE',(key,)).fetchone()
        if prior and prior['value'].get('signature')==signature:return
        value={'signature':signature,'revision':str(uuid.uuid4()),'item_id':str(item_id),'cast':actors,'cursor':0,'next_run':0,'state':'queued'}
        c.execute('INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()', (key,Jsonb(value)))

def one():
    from .background_budget import busy,playback_active
    if not enabled() or busy() or playback_active():return False
    with db.tx() as c:
        row=c.execute("SELECT key,value FROM settings WHERE key LIKE 'people_queue:%%' AND value->>'state'='queued' AND (value->>'next_run')::bigint<extract(epoch FROM now()) ORDER BY updated_at FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not row:return False
        value=dict(row['value']);c.execute("UPDATE settings SET value=value||%s WHERE key=%s",(Jsonb({'next_run':int(time.time())+300}),row['key']))
    try:
        accounts=db.connectors('emby')
        if not accounts:raise Deferred('人物图片等待Emby连接',retry_after=300)
        emby=Emby(accounts[0]);items=native_items(emby,[value['item_id']])
        if not items:raise Deferred('人物图片等待原生媒体识别',retry_after=300)
        item=items[0];people=item.get('People') or []
        if not people and not value.get('seeded') and not item.get('LockData'):
            item['People']=native_cast(value['cast'])
            emby.api('POST','/Items/'+value['item_id'],json=item);value['seeded']=True;value['next_run']=int(time.time())+30
        else:
            actor=value['cast'][value['cursor']]
            provider=PROVIDERS.get(actor.get('source','tmdb'))
            portrait=actor.get('profile_url') or artwork.tmdb_image(actor.get('profile_path'),'w185')
            matches=[p for p in people if p.get('Name')==actor['name'] and p.get('Id')]
            if provider and str(actor.get('id','')).isdigit() and portrait and len(matches)==1:
                if not allowed():raise Deferred('人物头像等待磁盘预算，演员资料已保留',retry_after=21600)
                person=matches[0];pid=str(person['Id'])
                existing=emby.api('GET','/Items',params={'Ids':pid,'Fields':'ProviderIds','Limit':1}).json().get('Items',[])
                if existing and str((existing[0].get('ProviderIds') or {}).get(provider,actor['id']))==str(actor['id']):
                    path=config.ROOT/'metadata'/'_people'/(provider.lower()+'-'+str(actor['id'])+'.jpg')
                    if artwork.fetch(portrait,path):artwork.sync_item(emby,pid,{'Primary':path})
            value['cursor']+=1;value['next_run']=int(time.time())+5
            if value['cursor']>=len(value['cast']):value['state']='completed'
        value.pop('error',None);value['attempts']=0
    except Exception as exc:
        value['error']=redacted_error(exc);value['next_run']=int(time.time())+max(60,getattr(exc,'retry_after',300))
        if not isinstance(exc,Deferred):
            value['attempts']=value.get('attempts',0)+1
            if value['attempts']>=5:value['state']='failed';db.audit('people_artwork_error',value['error'],value['item_id'])
    with db.tx() as c:c.execute("UPDATE settings SET value=%s,updated_at=now() WHERE key=%s AND value->>'revision'=%s",(Jsonb(value),row['key'],value['revision']))
    return True
