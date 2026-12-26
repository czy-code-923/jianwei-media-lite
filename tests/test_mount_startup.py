from contextlib import contextmanager

import pytest

from orchestrator import adapters, cloud


def bundled_drive(monkeypatch, **override):
    cfg = {'managed_cloud': True, 'url': 'http://openlist:5244', 'root': '/drive', **override}
    monkeypatch.setattr(adapters, 'endpoint', lambda url, *_: url)
    monkeypatch.setattr(adapters, 'unseal', lambda _: {})
    return adapters.OpenList({'config': cfg, 'secret': ''})


@pytest.mark.parametrize('status', [401, 403])
def test_restoring_driver_does_not_send_reads_or_hide_later_denials(monkeypatch, status):
    monkeypatch.setattr(cloud, '_restore_until', 0)
    calls = []
    def reply(self, method, path, **kwargs):
        calls.append(path)
        return {'code': status}
    monkeypatch.setattr(adapters.OpenList, 'json', reply)
    native = bundled_drive(monkeypatch)
    cloud.begin_restore()
    for read in (native.stat, native.list):
        with pytest.raises(adapters.Deferred, match='恢复挂载'):
            read('/drive/file')
    assert not calls
    for drive in (bundled_drive(monkeypatch, managed_cloud=False),
                  bundled_drive(monkeypatch, url='https://external.example')):
        with pytest.raises(adapters.UpstreamError) as err:
            drive.stat('/drive/file')
        assert err.value.status == status and err.value.permanent
    assert len(calls) == 2
    monkeypatch.setattr(cloud, '_restore_until', cloud.time.monotonic() - 1)
    with pytest.raises(adapters.UpstreamError) as err:
        native.stat('/drive/file')
    assert err.value.status == status and err.value.permanent


def test_only_confirmed_restore_opens_gate(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(cloud, '_restore_until', 0)
    monkeypatch.setattr(cloud.db, 'setting', lambda k: k == 'openlist_admin')
    locked = True
    @contextmanager
    def connection():
        yield SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchone=lambda: {'ok': not locked}))
    monkeypatch.setattr(cloud.db, 'tx', connection)
    class Control:
        creds = {'token': 'fixture'}
        broken = True
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def storages(self):return []
        def call(self, method, path, **kwargs):
            assert path == 'setting/save'
            if self.broken:raise adapters.UpstreamError('unavailable')
    monkeypatch.setattr(cloud, 'Control', Control)
    native = bundled_drive(monkeypatch)
    cloud.begin_restore()
    cloud.reconcile()
    assert cloud.waiting_for_mount(native.cfg)
    locked = False
    with pytest.raises(adapters.UpstreamError):
        cloud.reconcile()
    assert cloud.waiting_for_mount(native.cfg)
    Control.broken = False
    cloud.reconcile()
    assert not cloud.waiting_for_mount(native.cfg)
