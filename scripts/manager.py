#!/usr/bin/env python3
"""Offline release manager. Operates only its own root and Docker Compose project."""
import argparse
import base64
import contextlib
import datetime
import gzip
import fcntl
import hashlib
import hmac
import http.server
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import socket
import shutil
import socketserver
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request

SOURCE = Path(__file__).resolve().parents[1]
PROJECT = 'jianwei-lite'
REPO = 'czy-code-923/jianwei-media-lite'
BACKUP_SCOPES = ('database', 'core', 'full')
BACKUP_INSTANCE_FILES = ('Caddyfile', 'domain.json', 'instance.env', 'version.json',
                         'image-resolution.json', 'backup-policy.json')
HEALTH_PORTS = {'emby':(13296,'/System/Info/Public'), 'openlist':(13202,'/ping'), 'downloader':(13201,'/')}


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def worker_memory_mib(shared_mib):
    if shared_mib < 1152:
        return 320
    return 448 if shared_mib < 1536 else 512


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.new')
    temp.write_text(text, encoding='utf-8')
    temp.chmod(mode)
    os.replace(temp, path)


def child(root, path):
    root = root.resolve()
    path = path.absolute()
    if path.is_symlink() or not path.resolve().is_relative_to(root) or path.resolve() == root:
        raise ValueError('路径不在本实例目录内')
    return path


def backup_artwork(name):
    path = PurePosixPath(name)
    return (name == path.as_posix() and len(path.parts) >= 3 and '..' not in path.parts
            and path.parts[:2] in (('data', 'metadata'), ('data', 'library'))
            and path.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp'))


def unpack(archive, target, *, backup=False):
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, 'r:*') as tar:
        artwork = set()
        seen = set()
        for member in tar.getmembers():
            p = target / member.name
            child(target, p)
            if p in seen:
                raise ValueError('存档包含重复路径')
            seen.add(p)
            if member.isfile() and backup and backup_artwork(member.name):
                artwork.add(member.name)
            if not member.isfile() and not member.isdir() and not (
                backup and member.islnk() and backup_artwork(member.name) and member.linkname in artwork
            ):
                raise ValueError('发布包不允许符号链接、硬链接或设备')
        tar.extractall(target, filter='data')


def backup_excludes(path,payload,include_artwork):
    if (path.suffix.lower() in payload or any(p in ('downloads','staging','cache','logs','transcoding-temp') for p in path.parts)
            or path.parts[:3]==('data','metadata','_images')):return True
    if include_artwork or path.suffix.lower() not in ('.jpg','.jpeg','.png','.webp','.gif','.avif'):return False
    return path.parts[:2] in (('data','metadata'),('data','library'),('emby','metadata'))


def backup_filter(runtime, payload, include_artwork=True):
    artwork = set()
    replacements = {}

    def keep(info):
        path = PurePosixPath(info.name)
        if backup_excludes(path,payload,include_artwork):
            return None
        if info.isdir():
            return info
        if info.isfile():
            if backup_artwork(info.name):
                artwork.add(info.name)
            return info
        if not (info.islnk() and backup_artwork(info.name)):
            return None
        info.linkname = replacements.get(info.linkname, info.linkname)
        if info.linkname in artwork:
            return info
        # If the first inode path was excluded, make this retained path
        # canonical so subsequent aliases also refer to a retained entry.
        local = child(runtime, runtime / info.name)
        replacements[info.linkname] = info.name
        info.type = tarfile.REGTYPE
        info.size = local.stat().st_size
        info.linkname = ''
        artwork.add(info.name)
        return info

    return keep


def restore_backup_data(source, destination):
    artwork = {}

    def copy_file(src, dest):
        original = Path(src)
        if not backup_artwork('data/' + original.relative_to(source).as_posix()):
            return shutil.copy2(src, dest)
        info = original.stat()
        key = (info.st_dev, info.st_ino)
        target = Path(dest)
        temporary = target.with_name('.jw-restore-' + secrets.token_hex(8))
        try:
            if info.st_nlink > 1 and key in artwork:
                os.link(artwork[key], temporary)
            else:
                shutil.copy2(src, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        if info.st_nlink > 1:
            artwork[key] = target
        return dest

    shutil.copytree(source, destination, dirs_exist_ok=True, copy_function=copy_file)


def backup_mac(path, key, limit=None):
    mac = hmac.new(hashlib.sha256(key + b'authentication').digest(), digestmod=hashlib.sha256)
    with path.open('rb') as f:
        remaining=path.stat().st_size if limit is None else limit
        while remaining:
            chunk=f.read(min(1024*1024,remaining))
            if not chunk:raise ValueError('备份长度无效')
            mac.update(chunk)
            remaining-=len(chunk)
    return mac.digest()


def load_verified_image(archive):
    """Call only after the entire archive's SHA256 is verified.

    Docker's legacy and containerd stores may expose different immutable IDs
    for the same imported archive. Resolve the tag emitted by docker load,
    then deploy its immutable local ID; never pull an unverified fallback.
    """
    result=run(['docker','load','-i',archive],capture_output=True,text=True)
    refs=re.findall(r'^Loaded image(?: ID)?:\s*(\S+)\s*$',result.stdout,re.M)
    refs=list(dict.fromkeys(refs))
    if len(refs)!=1 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@-]{1,250}',refs[0]):raise ValueError('离线镜像必须包含且只包含一个可识别镜像')
    actual=run(['docker','image','inspect',refs[0],'--format','{{.Id}}'],capture_output=True,text=True).stdout.strip()
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',actual):raise ValueError('导入镜像没有不可变本地身份')
    return actual,refs[0]


def external_image(image):
    expected=image['official_digest']
    if not re.fullmatch(r'emby/embyserver@sha256:[0-9a-f]{64}',expected):raise ValueError('Emby必须来自固定官方镜像摘要')
    def configuration(config):
        lists=('Env','Entrypoint','Cmd','OnBuild','Shell')
        objects=('ExposedPorts','Volumes','Labels','Healthcheck')
        return {k:config.get(k) or [] for k in lists}|{k:config.get(k) or {} for k in objects}|{k:config.get(k) or '' for k in ('User','WorkingDir','StopSignal')}
    for ref in (expected,image['ref']):
        try:
            info=json.loads(run(['docker','image','inspect',ref],capture_output=True,text=True).stdout)[0]
        except subprocess.CalledProcessError:continue
        if not re.fullmatch(r'sha256:[0-9a-f]{64}',info['Id']) or info['Os']!=image['os'] or info['Architecture']!=image['architecture'] or info['RootFS']['Layers']!=image['rootfs_layers'] or configuration(info['Config'])!=configuration(image['config']):continue
        return info['Id'],ref
    raise ValueError('缺少经过核验的本人Emby镜像；先执行 fetch-emby，离线机器请先校验并docker load本人准备的镜像')


def verify_assets(assets):
    manifest = json.loads((assets / 'release.json').read_text())
    if manifest.get('repository') != REPO or not re.fullmatch(r'\d+\.\d+\.\d+', manifest.get('version', '')):
        raise ValueError('发布清单不属于 Lite 或版本无效')
    sums = {}
    for line in (assets / 'SHA256SUMS').read_text().splitlines():
        value, name = line.split(None, 1)
        name = name.lstrip('* ')
        if Path(name).name != name or not re.fullmatch(r'[0-9a-f]{64}', value):
            raise ValueError('校验清单格式无效')
        sums[name] = value
    # A checksum is required for the manifest and every consumed archive.
    names = ['release.json', manifest['source']]
    for value in manifest['images'].values():
        if value.get('external'):continue
        if (assets / value['archive']).exists():
            names.append(value['archive'])
    for name in names:
        if Path(name).name != name or name not in sums:
            raise ValueError('发布资产缺少校验项')
        h = hashlib.sha256()
        with (assets / name).open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                h.update(chunk)
        if h.hexdigest() != sums[name]:
            raise ValueError('发布资产校验失败：' + name)
    return manifest


def prepare_budget_dirs():
    for name,owner,mode in (('jianwei-lite-budget',0,0o750),('jianwei-lite-heavy',10004,0o700)):
        path=Path('/run')/name
        if path.is_symlink():raise ValueError('资源调度目录不允许符号链接')
        path.mkdir(exist_ok=True)
        path.chmod(mode)
        os.chown(path,owner,10004)


def publish_browser_switch(enabled):
    path = Path('/run/jianwei-lite-budget/browser-state')
    write(path, 'on\n' if enabled else 'off\n', 0o644)


def trim_emby_image_cache(runtime,cap=192*1024**2):
    """Cap only regenerable resized images, leaving native metadata intact."""
    folder=runtime/'emby/cache/images/resized-images'
    if not folder.is_dir() or folder.resolve()!=folder.absolute():return 0
    files=[];total=0;now=time.time()
    for parent,dirs,names in os.walk(folder,followlinks=False):
        dirs[:]=[d for d in dirs if not (Path(parent)/d).is_symlink()]
        for name in names:
            path=Path(parent)/name
            try:info=path.lstat()
            except FileNotFoundError:continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:continue
            size=info.st_blocks*512;total+=size
            if now-info.st_mtime>3600:files.append((info.st_mtime,path,info))
    freed=0
    for _,path,old in sorted(files):
        if total<=cap:break
        try:
            current=path.lstat()
            if (current.st_ino,current.st_size,current.st_mtime_ns)!=(old.st_ino,old.st_size,old.st_mtime_ns) or current.st_nlink!=1:continue
            path.unlink()
        except FileNotFoundError:continue
        size=old.st_blocks*512;total-=size;freed+=size
    return freed


def local_service_ok(port,path):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f'http://127.0.0.1:{port}{path}',timeout=3) as response:
            return response.status<500
    except urllib.error.HTTPError as error:
        return 400<=error.code<500
    except (OSError,TimeoutError):return False


def collector_headroom(group, emby, idle, *, steps=16):
    """Reclaim cold Emby pages during an idle window, without raising the RAM ceiling."""
    import errno
    mib=1024**2
    swap_limit=group/'memory.swap.max'
    if emby.parent!=group or not (emby/'memory.reclaim').is_file() or swap_limit.read_text().strip()!='0':
        return 0
    moved=0
    deadline=time.monotonic()+10
    for _ in range(steps):
        if time.monotonic()>=deadline:break
        raw={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines()
             if line.startswith(('MemAvailable:', 'SwapFree:'))}
        if raw['SwapFree']<352*mib or raw['MemAvailable']<192*mib:break
        if any(float(Path('/proc/pressure',stat).read_text().split('full avg10=')[1].split()[0])>=5 for stat in ('memory','io')):break
        remaining=int((group/'memory.max').read_text())-int((group/'memory.current').read_text())
        stats=dict(line.split() for line in (group/'memory.stat').read_text().splitlines())
        clean=max(0,int(stats['file'])-sum(int(stats[k]) for k in ('shmem','file_dirty','file_writeback')))
        if remaining+min(clean,int((group/'memory.max').read_text())*2//5)>=480*mib and raw['MemAvailable']>=576*mib:break
        before=int((group/'memory.swap.current').read_text())
        resident=int((emby/'memory.current').read_text())
        amount=min(32*mib,512*mib-before,raw['SwapFree']-320*mib,resident-224*mib)
        if amount<8*mib or not idle() or swap_limit.read_text().strip()!='0':break
        # Never leave the swap allowance enabled between steps. Other
        # services and the hard RAM limit are not adjusted.
        try:
            swap_limit.write_text(str(before+amount))
            try:(emby/'memory.reclaim').write_text(str(amount))
            except OSError as e:
                if e.errno!=errno.EAGAIN:raise
        finally:swap_limit.write_text('0')
        time.sleep(.18)
        delta=int((group/'memory.swap.current').read_text())-before
        delta=max(delta,resident-int((emby/'memory.current').read_text()))
        moved+=max(0,delta)
        if delta<2*mib:break
    return moved//mib

def browser_available(limit,current,host,clean):
    # Chromium can reclaim clean file pages left by a previous page load.
    # Retain the normal worker cap, exclude dirty pages and shmem here.
    return max(0,min(limit-current+min(clean,limit*2//5)-32*1024**2,host-128*1024**2))


def emby_headroom(scope):
    """Read just the local Emby cgroup. Never count swap as free RAM."""
    limit=int((scope/'memory.max').read_text())
    used=int((scope/'memory.current').read_text())
    stat=dict(line.split() for line in (scope/'memory.stat').read_text().splitlines())
    reclaim=min(limit//4,int(stat.get('inactive_file',0)))
    pids=(scope/'pids.max').read_text().strip()
    room=int(pids)-int((scope/'pids.current').read_text()) if pids!='max' else None
    return {'emby_available_bytes':max(0,limit-used+reclaim),'emby_pid_room':room}


def publish_budget(manager,stop):
    parent=manager.env().get('JW_CGROUP_PARENT','')
    if not re.fullmatch(r'jianwei(?:-[a-z0-9]+)*\.slice',parent):return
    group=run(['systemctl','show',parent,'-p','ControlGroup','--value'],capture_output=True,text=True).stdout.strip()
    root=Path('/sys/fs/cgroup')/group.lstrip('/')
    if not group or not (root/'memory.max').exists():return
    previous_cpu=None
    next_cache_trim=0
    emby=None
    retry_at=0
    while not stop.is_set():
        try:
            maximum=(root/'memory.max').read_text().strip()
            current=int((root/'memory.current').read_text())
            stats=dict(line.split() for line in (root/'memory.stat').read_text().splitlines())
            cpu=dict(line.split() for line in (root/'cpu.stat').read_text().splitlines())
            quota,period=(root/'cpu.max').read_text().split()
            host=next(int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))
            fields=[int(x) for x in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
            total=sum(fields);idle=fields[3]+fields[4]
            host_busy=bool(previous_cpu and total>previous_cpu[0] and 1-(idle-previous_cpu[1])/(total-previous_cpu[0])>.85)
            previous_cpu=(total,idle)
            limit=int(maximum) if maximum!='max' else host+current
            clean_file=max(0,int(stats.get('file',0))-sum(int(stats.get(k,0)) for k in ('shmem','file_dirty','file_writeback')))
            reclaimable=min(max(int(stats.get('inactive_file',0)),clean_file),limit//4)
            state={'at':time.time(),'memory_limit_bytes':limit,'memory_current_bytes':current,
                'available_bytes':max(0,min(limit-current+reclaimable-32*1024**2,host-128*1024**2)),
                'browser_available_bytes':browser_available(limit,current,host,clean_file),
                'memory_working_set_bytes':max(0,current-int(stats.get('inactive_file',0))-int(stats.get('slab_reclaimable',0))),
                'memory_reclaimable_bytes':reclaimable,'memory_anon_bytes':int(stats.get('anon',0))+int(stats.get('shmem',0)),
                'host_available_bytes':host,'host_cpu_busy':host_busy,'cpus':int(quota)/int(period) if quota!='max' else os.cpu_count(),
                'cpu_usage_usec':int(cpu.get('usage_usec',0)),'memory_events':(root/'memory.events').read_text().strip()}
            # Resolve the fixed local container on startup/recreation, not on
            # every sample. A stale or missing scope never enables extra probes.
            try:
                if emby is None and time.monotonic()>=retry_at:
                    retry_at=time.monotonic()+30
                    cid=run(['docker','inspect','--format','{{.Id}}',PROJECT+'-emby-1'],
                            capture_output=True,text=True,timeout=2).stdout.strip()
                    if re.fullmatch('[a-f0-9]{64}',cid):
                        scope=root/('docker-'+cid+'.scope')
                        if scope.is_dir() and scope.resolve()==scope:emby=scope
                if emby is not None:state.update(emby_headroom(emby))
            except (OSError,ValueError,subprocess.SubprocessError):
                emby=None
            path=Path('/run/jianwei-lite-budget/resources.json')
            write(path,json.dumps(state),0o640)
            os.chown(path,0,10004)
            if time.monotonic()>=next_cache_trim and not host_busy:
                next_cache_trim=time.monotonic()+3600
                trim_emby_image_cache(manager.runtime)
        except (OSError,ValueError,StopIteration):pass
        stop.wait(2)


class Manager:
    def __init__(self, root):
        self.root = Path(root).absolute()
        if self.root == Path('/') or self.root.is_symlink():
            raise ValueError('实例目录无效')
        self.runtime = self.root / 'runtime'
        self.envfile = self.runtime / 'instance.env'

    def env(self):
        return dict(line.split('=', 1) for line in self.envfile.read_text().splitlines() if line and not line.startswith('#'))

    def save_env(self, values):
        if any('\n' in str(v) or '\r' in str(v) for v in values.values()):
            raise ValueError('配置值不允许换行')
        write(self.envfile, ''.join(k + '=' + str(v) + '\n' for k, v in sorted(values.items())))

    def publish_browser(self, values=None):
        values = self.env() if values is None else values
        publish_browser_switch('dian' in values.get('COMPOSE_PROFILES', '').split(','))

    def resource_limits(self,memory_mib=1024,cpus=1):
        memory_mib=int(memory_mib);cpus=float(cpus)
        if not 512<=memory_mib<=8192 or not .25<=cpus<=8:raise ValueError('资源限额超出允许范围')
        parent='jianwei-lite.slice'
        if not Path('/sys/fs/cgroup/cgroup.controllers').exists():raise ValueError('共享资源配额需要启用cgroup v2的Linux系统')
        existing=subprocess.run(['systemctl','show',parent,'-p','ControlGroup','--value'],capture_output=True,text=True)
        if existing.returncode==0 and existing.stdout.strip():
            group=Path('/sys/fs/cgroup')/existing.stdout.strip().lstrip('/')
            if (group/'memory.max').exists():
                maximum=(group/'memory.max').read_text().strip()
                current=int((group/'memory.current').read_text())
                stats=dict(line.split() for line in (group/'memory.stat').read_text().splitlines())
                working=current-int(stats.get('inactive_file',0))
                if maximum!='max' and memory_mib*1024**2<int(maximum) and working+64*1024**2>memory_mib*1024**2:
                    raise ValueError('当前服务工作集接近新限额，请等待后台任务空闲后再降低；原限额未改动')
        write(Path('/etc/systemd/system')/(parent),'[Slice]\nMemoryMax='+str(memory_mib)+'M\nMemorySwapMax=0\nCPUQuota='+str(cpus*100)+'%\n',0o644)
        run(['systemctl','daemon-reload'])
        run(['systemctl','start',parent])
        run(['systemctl','set-property','--runtime',parent,'MemoryMax='+str(memory_mib)+'M','MemorySwapMax=0','CPUQuota='+str(cpus*100)+'%'])
        return {'JW_CGROUP_PARENT':parent,'JW_RESOURCE_MEMORY_MIB':str(memory_mib),'JW_RESOURCE_CPUS':str(cpus),
                'JW_WORKER_MEMORY_MIB':str(worker_memory_mib(memory_mib))}

    def set_resources(self,memory_mib=None,cpus=None):
        values=self.env()
        limits=self.resource_limits(memory_mib if memory_mib is not None else values.get('JW_RESOURCE_MEMORY_MIB',1024),cpus if cpus is not None else values.get('JW_RESOURCE_CPUS',1))
        self.save_env(values|limits|{'JW_RESOURCE_SHARED':'1'})
        self.compose('up','-d')
        self.services()
        self.health()
        return {'ok':True,'memory_mib':int(limits['JW_RESOURCE_MEMORY_MIB']),'cpus':float(limits['JW_RESOURCE_CPUS'])}

    def live_resources(self, memory_mib, cpus):
        if type(memory_mib) is not int or type(cpus) not in (int, float):
            raise ValueError('请填入整数 MiB 和有效的 CPU 核数')
        values = self.env()
        current = int(values.get('JW_RESOURCE_MEMORY_MIB', 1024))
        if values.get('JW_CGROUP_PARENT') != 'jianwei-lite.slice':
            raise ValueError('当前实例未使用共享资源组')
        available = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))) // 1024
        if memory_mib > current and memory_mib - current > max(0, available - 384):
            raise ValueError('宿主机可用内存不足，需给其他服务留出至少 384 MiB 余量')
        if cpus > (os.cpu_count() or 1):
            raise ValueError('CPU 上限不能超过主机实际核心数')
        worker=worker_memory_mib(memory_mib)
        container=PROJECT+'-lite-1'
        pid,previous,swap=map(int,run(['docker','inspect','--format','{{.State.Pid}} {{.HostConfig.Memory}} {{.HostConfig.MemorySwap}}',container],capture_output=True,text=True).stdout.split())
        if previous and worker*1024**2<previous:
            group=Path('/sys/fs/cgroup')/next(line[3:].lstrip('/') for line in Path(f'/proc/{pid}/cgroup').read_text().splitlines() if line.startswith('0::'))
            current_bytes=int((group/'memory.current').read_text())
            stats=dict(line.split() for line in (group/'memory.stat').read_text().splitlines())
            if current_bytes-int(stats.get('inactive_file',0))+64*1024**2>worker*1024**2:
                raise ValueError('Lite 工作容器接近新限额，请等待后台任务空闲后再降低')
        limits = self.resource_limits(memory_mib, cpus)
        changed=previous!=worker*1024**2
        try:
            if changed:run(['docker','update','--memory',f'{worker}m','--memory-swap',f'{worker*2}m',container])
            try:self.save_env(values | limits)
            except OSError:
                if changed:run(['docker','update','--memory',previous,'--memory-swap',swap,container])
                raise
        except Exception:
            self.resource_limits(current,float(values.get('JW_RESOURCE_CPUS',1)))
            raise
        return {'ok': True, 'memory_mib': memory_mib, 'cpus': cpus, 'message': '资源上限已实时调整，无需重启容器'}

    def compose(self, *args, **kwargs):
        return run(['docker', 'compose', '-p', PROJECT, '--project-directory', self.root,
                    '--env-file', self.envfile, '-f', self.root / 'current/compose.yaml', *args], **kwargs)

    def health(self, expected=None):
        for _ in range(int(os.getenv('JW_HEALTH_ATTEMPTS', '60'))):
            try:
                with urllib.request.urlopen('http://127.0.0.1:13200/health', timeout=2) as r:
                    value=json.load(r)
                    if value['ok'] and (expected is None or value.get('version') == expected):
                        return
            except Exception:
                pass
            time.sleep(2)
        raise RuntimeError('新版本健康检查失败')

    def activate(self, path):
        link = self.root / 'current.new'
        link.unlink(missing_ok=True)
        link.symlink_to(path)
        os.replace(link, self.root / 'current')

    def browser_profile(self,path):
        enabled=Path('/sys/module/apparmor/parameters/enabled')
        if enabled.exists() and enabled.read_text().strip().lower()=='y':
            if not shutil.which('apparmor_parser'):raise ValueError('AppArmor已启用，请先安装apparmor管理工具；不会关闭浏览器沙箱')
            profile=Path('/etc/apparmor.d/jianwei-lite-collector')
            write(profile,(path/'deploy/chromium.apparmor').read_text(),0o644)
            run(['apparmor_parser','-r',profile])
            return 'jianwei-lite-collector'
        return 'unconfined'  # No AppArmor LSM exists on this host; seccomp and Chromium sandbox stay enabled.

    def prepare_downloader(self):
        config=self.runtime/'qbittorrent/qBittorrent/qBittorrent.conf'
        if config.exists():return
        password=secrets.token_urlsafe(32)
        salt=secrets.token_bytes(16)
        digest=hashlib.pbkdf2_hmac('sha512',password.encode(),salt,100000,64)
        encoded=base64.b64encode(salt).decode()+':'+base64.b64encode(digest).decode()
        # qBittorrent 5.1.4's native PBKDF2/QSettings format. Keep CSRF,
        # host checks and localhost authentication enabled.
        write(config,'[Preferences]\n'+r'WebUI\Password_PBKDF2="@ByteArray('+encoded+')"\n'+
              '\n'.join([r'WebUI\Username=admin',r'WebUI\Port=13201',
              r'WebUI\HostHeaderValidation=true',r'WebUI\ServerDomains="localhost;127.0.0.1;downloader"',
              r'WebUI\CSRFProtection=true',r'WebUI\LocalHostAuth=true',
              r'WebUI\UseUPnP=false',r'Downloads\SavePath=/data/downloads'])+'\n'+
              '[BitTorrent]\n'+'\n'.join([r'Session\AsyncIOThreadsCount=2',r'Session\HashingThreadsCount=1',
              r'Session\FilePoolSize=32',r'Session\CheckingMemUsageSize=16',r'Session\QueueingSystemEnabled=true',
              r'Session\MaxActiveDownloads=1',r'Session\MaxActiveUploads=2',r'Session\MaxActiveTorrents=3',
              r'Session\MaxConnections=80',r'Session\MaxConnectionsPerTorrent=40',r'Session\GlobalDLSpeedLimit=4096'])+'\n')
        os.chown(config.parent,10004,10004)
        os.chown(config,10004,10004)
        write(self.runtime/'downloader-password.txt',password+'\n')

    def install(self, assets, profiles='emby', upgrade=False, systemd=True, resource_memory_mib=None, resource_cpus=None):
        assets = Path(assets).resolve()
        manifest = verify_assets(assets)
        profiles = [v for v in profiles.split(',') if v]
        if not set(profiles) <= {'emby', 'cloud', 'pt', 'dian'}:
            raise ValueError('未知组件')
        self.root.mkdir(parents=True, exist_ok=True)
        self.runtime.mkdir(exist_ok=True, mode=0o700)
        prepare_budget_dirs()
        if shutil.disk_usage(self.root).free < 5 * 1024**3:
            raise ValueError('安装或升级需要至少5GiB空闲空间')
        previous = (self.root / 'current').resolve() if (self.root / 'current').exists() else None
        oldenv = self.env() if self.envfile.exists() else None
        if previous and not oldenv:
            raise ValueError('缺少已安装实例的配置，无法确定需保留的组件')
        saved_profiles = set(filter(None, oldenv.get('COMPOSE_PROFILES', '').split(','))) if oldenv else set()
        if previous:
            profiles = sorted(saved_profiles - {'tls'})
            if not set(profiles) <= {'emby', 'cloud', 'pt', 'dian'}:
                raise ValueError('已安装实例包含未知组件')
        # Verify first, then load exactly the selected offline images.
        keys = {'emby': 'emby', 'cloud': 'openlist', 'pt': 'downloader', 'dian': 'collector'}
        required = {'lite', 'database'} | {keys[k] for k in profiles}
        envkeys = {'lite': 'JW_IMAGE', 'database': 'POSTGRES_IMAGE', 'emby': 'EMBY_IMAGE', 'openlist': 'OPENLIST_IMAGE', 'downloader': 'QBIT_IMAGE', 'collector': 'COLLECTOR_IMAGE', 'tls': 'CADDY_IMAGE'}
        if 'tls' in saved_profiles or (assets / manifest['images']['tls']['archive']).exists():
            required.add('tls')
        if (assets / manifest['images']['collector']['archive']).exists():
            required.add('collector')
        for name in sorted(required):
            image = manifest['images'][name]
            if not image.get('external') and not (assets / image['archive']).is_file():
                raise ValueError('缺少已选组件的同版离线镜像：' + image['archive'])
        loaded = {}
        resolved={}
        previous_resolution=json.loads((self.runtime/'image-resolution.json').read_text()) if (self.runtime/'image-resolution.json').exists() else {}
        for name in sorted(required):
            image = manifest['images'][name]
            actual,ref=external_image(image) if image.get('external') else load_verified_image(assets/image['archive'])
            loaded[envkeys[name]] = actual
            resolved[name]={'source_id':image['id'],'local_id':actual,'ref':ref}
        if previous and not upgrade:
            matches=(oldenv or {}).get('JW_IMAGE')==loaded['JW_IMAGE'] or previous_resolution.get('lite',{}).get('source_id')==manifest['images']['lite']['id']
            if previous.name != manifest['version'] or not matches:
                raise ValueError('已有不同版本实例，请使用 upgrade')
            self.save_env(oldenv|loaded)
            self.publish_browser()
            write(self.runtime/'image-resolution.json',json.dumps(resolved))
            self.compose('up','-d')
            self.health(manifest['version'])
            if systemd:self.services()
            return {'ok':True,'version':manifest['version'],'resumed_existing_data':True}
        if previous:
            self.backup(for_upgrade=True)
        target = self.root / 'releases' / manifest['version']
        if target.exists():
            raise ValueError('该版本目录已存在；不覆盖已安装源码')
        unpack(assets / manifest['source'], target)
        for name in ('data', 'data/library', 'data/metadata', 'data/downloads', 'data/staging', 'openlist-transfer', 'emby', 'qbittorrent', 'caddy'):
            p = self.runtime / name
            p.mkdir(parents=True, exist_ok=True)
            os.chown(p, 10004, 10004)
        if 'pt' in profiles:self.prepare_downloader()
        values = oldenv or {'POSTGRES_PASSWORD': secrets.token_hex(32), 'OPENLIST_ADMIN_PASSWORD': secrets.token_urlsafe(36),
            'JW_BROWSER_TOKEN': secrets.token_urlsafe(40), 'COMPOSE_PROFILES': ','.join(profiles),
            'JW_CGROUP_PARENT':os.getenv('JW_CGROUP_PARENT',''),
            'JW_CLOUD_ENABLED': '1' if 'cloud' in profiles else '0',
            'JW_ORIGINS': 'http://127.0.0.1:13200,http://localhost:13200'}
        if systemd:
            default_memory=1536 if 'emby' in profiles and 'dian' in profiles else 1024
            values=values|self.resource_limits(resource_memory_mib if resource_memory_mib is not None else values.get('JW_RESOURCE_MEMORY_MIB',default_memory),resource_cpus if resource_cpus is not None else values.get('JW_RESOURCE_CPUS',1))
        values=values|{'JW_RESOURCE_SHARED':'1' if values.get('JW_CGROUP_PARENT') else '0'}
        if 'dian' in profiles:values['JW_BROWSER_APPARMOR']=self.browser_profile(target)
        values = {k: v for k, v in values.items()
                  if k not in {'COLLECTOR_IMAGE','CADDY_IMAGE'} or k in loaded}
        self.save_env(values | loaded)
        self.publish_browser()
        write(self.runtime/'image-resolution.json',json.dumps(resolved))
        self.activate(target)
        try:
            self.compose('up', '-d', '--remove-orphans')
            self.health(manifest['version'])
        except Exception:
            if previous:
                self.activate(previous)
                self.save_env(oldenv)
                self.publish_browser()
                self.restore(self.runtime / 'backups/latest.jwbackup', restart=False)
                self.compose('up', '-d')
                self.health()
            raise
        write(self.runtime / 'version.json', json.dumps({'version': manifest['version'], 'previous': str(previous) if previous else None}))
        if systemd:
            self.services()
        return {'ok': True, 'version': manifest['version'], 'url': 'http://127.0.0.1:13200', 'initial_password_file': str(self.runtime / 'data/initial-admin.txt')}

    def services(self):
        prepare_budget_dirs()
        self.publish_browser()
        socketdir = Path('/run/jianwei-lite')
        socketdir.mkdir(mode=0o750, exist_ok=True)
        os.chown(socketdir, 0, 10004)
        if not (socketdir / 'control.key').exists():
            write(socketdir / 'control.key', secrets.token_urlsafe(48) + '\n', 0o640)
        os.chown(socketdir / 'control.key', 0, 10004)
        script = self.root / 'current/scripts/manager.py'
        parent=self.env().get('JW_CGROUP_PARENT','')
        slice_line='Slice='+parent+'\n' if re.fullmatch(r'jianwei(?:-[a-z0-9]+)*\.slice',parent) else ''
        write(Path('/etc/systemd/system/jianwei-lite-control.service'), f'''[Unit]
Description=Jianwei Lite local manager
After=docker.service
Requires=docker.service
[Service]
{slice_line}Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 {script} serve --root {self.root}
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=multi-user.target
''', 0o644)
        # Recreates ephemeral /run key after boot and starts only this Compose project.
        write(Path('/etc/systemd/system/jianwei-lite.service'), f'''[Unit]
Description=Jianwei Lite boot recovery
After=docker.service network-online.target apparmor.service
Requires=docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
Restart=on-failure
RestartSec=15
ExecStart=/usr/bin/python3 {script} boot --root {self.root}
[Install]
WantedBy=multi-user.target
''', 0o644)
        write(Path('/etc/systemd/system/jianwei-lite-recover.service'), f'''[Unit]
Description=Recover unresponsive Jianwei Lite services
After=docker.service jianwei-lite.service
ConditionPathExists={self.envfile}
[Service]
Type=oneshot
TimeoutStartSec=75
Nice=15
{slice_line}ExecStart=/usr/bin/python3 {script} recover --root {self.root}
''', 0o644)
        write(Path('/etc/systemd/system/jianwei-lite-recover.timer'), '''[Unit]
Description=Check Jianwei Lite local service health
[Timer]
OnActiveSec=90s
OnUnitActiveSec=90s
AccuracySec=10s
[Install]
WantedBy=timers.target
''', 0o644)
        run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', 'jianwei-lite.service', 'jianwei-lite-control.service'])
        run(['systemctl', 'enable', '--now', 'jianwei-lite-recover.timer'])
        run(['systemctl', 'restart', 'jianwei-lite-control.service'])
        for _ in range(30):
            try:
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
                    probe.settimeout(2)
                    probe.connect(str(socketdir/'control.sock'))
                    payload=b'{"action":"status"}'
                    header=b'POST /action HTTP/1.0\r\nX-Control-Key: '+(socketdir/'control.key').read_text().strip().encode()+b'\r\nContent-Length: '+str(len(payload)).encode()+b'\r\n\r\n'
                    probe.sendall(header+payload)
                    reply=b''
                    while len(reply)<65536:
                        chunk=probe.recv(4096)
                        if not chunk:break
                        reply+=chunk
                    if b' 200 ' in reply.split(b'\r\n',1)[0]:return
            except OSError:time.sleep(.2)
        raise RuntimeError('本机控制服务未就绪，请查看journalctl -u jianwei-lite-control.service')

    def recover(self, state_path):
        """Check only running services of this instance; preserve deliberate stops."""
        ids=self.compose('ps','--status','running','-q',capture_output=True,text=True,timeout=12).stdout.split()
        if not ids:return {'ok':True,'restarted':[]}
        if any(not re.fullmatch(r'[0-9a-f]{12,64}',container) for container in ids):raise ValueError('容器编号无效')
        fields='{{.Id}} {{index .Config.Labels "com.docker.compose.service"}} {{json .State}}'
        inspected=run(['docker','inspect','--format',fields,*ids],capture_output=True,text=True,timeout=12).stdout.splitlines()
        try:previous=json.loads(state_path.read_text())
        except (OSError,ValueError):previous={}
        tracked={};restarted=[];now=int(time.time())
        states={}
        for line in inspected:
            container,service,value=line.split(maxsplit=2)
            state=json.loads(value)
            if state['Status']=='running':states[service]=(container,(state.get('Health') or {}).get('Status','-'))
        for service,(container,health) in states.items():
            entry=previous.get(container,{})
            cooldown=entry.get('restarted_at',0)
            if cooldown and now-cooldown<900:
                tracked[container]={'failures':0,'restarted_at':cooldown}
            port=HEALTH_PORTS.get(service)
            if health!='unhealthy' and (health!='-' or not port or local_service_ok(*port)):continue
            if service=='lite' and states.get('database',('', ''))[1]!='healthy':continue
            count=entry.get('failures',0)+1
            if count>=3 and now-cooldown>=900 and not restarted:
                with (self.runtime/'manager.lock').open('a') as lock:
                    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:pass
                    else:
                        status=subprocess.run(['docker','inspect','--format','{{.State.Status}}',container],
                                              capture_output=True,text=True,timeout=5)
                        if status.returncode==0 and status.stdout.strip()=='running':
                            result=subprocess.run(['docker','restart','--time','10',container],capture_output=True,timeout=22)
                            if result.returncode==0:
                                restarted.append(service)
                                count=0;cooldown=now
            tracked[container]={'failures':count,'restarted_at':cooldown}
        write(state_path,json.dumps(tracked))
        return {'ok':True,'restarted':restarted}

    def backup(self, *, for_upgrade=False):
        dest = self.runtime / 'backups'
        dest.mkdir(exist_ok=True, mode=0o700)
        # Data includes encrypted provider credentials. The backup is private (0600),
        # local only, and intentionally excludes video payload and regenerable caches.
        part = dest / 'latest.jwbackup.part'
        key = self.runtime / 'backup.key'
        if not key.exists():
            write(key, secrets.token_hex(32))
        policy = self.backup_policy()
        database_only = policy['scope'] == 'database'
        include_artwork = policy['include_artwork']
        directories = () if database_only else ('data', 'emby', 'qbittorrent', 'caddy')
        instance_files = list(BACKUP_INSTANCE_FILES)
        if any(not (self.runtime / name).is_file() for name in ('instance.env', 'version.json')):
            raise ValueError('实例恢复配置未就绪，原备份未改动')
        required_local = []
        if database_only:
            instance_files.append('data/master.key')
            if not (self.runtime / 'data/master.key').is_file():
                raise ValueError('实例解密密钥尚未生成，原备份未改动')
            library = self.runtime / 'data/library'
            if library.is_dir() and next(library.rglob('*.strm'), None):
                required_local.append('data/library')
            if (self.runtime / 'emby/data/library.db').is_file():
                required_local.append('emby/data/library.db')
        else:
            instance_files.append('downloader-password.txt')
        # Only the database dump and encrypted output need additional disk space.
        payload={'.mkv','.mp4','.avi','.m4v','.ts','.m2ts','.mov','.vob','.iso','.flac','.mp3','.m4a','.aac','.wav','.ape','.ogg','.opus','.dsf'}
        estimated=32*1024**2
        artwork_inodes=set()
        for name in directories:
            for root,dirs,file_names in os.walk(self.runtime/name,followlinks=False):
                dirs[:]=[d for d in dirs if not (Path(root)/d).is_symlink()
                         and not backup_excludes((Path(root)/d).relative_to(self.runtime),payload,include_artwork)]
                for file in file_names:
                    p=Path(root)/file
                    if p.is_symlink() or not p.is_file() or backup_excludes(p.relative_to(self.runtime),payload,include_artwork):continue
                    info=p.stat();estimated+=1024
                    if info.st_nlink>1 and backup_artwork(p.relative_to(self.runtime).as_posix()):
                        inode=info.st_dev,info.st_ino
                        if inode in artwork_inodes:continue
                        artwork_inodes.add(inode)
                    estimated+=info.st_size
        native=self.compose('exec','-T','database','psql','-U','jianwei','-d','jianwei','-Atc',"SELECT pg_database_size('jianwei')",capture_output=True,text=True).stdout.strip()
        estimated+=int(native)
        if shutil.disk_usage(self.runtime).free<int(estimated*1.10)+int(native)+5*1024**3:
            raise ValueError('备份暂存与保留一份旧备份所需空间不足，原备份未改动')
        paused = []
        if for_upgrade or not database_only:
            running = self.compose('ps', '--services', '--status', 'running', capture_output=True, text=True).stdout.split()
            paused = [x for x in running if x != 'database']
        if paused:
            self.compose('stop', *paused)
        try:
            with tempfile.TemporaryDirectory(dir=dest) as temp:
                dump = Path(temp) / 'database.dump'
                with dump.open('wb') as f:
                    self.compose('exec', '-T', 'database', 'pg_dump', '-U', 'jianwei', '-Fc', 'jianwei', stdout=f)
                with part.open('wb') as output, subprocess.Popen(['openssl','enc','-aes-256-cbc','-pbkdf2','-iter','250000','-salt','-pass','file:'+str(key)],stdin=subprocess.PIPE,stdout=output) as process:
                    with process.stdin as encrypted_input:
                        with gzip.GzipFile(fileobj=encrypted_input,mode='wb',compresslevel=1) as compressed, tarfile.open(fileobj=compressed,mode='w|') as tar:
                            tar.add(dump,arcname='database.dump')
                            manifest = json.dumps({'scope':policy['scope'], 'required_local':required_local}).encode()
                            member = tarfile.TarInfo('backup-scope.json')
                            member.mode = 0o600
                            member.size = len(manifest)
                            tar.addfile(member, io.BytesIO(manifest))
                            keep=backup_filter(self.runtime,payload,include_artwork)
                            for name in (*directories, *instance_files):
                                p=self.runtime/name
                                if p.exists():tar.add(p,arcname=name,filter=keep,recursive=name in directories)
                    if process.wait():raise RuntimeError('加密备份写入失败，原备份保留')
            part.chmod(0o600)
            tag = backup_mac(part, key.read_bytes())
            with part.open('ab') as f:
                f.write(tag)
                f.flush()
                os.fsync(f.fileno())
            os.replace(part, dest / 'latest.jwbackup')
            write(dest/'latest.json',json.dumps(policy|{'bytes':(dest/'latest.jwbackup').stat().st_size,'created_at':int(time.time())}))
        finally:
            part.unlink(missing_ok=True)
            if paused:
                self.compose('up', '-d', *paused)
        return {'ok':True,'path':str(dest/'latest.jwbackup'),'retention':1,
                **policy,'encryption':'AES-256-CBC + encrypt-then-HMAC-SHA256','key':str(key)}

    def backup_policy(self):
        path=self.runtime/'backup-policy.json'
        stored = json.loads(path.read_text()) if path.is_file() else {}
        scope = stored.get('scope')
        if scope not in BACKUP_SCOPES:
            scope = 'core' if stored.get('include_artwork') is False else 'full'
        return {'scope':scope,'include_artwork':scope == 'full'}

    def set_backup_policy(self,include_artwork=None,*,scope=None):
        if scope is None and type(include_artwork) is bool:
            scope = 'full' if include_artwork else 'core'
        if scope not in BACKUP_SCOPES:
            raise ValueError('请选择有效的备份范围')
        write(self.runtime/'backup-policy.json',json.dumps({'scope':scope,'include_artwork':scope == 'full'}))
        return {'ok':True,**self.backup_policy(),'message':'已保存下一次备份的范围'}

    def restore(self, archive, restart=True, restore_env=False, target_release=None):
        archive = child(self.runtime / 'backups', Path(archive))
        if shutil.disk_usage(self.root).free < archive.stat().st_size * 3 + 1024**3:
            raise ValueError('恢复空间不足')
        with tempfile.TemporaryDirectory(dir=self.runtime) as temp:
            temp = Path(temp)
            size=archive.stat().st_size-32
            if size<=0:raise ValueError('备份长度无效')
            with archive.open('rb') as f:
                f.seek(size)
                expected=f.read(32)
            if not hmac.compare_digest(expected, backup_mac(archive, (self.runtime / 'backup.key').read_bytes(),size)):
                raise ValueError('备份完整性校验失败')
            encrypted=temp/'encrypted.bin'
            with archive.open('rb') as source,encrypted.open('wb') as target:
                remaining=size
                while remaining:
                    chunk=source.read(min(1048576,remaining))
                    target.write(chunk);remaining-=len(chunk)
            plain = temp / 'snapshot.tar.gz'
            run(['openssl', 'enc', '-d', '-aes-256-cbc', '-pbkdf2', '-iter', '250000', '-pass', 'file:' + str(self.runtime / 'backup.key'), '-in', encrypted, '-out', plain])
            unpack(plain, temp / 'snapshot', backup=True)
            temp = temp / 'snapshot'
            release=child(self.root/'releases',Path(target_release)) if target_release else self.root/'current'
            expected=(release/'VERSION').read_text().strip()
            saved=json.loads((temp/'version.json').read_text())['version']
            if saved!=expected:
                raise ValueError('备份版本与目标代码不一致；请使用匹配版本的备份，当前服务未改动')
            manifest = temp / 'backup-scope.json'
            scope = json.loads(manifest.read_text()) if manifest.is_file() else {}
            database_only = scope.get('scope') == 'database'
            if database_only:
                existing_key = self.runtime / 'data/master.key'
                if not existing_key.is_file() or not (temp/'data/master.key').is_file() or not hmac.compare_digest(
                        existing_key.read_bytes(), (temp/'data/master.key').read_bytes()):
                    raise ValueError('仅数据库备份需要同一实例的数据盘和解密密钥，当前服务未改动')
                required = scope.get('required_local', [])
                if ('data/library' in required and not next((self.runtime/'data/library').rglob('*.strm'), None)
                        or 'emby/data/library.db' in required and not (self.runtime/'emby/data/library.db').is_file()):
                    raise ValueError('仅数据库备份需要原 STRM 和 Emby 数据盘，当前服务未改动')
            running=self.compose('ps','--services','--status','running',capture_output=True,text=True).stdout.split()
            paused=[x for x in running if x!='database']
            if paused:self.compose('stop',*paused)
            if target_release:self.activate(release)
            if restore_env:
                write(self.envfile, (temp / 'instance.env').read_text())
                self.publish_browser()
            with (temp / 'database.dump').open('rb') as f:
                self.compose('exec', '-T', 'database', 'pg_restore', '--single-transaction', '--exit-on-error', '--clean', '--if-exists', '-U', 'jianwei', '-d', 'jianwei', stdin=f)
            for name in (() if database_only else ('data', 'emby', 'qbittorrent', 'caddy')):
                if (temp / name).exists():
                    if name == 'data':
                        restore_backup_data(temp / name, self.runtime / name)
                    else:
                        shutil.copytree(temp / name, self.runtime / name, dirs_exist_ok=True)
                    for p in (self.runtime/name).rglob('*'):
                        if not p.is_symlink():os.chown(p,10004,10004)
            for name in ('Caddyfile','domain.json','image-resolution.json','downloader-password.txt','backup-policy.json'):
                if (temp/name).exists():write(self.runtime/name,(temp/name).read_text(),0o644 if name=='Caddyfile' else 0o600)
            if (temp / 'version.json').exists():
                write(self.runtime / 'version.json', (temp / 'version.json').read_text())
        if restart:
            self.compose('up', '-d', *sorted(set(paused)|{'lite'}))
            self.health()
        return {'ok': True}

    @staticmethod
    def playback_hosts(value):
        items=[{'host':value['playback'],'line':''}] if value.get('playback') else []
        return items+value.get('playback_aliases',[])

    def domain(self, domain, email, playback='', mode='managed', playback_aliases=None, cert_method=''):
        pattern = r'(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}'
        email_ok = bool(re.fullmatch(r'[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}', email))
        if not re.fullmatch(pattern, domain) or (playback and (playback == domain or not re.fullmatch(pattern, playback))) or ((email or mode=='managed') and not email_ok):
            raise ValueError('域名或邮箱格式无效')
        if mode not in ('managed', 'external'):
            raise ValueError('请选择有效的证书管理方式')
        aliases=playback_aliases or []
        if not isinstance(aliases,list) or len(aliases)>8:raise ValueError('最多添加 8 个备用播放域名')
        hosts={domain,playback}
        for row in aliases:
            if not isinstance(row,dict) or set(row)!={'host','line'} or not isinstance(row['host'],str) or not isinstance(row['line'],str):raise ValueError('播放域名或线路格式有误')
            if not re.fullmatch(pattern,row['host']) or row['host'] in hosts or row['line'] and not re.fullmatch(r'[a-z][a-z0-9-]{1,29}',row['line']):raise ValueError('播放域名重复或格式有误')
            hosts.add(row['host'])
        cert_method=cert_method or ('managed_http' if mode=='managed' else 'external')
        if cert_method not in ({'managed_http'} if mode=='managed' else {'external','cloudflare_dns'}):raise ValueError('证书验证方式与入口模式不匹配')
        config_value={'domain':domain,'playback':playback,'playback_aliases':aliases,'email':email,'enabled':True,'mode':mode,'cert_method':cert_method}
        old = self.env()
        if mode == 'managed' and not old.get('CADDY_IMAGE'):
            raise ValueError('请先导入本版本的TLS离线镜像')
        profiles = set(filter(None, old.get('COMPOSE_PROFILES', '').split(',')))
        if mode == 'external' and 'tls' in profiles:
            raise ValueError('切换到现有反代前，请先关闭 Lite 托管的 TLS 入口')
        if mode == 'managed' and 'tls' not in profiles:
            for port, key in ((80, 'JW_TLS_HTTP_PUBLISH'), (443, 'JW_TLS_HTTPS_PUBLISH')):
                if old.get(key, str(port)) != str(port):
                    continue
                with socket.socket() as check:
                    try:check.bind(('0.0.0.0', port))
                    except OSError:
                        raise ValueError('80/443 已由宿主服务占用，请选择「现有反向代理」以免影响原有站点') from None
        values = dict(old)
        values['JW_ORIGINS'] = 'http://127.0.0.1:13200,http://localhost:13200,https://' + domain
        if mode == 'external':
            # A host-local reverse proxy reaches the container via docker-proxy.
            # Trust only the verified IPv4 bridge gateway, never its subnet.
            import ipaddress
            ident = run(['docker', 'network', 'inspect', PROJECT+'_default', '--format', '{{.Id}}'], capture_output=True, text=True).stdout.strip()
            if not re.fullmatch(r'[0-9a-f]{64}', ident):
                raise ValueError('无法确定 Lite 本地网桥，请先检查容器网络')
            links = json.loads(run(['ip', '-j', '-4', 'addr', 'show', 'dev', 'br-'+ident[:12]],capture_output=True,text=True).stdout)
            addresses = [address['local'] for link in links for address in link['addr_info'] if address['family']=='inet']
            if len(addresses) != 1:
                raise ValueError('无法确定本机反代的来源地址')
            values['JW_TRUSTED_PROXIES'] = '127.0.0.1,'+str(ipaddress.IPv4Address(addresses[0]))
        else:
            values.pop('JW_TRUSTED_PROXIES', None)
        path = self.runtime / 'Caddyfile'
        prior = path.read_text() if path.exists() else None
        if mode == 'managed':
            values['COMPOSE_PROFILES'] = ','.join(sorted(profiles | {'tls'}))
            config = '{\n email ' + email + '\n admin off\n}\n' + domain + ' {\n encode gzip\n @private path /media/* /emby/*\n respond @private 404\n reverse_proxy lite:8080\n header Strict-Transport-Security "max-age=31536000"\n}\n'
            playback_hosts=self.playback_hosts(config_value)
            if playback_hosts:
                root_api='System|Users|Items|Shows|Videos|Video|Audio|Sessions|Genres|Persons|Artists|Studios|Search|DisplayPreferences|UserViews|LiveTv|Branding|Localization|Collections|Playlists'
                config += ', '.join(row['host'] for row in playback_hosts) + ' {\n @playing path /emby/* /health\n handle @playing {\n reverse_proxy lite:8080\n }\n @rootapi path_regexp rootapi (?i)^/('+root_api+')(?:/|$)\n handle @rootapi {\n rewrite /emby{uri}\n reverse_proxy lite:8080\n }\n @root path / /emby\n handle @root {\n rewrite /emby/System/Info/Public\n reverse_proxy lite:8080\n }\n handle {\n respond 404\n }\n}\n'
            write(path, config, 0o644)
        try:
            if values!=old or mode=='managed':
                self.save_env(values)
                self.compose('up', '-d', *(['lite', 'tls'] if mode == 'managed' else ['lite']))
            if mode == 'managed' and 'tls' in profiles:
                self.compose('restart', 'tls')
            self.health()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.save_env(old)
            if prior is not None:write(path, prior, 0o644)
            if mode == 'managed' and 'tls' not in profiles:
                self.compose('--profile', 'tls', 'stop', 'tls')
                if prior is None:path.unlink(missing_ok=True)
            self.compose('up', '-d', *(['lite', 'tls'] if 'tls' in profiles else ['lite']))
            if 'tls' in profiles:self.compose('restart', 'tls')
            raise ValueError('域名未能应用，已恢复原配置') from None
        write(self.runtime / 'domain.json', json.dumps(config_value))
        return {'ok': True,'domain':config_value,'message': '已申请证书，请验证公网访问' if mode=='managed' else '已保存域名。证书和反向代理启用后可验证公网入口。'}

    def components(self,assets,profiles):
        profiles=set(filter(None,profiles.split(',')))
        mapping={'emby':('emby','EMBY_IMAGE'),'cloud':('openlist','OPENLIST_IMAGE'),
                 'pt':('downloader','QBIT_IMAGE'),'dian':('collector','COLLECTOR_IMAGE')}
        if not profiles<=set(mapping):raise ValueError('未知组件')
        manifest=verify_assets(Path(assets))
        if manifest['version']!=self.status()['version']['version']:raise ValueError('组件必须来自当前安装版本')
        values=self.env()
        old=set(filter(None,values.get('COMPOSE_PROFILES','').split(',')))
        for name in profiles:
            service,key=mapping[name];image=manifest['images'][service]
            actual,ref=external_image(image) if image.get('external') else load_verified_image(Path(assets)/image['archive'])
            values[key]=actual
        for name in old-profiles-{'tls'}:
            if name == 'dian':
                self.set_browser(False)
            else:
                self.compose('--profile',name,'stop',mapping[name][0])
        values['COMPOSE_PROFILES']=','.join(sorted(profiles|(old&{'tls'})))
        values['JW_CLOUD_ENABLED']='1' if 'cloud' in profiles else '0'
        if 'dian' in profiles:values['JW_BROWSER_APPARMOR']=self.browser_profile(self.root/'current')
        if 'pt' in profiles:self.prepare_downloader()
        self.save_env(values)
        self.compose('up','-d')
        self.publish_browser(values)
        self.health()
        return {'ok':True,'components':sorted(profiles)}

    def browser_status(self, values=None):
        values = self.env() if values is None else values
        image = values.get('COLLECTOR_IMAGE', '')
        enabled = 'dian' in values.get('COMPOSE_PROFILES', '').split(',')
        result = {'enabled': enabled, 'available': bool(re.fullmatch(r'sha256:[0-9a-f]{64}', image))}
        if not enabled:
            return result | {'state': 'off'}
        try:
            report = self.compose('--profile', 'dian', 'ps', '-q', 'collector',
                                  capture_output=True, text=True, timeout=4).stdout.strip()
            running = bool(report)
        except (subprocess.SubprocessError, OSError):
            return result | {'state': 'unknown'}
        return result | {'state': 'running' if running else 'stopped'}

    def set_browser(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('请选择开启或关闭浏览器服务')
        old = self.env()
        profiles = set(filter(None, old.get('COMPOSE_PROFILES', '').split(',')))
        args = ('--profile', 'dian')
        if enabled:
            if not self.browser_status(old)['available']:
                raise ValueError('当前版本尚未导入浏览器离线镜像，请按安装说明导入后再开启')
            try:
                run(['docker', 'image', 'inspect', old['COLLECTOR_IMAGE']], capture_output=True, timeout=5)
            except (subprocess.SubprocessError, OSError):
                raise ValueError('本机缺少已校验的浏览器镜像，请重新导入本版本离线镜像') from None
        updated = old | {'COMPOSE_PROFILES': ','.join(sorted(
            profiles | {'dian'} if enabled else profiles - {'dian'}))}
        if enabled:
            updated['JW_BROWSER_APPARMOR'] = self.browser_profile(self.root / 'current')
        else:
            # Reject new collection work immediately and let an admitted
            # request, including any active unlock, finish on graceful stop.
            publish_browser_switch(False)
        try:
            if enabled:
                self.save_env(updated)
                self.compose(*args, 'up', '-d', '--no-deps', '--pull', 'never',
                             '--wait', '--wait-timeout', '18', 'collector', timeout=25)
                self.publish_browser(updated)
            else:
                self.compose(*args, 'stop', 'collector', timeout=100)
                self.save_env(updated)
        except (subprocess.SubprocessError, OSError):
            self.save_env(old)
            self.publish_browser(old)
            if enabled and 'dian' not in profiles:
                try:
                    self.compose(*args, 'stop', 'collector', timeout=95)
                except (subprocess.SubprocessError, OSError):
                    raise ValueError('浏览器开启未通过，配置已恢复为关闭，请在主机检查采集器状态') from None
            raise ValueError('浏览器服务切换未完成，已恢复原开关设置，请检查本机管理服务') from None
        return {'ok': True, 'browser': self.browser_status(updated),
                'message': '浏览器服务已开启' if enabled else '浏览器服务已停止'}

    def domain_disable(self, delete=False):
        values = self.env()
        if 'tls' in values.get('COMPOSE_PROFILES', '').split(','):
            self.compose('--profile', 'tls', 'stop', 'tls')
        values['COMPOSE_PROFILES'] = ','.join(x for x in values.get('COMPOSE_PROFILES', '').split(',') if x != 'tls')
        values['JW_ORIGINS'] = 'http://127.0.0.1:13200,http://localhost:13200'
        values.pop('JW_TRUSTED_PROXIES', None)
        self.save_env(values)
        write(self.runtime / 'domain.json', json.dumps({'enabled': False}))
        self.compose('up', '-d', 'lite')
        if delete:
            target = child(self.runtime, self.runtime / 'caddy')
            shutil.rmtree(target)
            target.mkdir()
            os.chown(target,10004,10004)
        return {'ok': True}

    def certbot_lineage(self, domain, host=''):
        names={host} if host else {domain.get('domain'), domain.get('playback')} - {'',None}
        configured=f'jianwei-lite-{hashlib.sha256(host.encode()).hexdigest()[:12]}' if host else ''
        for name in ((configured,) if host else ('jianwei-lite', 'jianwei-lite-rn')):
            path = Path('/etc/letsencrypt/live') / name / 'fullchain.pem'
            if not path.exists():
                continue
            try:cert = ssl._ssl._test_decode_cert(str(path))
            except (OSError, ssl.SSLError, ValueError):continue
            if names and names == {value for kind, value in cert.get('subjectAltName', ()) if kind == 'DNS'}:
                return name
        return ''

    def cloudflare_certificate(self, body):
        # Certbot can only reconfigure or renew this Lite instance's own lineage.
        status = self.status()
        domain = status['domain']
        dns = status['dns_certificate']
        if not dns['available'] or not domain.get('enabled') or domain.get('mode') != 'external':
            raise ValueError('请先安装 Certbot 的 DNS Cloudflare 插件并启用现有反代域名')
        operation = body.get('operation')
        if operation not in ('test', 'apply', 'renew'):
            raise ValueError('请选择测试、申请或续期')
        target=body.get('host','')
        eligible=[entry['host'] for entry in domain.get('playback_aliases',[])]
        if target and target not in eligible:raise ValueError('请选择已登记的备用播放域名')
        hosts = [target] if target else [host for host in (domain.get('domain'), domain.get('playback')) if host]
        if not hosts or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{1,251})[a-z0-9]', host) for host in hosts):
            raise ValueError('请先保存有效域名')
        credential = self.runtime / 'cloudflare-dns.ini'
        token = body.get('token', '')
        if not isinstance(token, str) or (token and not re.fullmatch(r'[A-Za-z0-9_-]{16,200}', token)):
            raise ValueError('Cloudflare API Token 格式无效')
        if not token and not credential.is_file():
            raise ValueError('请填写限定目标区域的 Cloudflare DNS API Token')
        existing=self.certbot_lineage(domain,target) if target else dns['lineage']
        lineage=existing or ('jianwei-lite-'+hashlib.sha256(target.encode()).hexdigest()[:12] if target else 'jianwei-lite')
        if not existing and (Path('/etc/letsencrypt/renewal') / f'{lineage}.conf').exists():
            raise ValueError('同名证书的域名与当前设置不同，请在主机核对后继续')
        old = credential.read_text() if credential.is_file() else None
        options = ['--non-interactive', '--no-directory-hooks', '--cert-name', lineage]
        auth = ['--dns-cloudflare', '--dns-cloudflare-credentials', str(credential),'--dns-cloudflare-propagation-seconds','30']
        domains = [arg for host in hosts for arg in ('-d', host)]
        email = (body.get('email') or domain.get('email') or '').strip()
        if operation == 'apply' and not existing and not re.fullmatch(r'[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}', email):
            raise ValueError('第一次申请需要填写证书联系人邮箱')
        if operation == 'renew' and (not (existing and (dns['configured'] if not target else dns.get('aliases',{}).get(target,{}).get('configured'))) or token):
            raise ValueError('请先保存 DNS 验证配置，再使用已配置的令牌续期')
        if token:
            write(credential, 'dns_cloudflare_api_token = '+token+'\n', 0o600)
        def restore_token():
            if token and old is None:credential.unlink(missing_ok=True)
            elif token:write(credential,old,0o600)
        command = ['certbot']
        live = Path('/etc/letsencrypt/live')/lineage
        chain = live/'fullchain.pem'
        before = chain.resolve() if chain.is_file() else None
        if operation == 'test':
            command += ['certonly', '--dry-run']+options+auth+domains
            if email:command += ['--email',email,'--agree-tos']
        elif operation == 'apply' and existing:
            command += ['reconfigure']+options+auth
        elif operation == 'apply':
            command += ['certonly','--agree-tos','--email',email]+options+auth+domains
        else:
            command += ['renew']+options
        try:
            run(command,capture_output=True,text=True,timeout=105)
        except (OSError, subprocess.SubprocessError):
            restore_token()
            raise ValueError('DNS 验证或签发失败，请检查令牌区域权限、DNS 解析和本机 Certbot 日志') from None
        if operation == 'test':
            restore_token()
            return {'ok':True,'message':'DNS 测试签发成功，线上证书与续期设置保持当前状态'}
        record=self.runtime/'cloudflare-dns.json'
        saved=json.loads(record.read_text()) if record.is_file() else {}
        if target:saved.setdefault('aliases',{})[target]={'lineage':lineage,'hosts':hosts}
        else:saved.update(lineage=lineage,hosts=hosts)
        write(record,json.dumps(saved))
        if operation == 'renew':
            if before == chain.resolve():return {'ok':True,'message':'已检查续期窗口，证书当前无需更新'}
            hook = Path('/etc/letsencrypt/renewal-hooks/deploy') / f'50-{lineage}-nginx'
            if hook.is_file():
                try:run([hook],env=os.environ|{'RENEWED_LINEAGE':str(live)},timeout=10,capture_output=True)
                except (OSError,subprocess.SubprocessError):return {'ok':True,'message':'证书已续签，反向代理未能重新载入，请检查 Nginx'}
                return {'ok':True,'message':'证书已续签，已重新加载 Lite 站点使用的 Nginx'}
            return {'ok':True,'message':'证书已续签，请让现有反向代理重新加载证书'}
        return {'ok':True,'message':'已保存 Cloudflare DNS 验证与续期配置'}

    def status(self):
        certs = []
        domain_file = self.runtime / 'domain.json'
        domain = json.loads(domain_file.read_text()) if domain_file.exists() else {'enabled':False}
        for p in (self.runtime / 'caddy').rglob('*.crt'):
            try:
                cert = ssl._ssl._test_decode_cert(str(p))
                certs.append({'domain': p.stem, 'expires': cert['notAfter']})
            except Exception:
                pass
        names={domain.get('domain'),*(r['host'] for r in self.playback_hosts(domain))}-{None,''}
        if domain.get('mode')=='external':
            for p in sorted(Path('/etc/letsencrypt/live').glob('*/fullchain.pem'))[:100]:
                try:
                    cert = ssl._ssl._test_decode_cert(str(p))
                    matching = names & {name for kind,name in cert.get('subjectAltName',()) if kind=='DNS'}
                    certs.extend({'domain':name,'expires':cert['notAfter'],'expires_epoch':int(ssl.cert_time_to_seconds(cert['notAfter'])),'lineage':p.parent.name} for name in sorted(matching))
                except (OSError,ssl.SSLError,ValueError):
                    continue
        lineage = self.certbot_lineage(domain) if domain.get('mode')=='external' else ''
        dns_file = self.runtime/'cloudflare-dns.json'
        dns_config = json.loads(dns_file.read_text()) if dns_file.is_file() else {}
        from importlib.util import find_spec
        dns_certificate = {'available': bool(shutil.which('certbot') and find_spec('certbot_dns_cloudflare')) and domain.get('mode')=='external',
                           'configured': bool(lineage and dns_config.get('lineage')==lineage and (self.runtime/'cloudflare-dns.ini').is_file()),
                           'lineage':lineage,'aliases':{name:{'lineage':site,'configured':bool(site and dns_config.get('aliases',{}).get(name,{}).get('lineage')==site and (self.runtime/'cloudflare-dns.ini').is_file())}
                              for name in (item['host'] for item in domain.get('playback_aliases',[])) if (site:=self.certbot_lineage(domain,name))}}
        backup_status=self.runtime/'backups/latest.json'
        return {'version': json.loads((self.runtime / 'version.json').read_text()),
                'domain': domain,
                'certificates': certs, 'renewal': 'Certbot' if domain.get('mode')=='external' else 'Caddy',
                'dns_certificate':dns_certificate,'backup_exists': (self.runtime / 'backups/latest.jwbackup').exists(),
                'backup_policy':self.backup_policy(),'backup_last':json.loads(backup_status.read_text()) if backup_status.is_file() else {},
                'browser': self.browser_status()}

    def prepare_collector(self):
        """Internal control action. Caller cannot choose a container, amount or path."""
        empty={'reclaimed_mib':0}
        if self.env().get('JW_CGROUP_PARENT')!='jianwei-lite.slice':return empty
        root=Path('/sys/fs/cgroup/jianwei.slice/jianwei-lite.slice')
        if not root.is_dir() or not (root/'memory.max').is_file():return empty
        if (root/'memory.max').read_text().strip()=='max' or int((root/'memory.max').read_text())<1024**3:return empty
        if time.monotonic()-getattr(self,'_collector_at',-100)<45:return empty
        self._collector_at=time.monotonic()
        if not (Path('/run/jianwei-lite-budget/browser-state').read_text().strip()=='on'):return empty
        container=PROJECT+'-emby-1'
        cid=run(['docker','inspect','--format','{{.Id}}',container],capture_output=True,text=True,timeout=3).stdout.strip()
        if not re.fullmatch(r'[a-f0-9]{64}',cid):return empty
        emby=root/('docker-'+cid+'.scope')
        if not emby.is_dir() or emby.resolve()!=emby:return empty
        query="""SELECT NOT EXISTS(SELECT 1 FROM playback_leases WHERE expires_at>now()
          UNION ALL SELECT 1 FROM playback_demands WHERE expires_at>now()
          UNION ALL SELECT 1 FROM emby_active_devices WHERE expires_at>now()
          UNION ALL SELECT 1 FROM proxy_transfers WHERE expires_at>now()
          UNION ALL SELECT 1 FROM account_waiters WHERE expires_at>now())"""
        def idle():
            return run(['docker','exec',PROJECT+'-database-1','psql','-U','jianwei','-d','jianwei','-Atc',query],
                       capture_output=True,text=True,timeout=3).stdout.strip()=='t'
        path='/run/jianwei-lite-heavy/operation.lock'
        try:
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600)
            os.fchown(fd,10004,10004)
        except FileExistsError:
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as lock:
            if not stat.S_ISREG(os.fstat(fd).st_mode):return empty
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return {'reclaimed_mib':collector_headroom(root,emby,idle)}

    def action(self, action, body):
        if action == 'collector_headroom':
            return self.prepare_collector()
        if action == 'status':
            return self.status()
        if action == 'browser_set':
            return self.set_browser(body.get('enabled'))
        if action == 'resources_set':
            return self.live_resources(body.get('memory_mib'), body.get('cpus'))
        if action == 'backup':
            return self.backup()
        if action == 'backup_policy':
            return self.set_backup_policy(body.get('include_artwork'),scope=body.get('scope'))
        if action == 'domain_apply':
            return self.domain(body.get('domain', '').lower().strip(), body.get('email', ''),
                               body.get('playback', '').lower().strip(), body.get('mode', 'managed'),body.get('playback_aliases'),body.get('cert_method',''))
        if action == 'certificate_cloudflare':
            return self.cloudflare_certificate(body)
        if action in ('domain_disable', 'certificate_delete'):
            if self.status()['domain'].get('mode')=='external':
                raise ValueError('请先在现有反向代理停用这两个域名或移除其证书。Lite 不修改现有站点。')
            return self.domain_disable(action == 'certificate_delete')
        if action == 'certificate_renew':
            if self.status()['domain'].get('mode')=='external':
                raise ValueError('由现有反向代理续签证书，可在 Lite 验证 HTTPS')
            self.compose('--profile', 'tls', 'restart', 'tls')
            return {'ok': True, 'message': '已触发Caddy重新检查；实际签发结果请看证书到期时间'}
        if action == 'check':
            with urllib.request.urlopen(urllib.request.Request('https://api.github.com/repos/' + REPO + '/releases/latest', headers={'User-Agent': PROJECT}), timeout=15) as r:
                release = json.load(r)
            return {'ok': True, 'latest': release['tag_name'], 'url': release['html_url'], 'message': '请下载该版本离线包并使用本机upgrade；不会执行远程脚本'}
        raise ValueError('主机操作未开放；升级/回滚/恢复请使用本机命令')


def serve(manager):
    prepare_budget_dirs()
    stop=threading.Event()
    monitor=threading.Thread(target=publish_budget,args=(manager,stop),daemon=True)
    monitor.start()
    path = Path('/run/jianwei-lite/control.sock')
    path.unlink(missing_ok=True)
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            key = Path('/run/jianwei-lite/control.key').read_text().strip()
            if self.path != '/action' or not secrets.compare_digest(self.headers.get('X-Control-Key', ''), key):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 16384:
                    raise ValueError('请求过大')
                body = json.loads(self.rfile.read(length))
                with (manager.runtime / 'manager.lock').open('a') as lock:
                    if body['action'] != 'status':
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if body['action'] == 'backup':
                        # A backup stops the app for a consistent snapshot. Return before
                        # that stop, then let the independent host process own the work.
                        log = manager.runtime / 'host-operation.log'
                        with log.open('wb') as output:
                            log.chmod(0o600)
                            subprocess.Popen([sys.executable, str(SOURCE / 'scripts/manager.py'), 'backup', '--root', str(manager.root)], stdout=output, stderr=output, start_new_session=True)
                        result = {'ok': True, 'message': '备份已交给本机管理器；完成状态见系统页或host-operation.log'}
                    else:
                        result = manager.action(body['action'], body.get('body') or {})
                raw = json.dumps(result, ensure_ascii=False).encode()
                self.send_response(200)
            except Exception as error:
                raw = json.dumps({'error': str(error) if isinstance(error, ValueError) else type(error).__name__}).encode()
                self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def log_message(self, *args):
            pass
    with socketserver.ThreadingUnixStreamServer(str(path), Handler) as server:
        server.daemon_threads = True
        path.chmod(0o660)
        os.chown(path, 0, 10004)
        try:server.serve_forever()
        finally:
            stop.set();monitor.join(3)


def main():
    parser = argparse.ArgumentParser(description='见微 Lite 离线安装、升级、备份恢复')
    parser.add_argument('command', choices=['install', 'upgrade', 'components', 'resources', 'fetch-emby', 'uninstall', 'backup', 'restore', 'rollback', 'status', 'domain', 'domain-disable', 'reset-admin', 'serve', 'boot', 'recover'])
    parser.add_argument('--root', default='/opt/jianwei-lite')
    parser.add_argument('--assets', default=str(SOURCE))
    parser.add_argument('--profiles', default='emby')
    parser.add_argument('--no-systemd', action='store_true')
    parser.add_argument('--resource-memory-mib',type=int)
    parser.add_argument('--resource-cpus',type=float)
    parser.add_argument('--export-emby',help='为本人离线安装导出Emby归档；目标文件必须尚不存在')
    parser.add_argument('--domain')
    parser.add_argument('--email')
    args = parser.parse_args()
    if args.command=='fetch-emby':
        manifest=verify_assets(Path(args.assets).resolve())
        image=manifest['images']['emby'];ref=image['official_digest']
        if not image.get('external') or not re.fullmatch(r'emby/embyserver@sha256:[0-9a-f]{64}',ref):raise ValueError('Emby摘要无效')
        run(['docker','pull','--platform','linux/amd64',ref])
        actual,_=external_image(image)
        result={'ok':True,'official_digest':ref,'local_id':actual}
        if args.export_emby:
            target=Path(args.export_emby).resolve()
            if target.exists() or target.is_symlink():raise ValueError('不覆盖已有文件')
            if not re.fullmatch(r'emby/embyserver:[0-9.]+',image['ref']):raise ValueError('Emby官方版本标签无效')
            run(['docker','tag',actual,image['ref']])
            with gzip.open(target,'xb',compresslevel=1) as output:
                proc=subprocess.Popen(['docker','save',image['ref']],stdout=subprocess.PIPE)
                shutil.copyfileobj(proc.stdout,output)
                if proc.wait()!=0:raise RuntimeError('个人镜像导出失败')
            h=hashlib.sha256()
            with target.open('rb') as f:
                for chunk in iter(lambda:f.read(1048576),b''):h.update(chunk)
            write(target.with_suffix(target.suffix+'.sha256'),h.hexdigest()+'  '+target.name+'\n')
            result.update(export=str(target),bytes=target.stat().st_size,sha256=h.hexdigest())
        print(json.dumps(result,ensure_ascii=False))
        return
    manager = Manager(args.root)
    if args.command == 'serve':
        serve(manager)
        return
    manager.runtime.mkdir(parents=True,exist_ok=True,mode=0o700)
    lock=(manager.runtime/'manager.lock').open('a')
    if args.command=='recover':
        print(json.dumps(manager.recover(Path('/run/jianwei-lite-budget/health-recovery.json')),ensure_ascii=False))
        return
    if args.command!='status':fcntl.flock(lock,fcntl.LOCK_EX)
    if args.command in ('install', 'upgrade'):
        result = manager.install(args.assets, args.profiles, args.command == 'upgrade', not args.no_systemd,args.resource_memory_mib,args.resource_cpus)
    elif args.command=='components':
        result=manager.components(args.assets,args.profiles)
    elif args.command=='resources':
        result=manager.set_resources(args.resource_memory_mib,args.resource_cpus)
    elif args.command == 'backup':
        result = manager.backup()
    elif args.command == 'restore':
        result = manager.restore(manager.runtime / 'backups/latest.jwbackup')
    elif args.command == 'rollback':
        version = json.loads((manager.runtime / 'version.json').read_text())
        previous = Path(version.get('previous') or '')
        if not previous.is_relative_to(manager.root / 'releases') or not previous.is_dir():
            raise ValueError('没有可回滚版本')
        # image IDs and secrets in the backup belong to the pre-upgrade version.
        # Validate the authenticated snapshot version before stopping or switching.
        manager.restore(manager.runtime / 'backups/latest.jwbackup', restore_env=True,target_release=previous)
        result = {'ok': True, 'rolled_back': previous.name}
    elif args.command == 'uninstall':
        manager.compose('down', '--remove-orphans')
        for service in ('jianwei-lite-recover.timer', 'jianwei-lite.service', 'jianwei-lite-control.service'):
            subprocess.run(['systemctl', 'disable', '--now', service], capture_output=True)
        result = {'ok': True, 'retained_data': str(manager.runtime)}
    elif args.command == 'domain':
        result = manager.domain(args.domain or '', args.email or '')
    elif args.command == 'domain-disable':
        result = manager.domain_disable()
    elif args.command == 'reset-admin':
        code = 'import secrets;from orchestrator import db;from orchestrator.security import password_hash;p=secrets.token_urlsafe(24);db.save_setting("admin_hash",password_hash(p));db.save_setting("admin_totp","");db.save_setting("admin_username","admin");c=db.pool().connection();\nwith db.tx() as c:c.execute("DELETE FROM sessions")\nprint(p)'
        secret = manager.compose('exec', '-T', 'lite', 'python', '-c', code, capture_output=True, text=True).stdout.strip()
        write(manager.runtime / 'admin-reset.txt', secret + '\n')
        result = {'ok': True, 'password_file': str(manager.runtime / 'admin-reset.txt')}
    elif args.command == 'boot':
        if 'dian' in manager.env().get('COMPOSE_PROFILES','').split(','):manager.browser_profile(manager.root/'current')
        manager.services()
        manager.compose('up', '-d')
        result = {'ok': True}
    else:
        result = manager.status()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
