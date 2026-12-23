"""Read UDF-only disc metadata through the unmodified FFmpeg libudfread dependency."""
import ctypes as c
import time

from .adapters import Deferred
from .disc import Review

SECTOR=2048


class DirectoryEntry(c.Structure):
    _fields_=[('kind',c.c_uint),('name',c.c_char_p)]


class BlockInput(c.Structure):
    pass


Close=c.CFUNCTYPE(c.c_int,c.POINTER(BlockInput))
Read=c.CFUNCTYPE(c.c_int,c.POINTER(BlockInput),c.c_uint32,c.c_void_p,c.c_uint32,c.c_int)
Size=c.CFUNCTYPE(c.c_uint32,c.POINTER(BlockInput))
BlockInput._fields_=[('close',Close),('read',Read),('size',Size)]


def library():
    for name in ('libudfread.so.0','libudfread.so.3','libudfread.so'):
        try:lib=c.CDLL(name);break
        except OSError:continue
    else:raise Review('当前系统缺少 UDF 原盘读取库')
    ptr=c.c_void_p
    for name,args,result in (
            ('init',[],ptr),('open_input',[ptr,c.POINTER(BlockInput)],c.c_int),('close',[ptr],None),
            ('opendir',[ptr,c.c_char_p],ptr),('readdir',[ptr,c.POINTER(DirectoryEntry)],ptr),('closedir',[ptr],None),
            ('file_open',[ptr,c.c_char_p],ptr),('file_size',[ptr],c.c_int64),('file_close',[ptr],None),
            ('file_lba',[ptr,c.c_uint32],c.c_uint32)):
        method=getattr(lib,'udfread_'+name);method.argtypes=args;method.restype=result
    return lib


class UdfImage:
    def __init__(self,image,total):
        self.lib=library();self.image=image;self.total=total;self.error=None
        self.deadline=min(time.monotonic()+75,getattr(image,'deadline',float('inf'))-2)
        self.handle=self.lib.udfread_init()
        if not self.handle:raise Deferred('UDF 读取器暂不可用，稍后重试',retry_after=60)
        self.input=BlockInput(Close(),Read(self._read),Size(lambda _: total//SECTOR))
        try:
            status=self.lib.udfread_open_input(self.handle,c.byref(self.input));self._raise_read_error()
            if status<0:raise Review('UDF 原盘目录无法核实')
        except Exception:
            self.close();raise

    def _raise_read_error(self):
        if self.error:raise self.error

    def _read(self,_,lba,target,count,flags):
        try:
            size=count*SECTOR;start=lba*SECTOR
            if size>1024**2 or start+size>self.total:return -1
            self.image.seek(start);block=self.image.read(size)
            if len(block)!=size:return -1
            c.memmove(target,block,size);return count
        except Exception as error:
            self.error=error;return -1

    def list(self,path):
        handle=self.lib.udfread_opendir(self.handle,path.encode());self._raise_read_error()
        if not handle:raise Review('UDF 原盘目录结构无效')
        dirs=[];files=[]
        try:
            entry=DirectoryEntry()
            while self.lib.udfread_readdir(handle,c.byref(entry)):
                name=entry.name.decode('utf-8','replace') if entry.name else ''
                if name in ('','.','..') or '/' in name or '\\' in name:continue
                if entry.kind==1:dirs.append(name)
                elif entry.kind==2:files.append(name)
                if len(dirs)+len(files)>512:raise Review('UDF 目录项目过多，需确认正片')
            self._raise_read_error()
            return dirs,files
        finally:self.lib.udfread_closedir(handle)

    def _file(self,path):
        handle=self.lib.udfread_file_open(self.handle,path.encode());self._raise_read_error()
        if not handle:raise Review('UDF 正片不能打开')
        return handle

    def size(self,path):
        handle=self._file(path)
        try:return self.lib.udfread_file_size(handle)
        finally:self.lib.udfread_file_close(handle)

    def extents(self,path):
        from .background_budget import playback_active
        handle=self._file(path)
        try:
            size=self.lib.udfread_file_size(handle);blocks=(size+SECTOR-1)//SECTOR
            if size<=0 or size>self.total:raise Review('UDF 正片大小无效')
            physical=self.lib.udfread_file_lba
            runs=[];start=-1;previous=-2
            for number in range(blocks):
                if number%262144==0 and (time.monotonic()>self.deadline or playback_active()):
                    raise Deferred('UDF 正片分段核对等待空闲，播放优先',retry_after=60)
                block=physical(handle,number)
                if not block or block*SECTOR>=self.total:raise Review('UDF 正片含无法验证的空洞或分段')
                if block!=previous+1:
                    if start>=0:runs.append((start*SECTOR,(previous-start+1)*SECTOR))
                    if len(runs)>=64:raise Review('UDF 正片分段过多')
                    start=block
                previous=block
            runs.append((start*SECTOR,(previous-start+1)*SECTOR-(blocks*SECTOR-size)))
            return runs
        finally:self.lib.udfread_file_close(handle)

    def close(self):
        self.lib.udfread_close(self.handle)
