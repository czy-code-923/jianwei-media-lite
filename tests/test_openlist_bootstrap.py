from contextlib import contextmanager

from orchestrator import standalone


def test_managed_openlist_token_survives_bootstrap(monkeypatch):
    settings = {'openlist_admin': {'password': 'previous'}}

    class Connection:
        def execute(self, schema):
            pass

    @contextmanager
    def transaction():
        yield Connection()

    monkeypatch.setattr(standalone.db, 'tx', transaction)
    monkeypatch.setattr(standalone.db, 'setting', settings.get)
    monkeypatch.setattr(standalone.db, 'save_setting', settings.__setitem__)
    monkeypatch.setattr(standalone, 'seal', lambda value: value)
    monkeypatch.setattr(standalone, 'unseal', lambda value: value or {})
    monkeypatch.setenv('JW_CLOUD_ENABLED', '1')
    monkeypatch.setenv('JW_OPENLIST_PASSWORD', 'first')

    standalone.bootstrap()
    created = settings['openlist_admin']['token']
    assert len(created) >= 40
    assert settings['openlist_admin']['password'] == 'first'

    monkeypatch.setenv('JW_OPENLIST_PASSWORD', 'changed')
    standalone.bootstrap()
    assert settings['openlist_admin'] == {'password': 'changed', 'token': created}

    monkeypatch.setenv('JW_CLOUD_ENABLED', '0')
    standalone.bootstrap()
    assert settings['openlist_admin']['token'] == created
