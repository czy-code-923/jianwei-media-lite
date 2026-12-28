"""Longest directory-boundary route wins; private libraries remain private."""
import json,uuid
from pathlib import PurePosixPath
from psycopg.types.json import Jsonb
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from . import db,config
from .security import account_path,digest,local_path,GuardError


def rules():return db.setting('library_folder_routes',[])


def for_resource(resource,items=None):
    cid=str(resource.get('connector_id') or '');path=resource['path']
    matches=[r for r in (rules() if items is None else items) if r['account_id']==cid and (path==r['path'] or path.startswith(r['path'].rstrip('/')+'/'))]
    return max(matches,key=lambda r:len(r['path'])) if matches else None


def identity(resource,value):
    route=for_resource(resource)
    return value|{'library_id':route['library_id'],'library_route_id':route['id']} if route else value


def require_active(resource):
    from .adapters import Deferred
    route=for_resource(resource)
    if route and (not route.get('enabled',True) or route['library_id'] in db.setting('paused_library_ids',[])):
        raise Deferred('专属媒体库已停用，保留目录绑定且不回退公共库；启用后继续',retry_after=3600)


def owned_paths(row,catalog=None):
    catalog=db.setting('library_catalog_live',[]) if catalog is None else catalog
    others=[PurePosixPath(p) for other in catalog if other['id']!=row['id'] for p in other.get('paths',[])]
    paths=[]
    for value in row.get('paths',[]):
        path=PurePosixPath(value)
        if (not value.startswith('/media/jianwei/') or str(path)!=value or '..' in path.parts or '\\' in value
                or any(path.is_relative_to(other) or other.is_relative_to(path) for other in others)):continue
        paths.append(value)
    return list(dict.fromkeys(paths))


def dedicated(row):
    return any(p.startswith('/media/jianwei/private/') for p in row.get('paths',[]))


def target(identity):
    from .adapters import Deferred
    lid=identity.get('library_id')
    if not lid:return None
    if str(lid) in db.setting('paused_library_ids',[]):raise Deferred('目标专属媒体库已停用，未入库或回退公共分类',retry_after=3600)
    rid=identity.get('library_route_id')
    route=next((r for r in rules() if r['id']==rid),None) if rid else None
    if rid and (not route or route['library_id']!=str(lid)):
        raise Deferred('专属目录绑定已变化，请重新核对入库目标',retry_after=900)
    if route and not route.get('enabled',True):raise Deferred('专属目录入库规则已停用，未回退公共分类',retry_after=3600)
    row=next((r for r in db.setting('library_catalog_live',[]) if r['id']==str(lid)),None)
    if not row:raise Deferred('专属入库媒体库已移除，请修改文件夹绑定；未回退公共分类库',retry_after=900)
    expected={'movie':'movies','tv':'tvshows','series':'tvshows','music':'music'}.get(identity.get('media_type'))
    if not expected or (row.get('type') or expected=='music') and row.get('type')!=expected:raise Deferred('专属媒体库类型与资料不符，请检查文件夹绑定',retry_after=900)
    paths=owned_paths(row)
    if len(paths)!=1:raise Deferred('专属媒体库需要唯一且与其他库不重叠的媒体管家SSD目录，请检查目录绑定',retry_after=900)
    return row|{'paths':paths}


class Route(BaseModel):
    id:uuid.UUID=Field(default_factory=uuid.uuid4)
    account_id:uuid.UUID
    path:str=Field(max_length=2048)
    library_id:str=Field(min_length=1,max_length=128,pattern=r'^[A-Za-z0-9_-]+$')
    enabled:bool=True

class Routes(BaseModel):
    items:list[Route]=Field(max_length=100)
    paused_library_ids:list[str]|None=Field(default=None,max_length=100)
    revision:str|None=Field(default=None,max_length=64)


def route_state(conn):
    data={x['key']:x['value'] for x in conn.execute("SELECT key,value FROM settings WHERE key IN ('library_folder_routes','paused_library_ids')")}
    items=data.get('library_folder_routes',[]);paused=data.get('paused_library_ids',[])
    return {'items':items,'paused_library_ids':paused,'revision':digest(json.dumps([items,paused],sort_keys=True))}


def save_routes(body):
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922516)')
        current=route_state(c)
        previous={r['id']:r for r in current['items']}
        if body.revision!=current['revision'] and (body.revision or previous or current['paused_library_ids']):
            raise HTTPException(409,'目录规则已更新，请刷新列表后重试')
        accounts={str(r['id']):r for r in db.connectors('openlist',False)}
        catalog=db.setting('library_catalog_live',[])
        known={r['id']:r for r in catalog}
        values=[];seen=set();ids=set()
        for r in body.items:
            value=r.model_dump(mode='json');rid=value['id'];cid=value['account_id']
            if rid in ids:raise HTTPException(400,'目录规则编号不能重复')
            ids.add(rid)
            old=previous.get(rid)
            # Preserve orphaned and paused rules when editing a different
            # drive. They still fence their directories from public imports.
            if not old or old!=value and (value['enabled'] or old|{'enabled':False}!=value):
                account=accounts.get(cid)
                if not account:raise HTTPException(409,'网盘账号已移除，请刷新')
                root=account['config']['root']
                try:path=account_path(r.path.strip(),root)
                except GuardError as e:raise HTTPException(400,str(e)) from e
                if PurePosixPath(path)==PurePosixPath(root) or '见微副本' in PurePosixPath(path).parts:
                    raise HTTPException(400,'请指定盘内媒体子目录，不能绑定整个网盘或副本目录')
                value['path']=path
                selected=known.get(r.library_id)
                if not selected:raise HTTPException(409,'目标媒体库已移除，请刷新')
                if len(owned_paths(selected,catalog))!=1:raise HTTPException(409,'请选择只有一个独占 SSD 入库目录的库，或先添加独占目录')
            key=(cid,value['path'])
            if key in seen:raise HTTPException(400,'同一账号文件夹不能重复绑定')
            seen.add(key);values.append(value)
        settings={'library_folder_routes':values}
        if body.paused_library_ids is not None:
            if set(body.paused_library_ids)-known.keys()-set(current['paused_library_ids']):
                raise HTTPException(409,'暂停名单包含已移除媒体库，请刷新')
            settings['paused_library_ids']=list(dict.fromkeys(body.paused_library_ids))
        for key,value in settings.items():c.execute('INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()',(key,Jsonb(value)))
        db.audit('library_folder_routes','专属文件夹入库绑定与入库开关已保存；不扩大观看权限',conn=c)
    return {'ok':True,'message':'已保存入库设置，已有文件和观看权限保持不变'}


def install(app,admin):
    @app.get('/api/libraries/folder-routes',dependencies=[Depends(admin)])
    def view():
        with db.tx() as c:state=route_state(c)
        accounts=[{'id':str(row['id']),'name':row['name'],'root':row['config'].get('root','/'),'enabled':row['enabled']}
                  for row in db.connectors('openlist',False)]
        catalog=db.setting('library_catalog_live',[])
        return state|{'libraries':[x|{'owned':owned_paths(x,catalog),'dedicated':dedicated(x)} for x in catalog],
            'accounts':accounts,'presets':db.setting('dedicated_library_presets',[])}

    @app.post('/api/libraries/{lid}/ssd-directory',dependencies=[Depends(admin)])
    def prepare_directory(lid:str):
        import re
        from .lite_emby import HouseholdEmby,connection
        from . import libraries
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',lid):raise HTTPException(400,'媒体库编号无效')
        emby=HouseholdEmby(connection())
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(67922516)')
            catalog=libraries.record_catalog(emby.api('GET','/Library/VirtualFolders').json())
            selected=next((x for x in catalog if x['id']==lid),None)
            if not selected:raise HTTPException(404,'媒体库已移除')
            owned=owned_paths(selected,catalog)
            if len(owned)>1:raise HTTPException(409,'目标库有多个可写目录，请先在 Emby 核对')
            if owned:return {'ok':True,'path':owned[0],'message':'已有媒体管家 SSD 目录，未重复添加'}
            path='/media/jianwei/dedicated/'+lid
            if not owned_paths(selected|{'paths':[path]},catalog):
                raise HTTPException(409,'专属 SSD 目录与其他库重叠，未添加')
            root=config.ROOT/'library'
            directory=local_path(root/'dedicated'/lid,[root],exists=False)
            if directory.exists() and (not directory.is_dir() or next(directory.iterdir(),None) is not None):
                raise HTTPException(409,'该 SSD 目录已有内容，未自动挂入其他媒体库')
            directory.mkdir(parents=True,exist_ok=True)
            emby.api('POST','/Library/VirtualFolders/Paths',json={'Id':lid,'Path':path,'RefreshLibrary':False})
            catalog=libraries.record_catalog(emby.api('GET','/Library/VirtualFolders').json())
            if not any(x['id']==lid and owned_paths(x,catalog)==[path] for x in catalog):raise HTTPException(409,'Emby 尚未确认独占 SSD 目录，请刷新核对')
            db.audit('dedicated_library_directory','已添加独立 SSD 入库目录，原有目录和用户权限保持',lid,conn=c)
        return {'ok':True,'path':path,'message':'专属 SSD 目录已就绪，可保存文件夹规则'}

    @app.put('/api/libraries/folder-routes',dependencies=[Depends(admin)])
    def save(body:Routes):
        return save_routes(body)


def apply_job(job):
    from .adapters import Deferred
    if job['context'].get('organized'):return job['identity']
    entries=job['context'].get('files',[])
    items=rules();routes=[for_resource(e,items) for e in entries]
    destinations={r['library_id'] if r else '' for r in routes}
    if len(destinations)>1 or job['identity'].get('library_id') and any(d and d!=job['identity']['library_id'] for d in destinations):
        raise Deferred('同一入库任务跨越不同专属媒体库，请分开处理；未自动合并到公共库',retry_after=900)
    if any(r and not r.get('enabled',True) for r in routes):
        raise Deferred('专属目录入库规则已停用，未回退公共分类',retry_after=3600)
    old=job['identity'].get('library_route_id')
    if old and old not in {r['id'] for r in routes if r}:
        raise Deferred('文件与原专属目录绑定不一致，请重新核对目标',retry_after=900)
    if not routes or not routes[0]:return job['identity']
    result=job['identity']|{'library_id':routes[0]['library_id'],'library_route_id':routes[0]['id']}
    target(result)
    with db.tx() as c:
        c.execute('UPDATE jobs SET identity=%s WHERE id=%s',(Jsonb(result),job['id']))
        for e,route in zip(entries,routes):
            if e.get('id'):c.execute('UPDATE resources SET identity=identity||%s WHERE id=%s',
                (Jsonb({'library_id':route['library_id'],'library_route_id':route['id']}),e['id']))
    job['identity'].update(result)
    return result
