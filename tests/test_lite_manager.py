import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import pytest

pytest.importorskip('fcntl')
spec=importlib.util.spec_from_file_location('lite_manager',Path(__file__).parents[1]/'scripts/manager.py')
manager=importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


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


def test_root_rejects_symlink_and_filesystem_root(tmp_path):
    with pytest.raises(ValueError):manager.Manager('/')
    (tmp_path/'link').symlink_to(tmp_path)
    with pytest.raises(ValueError):manager.Manager(tmp_path/'link')
