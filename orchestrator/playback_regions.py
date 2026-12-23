"""Offline IP classification for playback delivery. Unknown networks use relay."""
import ipaddress
import json
import mmap
from functools import lru_cache
from pathlib import Path

from fastapi import Depends,HTTPException,Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel,Field
from starlette.concurrency import run_in_threadpool

from . import config,db
from .region_format import MAGIC

PROVINCES=tuple(json.loads(Path(__file__).with_name('playback_provinces.json').read_text(encoding='utf-8')))
VERSION='ip2region-v3.15.0'


class RegionPolicy(BaseModel):
    enabled:bool=False
    apply_to_default:bool=False
    provinces:list[str]=Field(default_factory=list,max_length=len(PROVINCES))
    auto_update:bool=True


def paths():
    # Installed data is optional and can be delivered with this deployment or
    # built from the fixed source with scripts/build_playback_regions.py.
    from .region_update import manifest
    geo=config.ROOT/'geo'
    current=manifest().get('directory')
    roots=((geo/current,) if current else ())+(geo,Path(__file__).with_name('geo'))
    return tuple(next((f for root in roots if (f:=root/f'{VERSION}-v{family}.bin').is_file()),roots[0]/f'{VERSION}-v{family}.bin') for family in (4,6))


@lru_cache(maxsize=4)
def _map(path, mtime, size):
    with path.open('rb') as stream:
        return mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_READ)


def _data(path,width):
    try:
        stat=path.stat()
        if stat.st_size<=len(MAGIC) or (stat.st_size-len(MAGIC))%(width*2+1):return None
        data=_map(path,stat.st_mtime_ns,stat.st_size)
        return data if data[:len(MAGIC)]==MAGIC else None
    except (OSError,ValueError):return None


def public_address(address):
    try:ip=ipaddress.ip_address(address)
    except ValueError:return None
    if getattr(ip,'ipv4_mapped',None):ip=ip.ipv4_mapped
    return ip if ip.is_global else None


def identify(address):
    ip=public_address(address)
    if ip is None:return ''
    needle=ip.packed;width=len(needle);stride=width*2+1
    data=_data(paths()[ip.version==6],width)
    if data is None:return ''
    low,high=0,(len(data)-len(MAGIC))//stride
    while low<high:
        mid=(low+high)//2;start=len(MAGIC)+mid*stride
        if needle<data[start:start+width]:high=mid
        elif needle>data[start+width:start+2*width]:low=mid+1
        else:
            idx=data[start+2*width]
            return PROVINCES[idx] if idx<len(PROVINCES) else ''
    return ''


def policy():return RegionPolicy().model_dump()|db.setting('playback_regions',{})


def mode_for(mode, line, ip, *, province=None):
    if mode!='auto':return mode
    if line and not line.get('regional'):return mode
    allowed='direct' if (line or {}).get('regional_direct_only') else 'auto'
    selected=(line or {}).get('provinces')
    if selected is None:
        settings=policy()
        if not line and not (settings['enabled'] and settings['apply_to_default']):return mode
        selected=settings['provinces'] if settings['enabled'] else []
    if province is None:province=identify(ip)
    return allowed if province and province in selected else 'proxy'


def install(app, admin):
    def status():
        from .region_update import manifest
        paths4,paths6=paths()
        return {'settings':policy(),'provinces':PROVINCES,'ipv4':bool(_data(paths4,4)),
                'ipv6':bool(_data(paths6,16)),'data_version':VERSION,'dataset':manifest(),
                'update':db.setting('region_update_status',{}),'requested_at':db.setting('region_update_requested',0)}

    @app.get('/api/playback/regions',dependencies=[Depends(admin)])
    def view():return status()

    @app.post('/api/playback/regions/update',dependencies=[Depends(admin)])
    def request_update():
        import time
        db.save_setting('region_update_requested',int(time.time()))
        return {'ok':True,'message':'已排队更新 IPv4 / IPv6。更新期间继续使用当前数据。'}

    @app.put('/api/playback/regions',dependencies=[Depends(admin)])
    def save(body:RegionPolicy):
        if set(body.provinces)-set(PROVINCES):raise HTTPException(400,'省份超出可选范围')
        if body.enabled and body.provinces and (not _data(paths()[0],4) or not _data(paths()[1],16)):
            raise HTTPException(409,'请选择已就绪的 IPv4 和 IPv6 离线数据库后再启用地区直链')
        values=body.model_dump(); values['provinces']=[p for p in PROVINCES if p in body.provinces]
        db.save_setting('playback_regions',values)
        db.audit('playback_regions','已更新播放地区策略')
        return {'ok':True}

    @app.get('/emby/route-status')
    @app.get('/emby/line/{line}/route-status')
    async def probe(request:Request,line:str=''):
        # No IP value or credentials are returned. This is diagnostic only;
        # media access still requires Emby authorization on every route.
        ip=request.client.host
        province=await run_in_threadpool(identify,ip)
        from .playback_lines import match
        route,_,_=await run_in_threadpool(match,'line/'+line+'/route-status' if line else 'route-status',request.url.hostname)
        decision=await run_in_threadpool(mode_for,route['mode'] if route else 'auto',route,ip,province=province)
        address=public_address(ip)
        source=('line' if route.get('provinces') is not None else 'global') if route and route.get('regional') else None
        if not route:
            global_policy=await run_in_threadpool(policy)
            if global_policy['enabled'] and global_policy['apply_to_default']:source='global'
        from os import getenv
        origin=request.headers.get('origin','')
        headers={'Cache-Control':'private, no-store','Vary':'Origin'}
        if origin and origin in getenv('JW_ORIGINS','').split(','):
            headers['Access-Control-Allow-Origin']=origin
        return JSONResponse({'province':province,'regional_mode':decision,'line':route['key'] if route else '',
                'region_policy':source,
                'address_family':f'IPv{address.version}' if address else '',
                'dataset':VERSION,'description':{'direct':'仅302直链','proxy':'仅服务器代理','auto':'302优先，允许已启用的代理兜底'}[decision]},
                headers=headers)
