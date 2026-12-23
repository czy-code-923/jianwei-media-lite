"""Map a verified, unprotected disc title to HTTP byte ranges in the original ISO."""
import io
import re
import time
from collections import OrderedDict
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit

import httpx
from psycopg.types.json import Jsonb

from . import db
from .adapters import Deferred, OpenList
from .security import endpoint

UA = 'JianweiDisc/1'
BLOCK = 64 * 1024
MAX_READ = 6 * 1024**2
FORMATS = {'m2ts':'video/mp2t', 'vob':'video/mpeg'}


class Review(ValueError):
    """The source is intact but its programme cannot safely be chosen automatically."""


def projection(row):
    view=(row.get('labels') or {}).get('disc_stream')
    if not view or not PurePosixPath(row['path']).suffix.lower()=='.iso':return None
    if view.get('extension') not in FORMATS or view.get('original_size')!=row['size']:return None
    if view.get('hash')!=row.get('provider_hash',''):return None
    extents=view.get('extents') or []
    if not 1<=len(extents)<=64 or any(not isinstance(x,list) or len(x)!=2 or
        not all(type(i) is int for i in x) or x[0]<0 or x[1]<=0 or sum(x)>row['size'] for x in extents):return None
    if view.get('length')!=sum(x[1] for x in extents):return None
    return view


def ranges(view, start, stop):
    """Convert one inclusive logical byte range to physical runs in file order."""
    result=[];position=0
    for offset,length in view['extents']:
        first,last=max(start,position),min(stop,position+length-1)
        if first<=last:result.append((offset+first-position,offset+last-position))
        position+=length
        if position>stop:break
    return result


def exact_range(response,start,end,size):
    return (response.status_code==206 and response.headers.get('Content-Range')==f'bytes {start}-{end}/{size}'
        and response.headers.get('Content-Length',str(end-start+1))==str(end-start+1)
        and not response.headers.get('Content-Encoding') and not response.headers.get('Content-Type','').lower().startswith(('text/','application/json')))


class RemoteImage(io.RawIOBase):
    def __init__(self,client,reference,size):
        self.client,self.reference,self.size=client,reference,size
        self.pos=0;self.cache=OrderedDict();self.used=0;self.deadline=time.monotonic()+100
        self.url=reference['url'];self.initial=self.url
        endpoint(self.initial,bool(reference.get('allow_private')),{reference['host']})
        if not urlsplit(self.initial).path.startswith('/p/'):raise Review('ISO 来源没有可验证的范围读取入口')

    def readable(self):return True
    def seekable(self):return True
    def tell(self):return self.pos

    def seek(self,offset,whence=0):
        base={0:0,1:self.pos,2:self.size}[whence]
        self.pos=base+offset
        if self.pos<0:raise ValueError('negative ISO position')
        return self.pos

    def read(self,amount=-1):
        if amount<0:amount=self.size-self.pos
        if amount>MAX_READ:raise Review('ISO 的文件系统目录超出轻量分析预算')
        stop=min(self.size,self.pos+amount);out=bytearray()
        while self.pos<stop:
            key=self.pos//BLOCK*BLOCK
            block=self.cache.get(key)
            if block is None:
                block=self._block(key,min(key+BLOCK,self.size)-1)
                self.cache[key]=block
                if len(self.cache)>32:self.cache.popitem(last=False)
            else:self.cache.move_to_end(key)
            size=min(stop-self.pos,len(block)-(self.pos-key))
            out.extend(block[self.pos-key:self.pos-key+size]);self.pos+=size
        return bytes(out)

    def _block(self,start,end):
        from .background_budget import playback_active
        if self.used+(end-start+1)>MAX_READ:raise Review('ISO 的文件系统目录超出轻量分析预算')
        if time.monotonic()>=self.deadline or playback_active():raise Deferred('ISO 目录分析等待空闲，播放优先',retry_after=45)
        url=self.url
        for _ in range(4):
            internal=url==self.initial
            if not internal:
                if urlsplit(url).scheme!='https':raise Review('ISO 的上游范围入口需要 HTTPS')
                endpoint(url)
            headers=(self.reference['headers'] if internal else {})|{'User-Agent':UA,'Accept-Encoding':'identity','Range':f'bytes={start}-{end}'}
            with self.client.stream('GET',url,headers=headers) as response:
                if response.status_code in (301,302,303,307,308) and response.headers.get('Location'):
                    url=urljoin(url,response.headers['Location']);continue
                if response.status_code in (401,403,429,500,502,503,504):raise Deferred('ISO 上游范围读取暂不可用，稍后自动复查',retry_after=300)
                if not exact_range(response,start,end,self.size):raise Review('ISO 上游未提供经过验证的分段读取')
                data=bytearray()
                for chunk in response.iter_raw(16*1024):
                    if len(data)+len(chunk)>end-start+1:raise Review('ISO 上游返回的字节范围不一致')
                    data.extend(chunk)
                if len(data)!=end-start+1:raise Deferred('ISO 上游范围未读完整，稍后自动复查',retry_after=60)
                self.used+=len(data);self.url=url
                return bytes(data)
        raise Review('ISO 上游跳转超过安全范围')


def inspect(image, original_size):
    """Identify one dominant movie or DVD title set; ambiguous playlists stay in review."""
    import pycdlib
    from pycdlib import pycdlibexception
    image.seek(16*2048);recognition=image.read(16*2048)
    signatures={recognition[index+1:index+6] for index in range(0,len(recognition),2048)}
    udf=bool({b'NSR02',b'NSR03'}&signatures)
    if udf and b'CD001' not in signatures:return inspect_udf(image,original_size)
    disk=pycdlib.PyCdlib()
    try:disk.open_fp(image)
    except (pycdlibexception.PyCdlibException,ValueError,IndexError,EOFError):
        if udf:return inspect_udf(image,original_size)
        raise Review('ISO 文件系统无法可靠读取，保留原盘') from None
    namespace='udf_path' if disk.has_udf() else 'joliet_path' if disk.has_joliet() else 'iso_path'
    def directory(path):return next(disk.walk(**{namespace:path}))[1:]
    def extents(path):return disk.get_file_byte_extents(**{namespace:path})
    try:
        return inspect_layout(image,original_size,directory,lambda path:sum(n for _,n in extents(path)),extents)
    except (pycdlibexception.PyCdlibException,StopIteration,IndexError,UnicodeError):
        raise Review('ISO 的节目目录或文件范围无法核实') from None
    finally:disk.close()


def inspect_udf(image,original_size):
    from .udf_image import UdfImage
    disk=UdfImage(image,original_size)
    try:return inspect_layout(image,original_size,disk.list,disk.size,disk.extents)
    finally:disk.close()


def inspect_layout(image,original_size,directory,file_size,file_extents):
    dirs,_=directory('/')
    by_name={name.upper():name for name in dirs}
    if {'AACS','BDPLUS','BDSVM'} & by_name.keys():raise Review('检测到受保护光盘，保留原盘')
    groups={};kind='m2ts'
    if 'BDMV' in by_name:
        base='/'+by_name['BDMV'];subdirs,_=directory(base)
        stream=next((x for x in subdirs if x.upper()=='STREAM'),None)
        if not stream:raise Review('蓝光 ISO 未找到标准视频流目录')
        base+='/'+stream
        _,names=directory(base)
        reg=r'\d{5}\.(?:M2TS|M2T|MTS)(?:;1)?'
    elif 'VIDEO_TS' in by_name:
        kind='vob';base='/'+by_name['VIDEO_TS']
        _,names=directory(base)
        reg=r'(VTS_\d{2})_([1-9])\.VOB(?:;1)?'
    else:raise Review('ISO 未识别为标准蓝光或 DVD 影音原盘')
    if len(names)>512:raise Review('ISO 节目过多，需确认要入库的正片')
    for name in sorted(names):
        match=re.fullmatch(reg,name,re.I)
        if not match:continue
        path=base+'/'+name;size=file_size(path)
        if size<=0 or size>original_size:continue
        group=match[1].upper() if kind=='vob' else name
        groups.setdefault(group,[]).append((path,size))
    candidates=sorted(groups.values(),key=lambda paths:sum(n for _,n in paths),reverse=True)
    if not candidates:raise Review('ISO 内没有可核验的正片视频')
    length=sum(n for _,n in candidates[0])
    if len(candidates)>1 and sum(n for _,n in candidates[1])*3>=length:
        raise Review('ISO 有多个可能的主节目或分段播放列表，需确认正片')
    extents=[]
    for path,declared in candidates[0]:
        physical=file_extents(path)
        if sum(n for _,n in physical)!=declared:raise Review('ISO 内正片范围与目录大小不一致')
        for offset,size in physical:
            if size<=0 or offset<0 or offset+size>original_size:raise Review('ISO 内正片范围无效')
            if extents and sum(extents[-1])==offset:extents[-1][1]+=size
            else:extents.append([offset,size])
    if len(extents)>64 or length>original_size:raise Review('ISO 正片分段过多，保留原盘')
    image.seek(extents[0][0]);header=image.read(min(1024,extents[0][1]))
    if kind=='m2ts' and not any(len(header)>start+stride*3 and all(header[start+stride*i]==0x47 for i in range(4)) for start,stride in ((4,192),(0,188))):raise Review('ISO 视频流样本未核通过，保留原盘')
    if kind=='vob' and not header.startswith(b'\x00\x00\x01\xba'):raise Review('DVD 正片样本未核通过，保留原盘')
    return {'extension':kind,'length':length,'extents':extents,'original_size':original_size}


def prepare(resource):
    old=projection(resource)
    if old:return old
    if not resource['connector_id']:raise Review('自动分段处理当前适用于网盘原盘')
    account=next((r for r in db.connectors('openlist') if r['id']==resource['connector_id']),None)
    if not account:raise Deferred('ISO 所在网盘暂未启用，稍后复查',retry_after=300)
    from . import drive_capabilities
    if not account['config'].get('stream_proxy_enabled') or drive_capabilities.mode(account['config']) not in ('auto','proxy') or db.setting('gateway_policy',{}).get('redirect_only'):
        raise Review('ISO 已识别，原盘分段播放需要网盘启用流式代理，并选择代理或自动线路')
    from .background_budget import busy,playback_active
    if busy() or playback_active():raise Deferred('ISO 目录分析等待空闲，播放优先',retry_after=45)
    from .reconcile import fingerprint
    from .probe_guard import permission
    try:
        with permission(resource['id']):
            adapter=OpenList(account);info=adapter.stat(resource['path']);fid,sha=fingerprint(info)
            if (int(info.get('size',-1))!=resource['size'] or resource['provider_hash'] and sha!=resource['provider_hash']
                    or resource['provider_file_id'] and fid and fid!=resource['provider_file_id']):
                raise Deferred('ISO 原盘身份变化，等待增量核对',retry_after=300)
            if not sha and not fid:raise Review('网盘未提供可核实的 ISO 文件身份')
            reference=adapter.proxy_link(resource['path'],UA)
            with httpx.Client(timeout=7,trust_env=False,follow_redirects=False) as client:
                view=inspect(RemoteImage(client,reference,resource['size']),resource['size'])
    except httpx.TransportError:raise Deferred('ISO 目录读取超时，保留原盘稍后重试',retry_after=180) from None
    view['hash']=resource['provider_hash']
    with db.tx() as c:
        result=c.execute("""UPDATE resources SET labels=labels||%s,mapping_version=mapping_version+1
            WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s AND available AND retired_at IS NULL
            AND labels->>'content_changed' IS DISTINCT FROM 'true' RETURNING id""",
            (Jsonb({'disc_stream':view}),resource['id'],resource['path'],resource['size'],resource['provider_hash'])).fetchone()
    if not result:raise Deferred('ISO 索引在读取期间已变化，稍后复查',retry_after=90)
    return view
