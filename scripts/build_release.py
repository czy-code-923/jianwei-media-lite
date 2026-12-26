"""Build offline assets on an isolated Linux CI runner; never contacts a deployment."""
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import urllib.request

ROOT=Path(__file__).resolve().parents[1]
DIST=ROOT/'dist'

def run(args,**kw):
    return subprocess.run(args,check=True,**kw)

def pull(ref):
    # Registry throttling is transient; retry the same reference without
    # changing supplier, version or checksum policy.
    for attempt in range(3):
        try:return run(['docker','pull',ref])
        except subprocess.CalledProcessError:
            if attempt==2:raise
            time.sleep(3*(attempt+1))

def hashfile(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(1048576),b''):h.update(b)
    return h.hexdigest()

def checksums(folder=DIST):
    (folder/'SHA256SUMS').write_text(''.join(hashfile(p)+'  '+p.name+'\n' for p in sorted(folder.iterdir()) if p.is_file() and p.name!='SHA256SUMS'))

def download_verified(url,path,expected):
    with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'jianwei-lite-source'}),timeout=90) as response,path.open('wb') as output:
        while part:=response.read(1048576):output.write(part)
    if hashfile(path)!=expected:raise ValueError('pinned component checksum mismatch')

def main():
    if DIST.exists() and any(DIST.iterdir()):raise ValueError('发布输出目录不为空，请先归档旧资产再构建；不会混入上一轮二进制')
    DIST.mkdir(exist_ok=True)
    version=(ROOT/'VERSION').read_text().strip()
    import ast,tomllib
    project=tomllib.loads((ROOT/'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
    parsed=ast.parse((ROOT/'orchestrator/config.py').read_text(encoding='utf-8'))
    runtime=[ast.literal_eval(node.value) for node in parsed.body if isinstance(node,ast.Assign)
             and any(isinstance(target,ast.Name) and target.id=='VERSION' for target in node.targets)]
    if project!=version or runtime!=[version]:raise ValueError('项目、安装包与后台版本不一致，已停止构建')
    manifest={'repository':'czy-code-923/jianwei-media-lite','version':version,'platform':'linux/amd64',
              'source':'jianwei-media-lite-'+version+'-source.tar.gz','images':{},
              'commit':run(['git','rev-parse','HEAD'],capture_output=True,text=True).stdout.strip()}
    pull('python:3.13-slim')
    base=run(['docker','image','inspect','python:3.13-slim','--format','{{index .RepoDigests 0}}'],capture_output=True,text=True).stdout.strip()
    manifest['python_base']=base
    for name,dockerfile in [('lite','Dockerfile'),('collector','Dockerfile.collector')]:
        run(['docker','build','--build-arg','PYTHON_IMAGE='+base,'-f',dockerfile,'-t','jianwei-lite-'+name+':'+version,'.'])
    component='https://github.com/czy-code-923/jianwei-media-orchestrator/releases/download/openlist-v4.2.10-jw.1/'
    patched='jianwei-openlist:4.2.10-jw.1'
    with tempfile.TemporaryDirectory() as temporary:
        image=Path(temporary)/'openlist-image.tar.gz'
        download_verified(component+'openlist-4.2.10-jw.1-image.tar.gz',image,'c23224d1d304681d170be0fd6a364cd401d2e575f1990110df1fb81e042ce62b')
        run(['docker','load','-i',str(image)])
    source_name='OpenList-4.2.10-jw.1-complete-source.tar.gz'
    download_verified(component+'openlist-4.2.10-jw.1-source.tar.gz',DIST/source_name,'87f7853425f793cadd1aac14a1d2dc5d2e74212e3c8c04f77314ddb8a06b94ec')
    manifest['openlist_component']={'version':'4.2.10-jw.1','source':source_name,'provenance':component+'provenance.json'}
    refs={'lite':'jianwei-lite-lite:'+version,'database':'postgres:17-alpine',
          'emby':'emby/embyserver:4.10.3.0','openlist':patched,
          'downloader':'lscr.io/linuxserver/qbittorrent:5.1.4','collector':'jianwei-lite-collector:'+version,'tls':'caddy:2.10.2-alpine'}
    for name,ref in refs.items():
        if name not in ('lite','collector','openlist'):pull(ref)
        info=json.loads(run(['docker','image','inspect',ref],capture_output=True,text=True).stdout)[0]
        probe=run(['docker','run','--rm','--network','none','--read-only','--user','0:0','--cap-drop','ALL','--cap-add','DAC_READ_SEARCH','--memory','64m','--cpus','0.25','--entrypoint','/bin/sh',info['Id'],'-c','du -sxk /'],capture_output=True,text=True)
        visible=int(probe.stdout.split()[0])*1024
        if name=='emby':
            # Emby is separately licensed: test the official binary, publish
            # its immutable identity/metadata rather than redistributing it.
            manifest['images'][name]={'id':info['Id'],'ref':ref,'digests':info['RepoDigests'],
                'official_digest':next(x for x in info['RepoDigests'] if x.startswith('emby/embyserver@sha256:')),
                'size':info['Size'],'rootfs_visible_bytes':visible,'external':True,'config':info['Config'],'rootfs_layers':info['RootFS']['Layers'],
                'os':info['Os'],'architecture':info['Architecture'],'terms':'https://emby.media/terms.html'}
            continue
        archive='image-'+name+'-'+version+'.tar.gz'
        with gzip.open(DIST/archive,'wb',compresslevel=1) as output:
            proc=subprocess.Popen(['docker','save',ref],stdout=subprocess.PIPE)
            while True:
                part=proc.stdout.read(1048576)
                if not part:break
                output.write(part)
            if proc.wait()!=0:raise RuntimeError('image export failed')
        manifest['images'][name]={'id':info['Id'],'ref':ref,'digests':info.get('RepoDigests',[]),'size':info['Size'],'rootfs_visible_bytes':visible,'archive':archive}
    (DIST/'release.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    # Corresponding upstream sources for optional redistributed GPL/AGPL images.
    manifest['upstream_sources']={}
    for name,url in {
        'qBittorrent-release-5.1.4-source.tar.gz':'https://api.github.com/repos/qbittorrent/qBittorrent/tarball/release-5.1.4',
        'Caddy-v2.10.2-source.tar.gz':'https://api.github.com/repos/caddyserver/caddy/tarball/v2.10.2',
    }.items():
        with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'jianwei-lite-source'}),timeout=60) as response,(DIST/name).open('wb') as out:
            while part:=response.read(1048576):out.write(part)
        manifest['upstream_sources'][name]=url
    (DIST/'release.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    paths=run(['git','ls-files','-z'],capture_output=True).stdout.decode().split('\0')
    with tarfile.open(DIST/manifest['source'],'w:gz') as tar:
        for name in paths:
            if not name:continue
            if name.startswith(('.deployment-private/','runtime/','.venv/','.git/')):raise ValueError('private path in tracked source')
            tar.add(ROOT/name,arcname=name,recursive=False)
        tar.add(DIST/'release.json',arcname='release.json')
    checksums()
    print('RELEASE_IMAGES',json.dumps({k:{'bytes':v['size'],'id':v['id']} for k,v in manifest['images'].items()}))

if __name__=='__main__':main()
