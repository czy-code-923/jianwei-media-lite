import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import pytest
import subprocess
import shutil
from types import SimpleNamespace

pytest.importorskip('fcntl')
spec=importlib.util.spec_from_file_location('lite_manager',Path(__file__).parents[1]/'scripts/manager.py')
manager=importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


def test_recovery_waits_for_repeated_failures_and_leaves_other_services_alone(tmp_path,monkeypatch):
    instance=manager.Manager(tmp_path)
    instance.runtime.mkdir()
    lite,database,emby='a'*64,'b'*64,'c'*64
    rows=(f'{lite} lite {{"Status":"running","Health":{{"Status":"unhealthy"}}}}\n'
          f'{database} database {{"Status":"running","Health":{{"Status":"healthy"}}}}\n'
          f'{emby} emby {{"Status":"running","Error":""}}\n')
    monkeypatch.setattr(instance,'compose',lambda *args,**kwargs:SimpleNamespace(stdout=f'{lite}\n{database}\n{emby}'))
    monkeypatch.setattr(manager,'run',lambda *args,**kwargs:SimpleNamespace(stdout=rows))
    monkeypatch.setattr(manager,'local_service_ok',lambda *_:True)
    commands=[]
    monkeypatch.setattr(manager.subprocess,'run',lambda args,**kwargs:commands.append(args) or SimpleNamespace(returncode=0,stdout='running\n'))
    state=tmp_path/'health.json'
    assert instance.recover(state)['restarted']==[]
    assert instance.recover(state)['restarted']==[]
    assert instance.recover(state)['restarted']==['lite']
    assert instance.recover(state)['restarted']==[]
    assert commands==[['docker','inspect','--format','{{.State.Status}}',lite],['docker','restart','--time','10',lite]]


@pytest.mark.parametrize('kind',['traversal','symlink','hardlink'])
def test_archive_never_escapes_or_installs_links(tmp_path,kind):
    archive=tmp_path/'source.tgz'
    with tarfile.open(archive,'w:gz') as tar:
        item=tarfile.TarInfo('../escaped' if kind=='traversal' else 'link')
        if kind=='symlink':item.type=tarfile.SYMTYPE;item.linkname='../escaped'
        elif kind=='hardlink':item.type=tarfile.LNKTYPE;item.linkname='../escaped'
        else:item.size=4
        tar.addfile(item,io.BytesIO(b'data') if item.isfile() else None)
    with pytest.raises(ValueError):manager.unpack(archive,tmp_path/'target')
    assert not (tmp_path/'escaped').exists()


def test_local_asset_corruption_is_rejected_before_install(tmp_path):
    source=tmp_path/'source.tgz';source.write_bytes(b'good source')
    manifest={'repository':'czy-code-923/jianwei-media-lite','version':'0.1.0','source':'source.tgz','images':{}}
    path=tmp_path/'release.json';path.write_text(json.dumps(manifest))
    (tmp_path/'SHA256SUMS').write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+p.name+'\n' for p in (source,path)))
    assert manager.verify_assets(tmp_path)['version']=='0.1.0'
    source.write_bytes(b'tampered')
    with pytest.raises(ValueError,match='校验失败'):manager.verify_assets(tmp_path)


@pytest.mark.parametrize('domain',['x.example.com\nrespond 200','https://example.com','localhost','127.0.0.1','../example.com'])
def test_domain_config_is_not_a_caddy_or_shell_injection(tmp_path,domain):
    m=manager.Manager(tmp_path/'instance')
    with pytest.raises(ValueError):m.domain(domain,'test@example.com')


def test_backup_mac_detects_corruption(tmp_path):
    path=tmp_path/'encrypted';path.write_bytes(b'ciphertext')
    tag=manager.backup_mac(path,b'key')
    path.write_bytes(b'ciphertexu')
    assert manager.backup_mac(path,b'key')!=tag


def test_backup_and_restore_keep_deduplicated_artwork_paths(tmp_path):
    runtime = tmp_path / 'runtime'
    source = runtime / 'data/metadata/_images/old.jpg'
    main = runtime / 'data/library/film/poster.jpg'
    alias = runtime / 'data/metadata/title/poster.jpg'
    for file in (source, main, alias):
        file.parent.mkdir(parents=True)
    source.write_bytes(b'unchanged artwork')
    main.hardlink_to(source)
    alias.hardlink_to(source)
    discarded = main.with_name('a.mp4')
    discarded.hardlink_to(source)
    archive = tmp_path / 'backup.tgz'
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(runtime / 'data', arcname='data', filter=manager.backup_filter(runtime, {'.mp4'}))
    with tarfile.open(archive) as tar:
        assert 'data/metadata/_images/old.jpg' not in tar.getnames()
        assert 'data/library/film/a.mp4' not in tar.getnames()
        assert tar.getmember('data/library/film/poster.jpg').isfile()
        assert tar.getmember('data/metadata/title/poster.jpg').linkname == 'data/library/film/poster.jpg'
    with pytest.raises(ValueError):
        manager.unpack(archive, tmp_path / 'install')
    unpacked = tmp_path / 'snapshot'
    manager.unpack(archive, unpacked, backup=True)
    stale_alias = tmp_path / 'stale.jpg'
    main.unlink()
    alias.unlink()
    main.write_bytes(b'stale movie poster')
    alias.hardlink_to(main)
    stale_alias.hardlink_to(main)
    manager.restore_backup_data(unpacked / 'data', runtime / 'data')
    assert main.read_bytes() == alias.read_bytes() == b'unchanged artwork'
    assert stale_alias.read_bytes() == b'stale movie poster'
    assert main.samefile(alias) and not stale_alias.samefile(main)


def test_compact_backup_keeps_core_library_sidecars_and_omits_art(tmp_path):
    runtime=tmp_path/'runtime'
    files=('data/library/title/title.strm','data/library/title/title.nfo','data/library/title/title.zh.srt',
           'data/metadata/title/metadata.json','data/library/title/title-poster.jpg','emby/metadata/title/art.png')
    for name in files:
        path=runtime/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixture')
    archive=tmp_path/'test.tgz'
    with tarfile.open(archive,'w:gz') as tar:
        keep=manager.backup_filter(runtime,set(),include_artwork=False)
        tar.add(runtime/'data',arcname='data',filter=keep);tar.add(runtime/'emby',arcname='emby',filter=keep)
    with tarfile.open(archive) as tar:
        assert all(name in tar.getnames() for name in files[:4])
        assert all(name not in tar.getnames() for name in files[4:])


@pytest.mark.skipif(not shutil.which('openssl'), reason='encrypted backup uses OpenSSL')
def test_database_backup_excludes_media_files_and_requires_original_disk(tmp_path,monkeypatch):
    m=manager.Manager(tmp_path/'instance')
    m.runtime.mkdir(parents=True)
    (m.root/'current').mkdir()
    (m.root/'current/VERSION').write_text('0.1.69')
    fixtures={'data/master.key':'key', 'data/library/title/title.strm':'STRM',
              'data/library/title/title.nfo':'NFO', 'data/library/title/title.srt':'subtitle',
              'data/metadata/title/metadata.json':'metadata','data/library/title/poster.jpg':'poster',
              'emby/data/library.db':'native state','qbittorrent/BT_backup/item.torrent':'torrent',
              'instance.env':'fixture=1', 'version.json':'{"version":"0.1.69"}'}
    for name,value in fixtures.items():
        path=m.runtime/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(value)
    monkeypatch.setattr(manager.shutil,'disk_usage',lambda _:SimpleNamespace(free=20*2**30))
    assert m.set_backup_policy(False)['scope']=='core'
    assert m.set_backup_policy(scope='database')['scope']=='database'
    calls=[]
    def compose(*args,**kwargs):
        calls.append(args)
        if 'psql' in args:return subprocess.CompletedProcess(args,0,stdout='8192')
        if 'pg_dump' in args:kwargs['stdout'].write(b'postgres fixture')
        elif 'pg_restore' in args:assert kwargs['stdin'].read()==b'postgres fixture'
        return subprocess.CompletedProcess(args,0,stdout='database\nlite')
    monkeypatch.setattr(m,'compose',compose)
    result=m.backup()
    assert result['scope']=='database' and not any(call[0] in ('stop','up','ps') for call in calls)
    archive=Path(result['path'])
    def archive_tar(result):
        encrypted=tmp_path/'encrypted'
        encrypted.write_bytes(Path(result['path']).read_bytes()[:-32])
        output=subprocess.check_output(['openssl','enc','-d','-aes-256-cbc','-pbkdf2','-iter','250000',
            '-pass','file:'+result['key'],'-in',str(encrypted)])
        return tarfile.open(fileobj=io.BytesIO(output))
    with archive_tar(result) as tar:
        assert set(tar.getnames())=={'database.dump','backup-scope.json','data/master.key',
            'instance.env','version.json','backup-policy.json'}
        assert json.load(tar.extractfile('backup-scope.json'))['scope']=='database'
    native=m.runtime/'emby/data/library.db'
    native.unlink()
    with pytest.raises(ValueError,match='Emby 数据盘'):
        m.restore(archive,restart=False)
    assert not any(call[0]=='stop' for call in calls)
    native.write_text('updated watch state')
    assert m.restore(archive,restart=False)['ok']
    assert native.read_text()=='updated watch state'
    assert (m.runtime/'data/library/title/title.srt').read_text()=='subtitle'
    for scope in ('core','full'):
        m.set_backup_policy(scope=scope)
        with archive_tar(m.backup()) as tar:
            entries=set(tar.getnames())
            assert {'instance.env','version.json','backup-policy.json','data/library/title/title.strm',
                    'emby/data/library.db'}.issubset(entries)
            assert ('data/library/title/poster.jpg' in entries)==(scope=='full')


def test_backup_archive_rejects_artwork_link_outside_allowed_paths(tmp_path):
    archive = tmp_path / 'backup.tgz'
    with tarfile.open(archive, 'w:gz') as tar:
        item = tarfile.TarInfo('instance.env')
        item.size = 4
        tar.addfile(item, io.BytesIO(b'data'))
        item = tarfile.TarInfo('data/metadata/poster.jpg')
        item.type = tarfile.LNKTYPE
        item.linkname = 'instance.env'
        tar.addfile(item)
    with pytest.raises(ValueError):
        manager.unpack(archive, tmp_path / 'target', backup=True)


def test_root_rejects_symlink_and_filesystem_root(tmp_path):
    with pytest.raises(ValueError):manager.Manager('/')
    (tmp_path/'link').symlink_to(tmp_path)
    with pytest.raises(ValueError):manager.Manager(tmp_path/'link')


@pytest.mark.parametrize('change',['layers','command'])
def test_external_emby_requires_the_fixed_layers_and_runtime_config(monkeypatch,change):
    image={'official_digest':'emby/embyserver@sha256:'+'1'*64,'ref':'emby/embyserver:4.10.3.0','os':'linux','architecture':'amd64','rootfs_layers':['sha256:known-layer'],'config':{'Cmd':['server'],'Env':['SAFE=1']}}
    info={'Id':'sha256:'+'2'*64,'Os':'linux','Architecture':'amd64','RootFS':{'Layers':['sha256:known-layer']},'Config':{'Cmd':['server'],'Env':['SAFE=1']}}
    monkeypatch.setattr(manager,'run',lambda *a,**k:subprocess.CompletedProcess(a,0,stdout=json.dumps([info])))
    assert manager.external_image(image)[0]==info['Id']
    if change=='layers':info['RootFS']['Layers']=['sha256:different-layer']
    else:info['Config']['Cmd']=['unexpected-program']
    with pytest.raises(ValueError,match='缺少经过核验'):manager.external_image(image)


def test_external_emby_never_silently_pulls_or_accepts_a_tag_alone(monkeypatch):
    image={'official_digest':'emby/embyserver@sha256:'+'1'*64,'ref':'emby/embyserver:4.10.3.0','os':'linux','architecture':'amd64','rootfs_layers':[],'config':{}}
    calls=[]
    def missing(args,**kwargs):
        calls.append(args)
        raise subprocess.CalledProcessError(1,args)
    monkeypatch.setattr(manager,'run',missing)
    with pytest.raises(ValueError):manager.external_image(image)
    assert all(x[:3]==['docker','image','inspect'] for x in calls)
