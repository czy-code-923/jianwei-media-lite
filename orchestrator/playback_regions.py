"""Offline IP classification for playback delivery. Unknown networks use relay."""
import ipaddress
import json
import mmap
from functools import lru_cache
from pathlib import Path

from fastapi import Depends,HTTPException,Request
from pydantic import BaseModel,Field
from starlette.concurrency import run_in_threadpool

from . import config,db

PROVINCES=tuple(json.loads(Path(__file__).with_name('playback_provinces.json').read_text(encoding='utf-8')))
VERSION='ip2region-v3.15.0'
MAGIC=b'JWIP1\0'


class RegionPolicy(BaseModel):
    enabled:bool=False
    apply_to_default:bool=False
    provinces:list[str]=Field(default_factory=list,max_length=len(PROVINCES))


def paths():
    # Installed data is optional and can be delivered with this deployment or
    # built from the fixed source with scripts/build_playback_regions.py.
    roots=(config.ROOT/'geo',Path(__file__).with_name('geo'))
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


def identify(address):
    try:ip=ipaddress.ip_address(address)
    except ValueError:return ''
    if getattr(ip,'ipv4_mapped',None):ip=ip.ipv4_mapped
    if not ip.is_global:return ''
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


def mode_for(mode, line, ip):
    if mode!='auto':return mode
    overrides=(line or {}).get('provinces')
    if overrides:return 'auto' if identify(ip) in overrides else 'proxy'
    if not line or line.get('regional'):
        settings=policy()
        if settings['enabled'] and (line or settings['apply_to_default']):
            return 'auto' if identify(ip) in settings['provinces'] else 'proxy'
    return mode


def install(app, admin):
    def status():
        return {'settings':policy(),'provinces':PROVINCES,'ipv4':bool(_data(paths()[0],4)),
                'ipv6':bool(_data(paths()[1],16)),'data_version':VERSION}

    @app.get('/api/playback/regions',dependencies=[Depends(admin)])
    def view():return status()

    @app.put('/api/playback/regions',dependencies=[Depends(admin)])
    def save(body:RegionPolicy):
        if set(body.provinces)-set(PROVINCES):raise HTTPException(400,'省份超出可选范围')
        if body.enabled and (not body.provinces or not _data(paths()[0],4) or not _data(paths()[1],16)):
            raise HTTPException(409,'开启前请至少选择一个省份，确认 IPv4 和 IPv6 离线数据库就绪')
        values=body.model_dump(); values['provinces']=[p for p in PROVINCES if p in body.provinces]
        db.save_setting('playback_regions',values)
        db.audit('playback_regions','已更新播放地区策略')
        return {'ok':True}

    @app.get('/emby/route-status')
    async def probe(request:Request,line:str=''):
        # No IP value or credentials are returned. This is diagnostic only;
        # media access still requires Emby authorization on every route.
        ip=request.client.host
        province=await run_in_threadpool(identify,ip)
        if not line:
            settings=await run_in_threadpool(policy)
            return {'province':province,'regional_mode':'auto' if province in settings['provinces'] else 'proxy'}
        from .playback_lines import match
        route,_,_=await run_in_threadpool(match,'line/'+line+'/route-status',request.url.hostname)
        decision=await run_in_threadpool(mode_for,route['mode'],route,ip)
        return {'province':province,'regional_mode':decision,'line':line,'dataset':VERSION}
