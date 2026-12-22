from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from orchestrator import admin_password_sync as sync, api, db, standalone
from orchestrator.security import password_hash
from test_workflow import isolated

OLD = 'existing-admin-fixture'
NEW = 'changed-admin-fixture'


class Native:
    def __init__(self):
        self.connector_id = str(uuid4())
        self.server = 'isolated-server'
        self.binding = {'connector':self.connector_id,'server':self.server,'user':'native-primary'}
        self.password = OLD
        self.mutations = 0
        self.playing = False
        self.unconfirmed = False

    def login(self, password):
        if self.unconfirmed and self.mutations and password==NEW:
            self.unconfirmed = False
            raise sync.unavailable()
        return (self.binding,'temporary-token') if password==self.password else None

    def ensure_idle(self, conn, binding):
        if self.playing:
            raise sync.HTTPException(409,'target administrator active')

    def request(self, method, path, *, token, json):
        assert (method,path,token)==('POST','/Users/native-primary/Password','temporary-token')
        assert json=={'CurrentPw':OLD,'NewPw':NEW}
        self.mutations += 1
        self.password = json['NewPw']
        return httpx.Response(204)


@pytest.fixture
def admin_fixture(monkeypatch):
    native = Native()

    @contextmanager
    def connect():
        yield native

    monkeypatch.setattr(sync,'native_admin',connect)
    standalone.bootstrap()
    db.save_setting('admin_hash',password_hash(OLD))
    client=TestClient(api.app,headers={'X-JW-Intent':'admin'})
    assert client.post('/api/lite/login',json={'username':'admin','password':OLD}).status_code==200
    return client,native


def test_sync_is_opt_in_and_keeps_other_sessions(admin_fixture):
    client,native=admin_fixture
    assert not client.get('/api/security').json()['emby_password_sync']['enabled']
    assert client.put('/api/security/emby-admin-sync',json={'enabled':True,'password':'wrong'}).status_code==403
    native.password='independent-emby-password'
    assert client.put('/api/security/emby-admin-sync',json={'enabled':True,'password':OLD}).status_code==409
    native.password=OLD
    assert client.put('/api/security/emby-admin-sync',json={'enabled':True,'password':OLD}).status_code==200
    family=TestClient(api.app,headers={'X-JW-Intent':'admin'})
    assert client.put('/api/lite/users',json={'username':'family','password':'family-fixture-password'}).status_code==200
    assert family.post('/api/lite/login',json={'username':'family','password':'family-fixture-password'}).status_code==200
    with db.tx() as c:
        c.execute('INSERT INTO sessions(token_hash,username,expires_at) VALUES(%s,%s,now()+interval \'1 hour\')',
                  ('other-admin-token','another-admin'))
    body={'username':'admin','password':OLD,'new_password':NEW}
    native.playing=True
    assert client.put('/api/security/account',json=body).status_code==409
    assert native.mutations==0
    native.playing=False
    assert client.put('/api/security/account',json=body).json()['emby_password_synced']
    assert native.password==NEW and native.mutations==1
    assert client.get('/api/security').status_code==401
    assert client.post('/api/lite/login',json={'username':'admin','password':NEW}).status_code==200
    with db.tx() as c:
        assert c.execute("SELECT 1 FROM sessions WHERE token_hash='other-admin-token'").fetchone()
    assert family.get('/api/lite/me').json()['username']=='family'


def test_interrupted_sync_resumes_without_sending_password_change_twice(admin_fixture):
    client,native=admin_fixture
    assert client.put('/api/security/emby-admin-sync',json={'enabled':True,'password':OLD}).status_code==200
    native.unconfirmed=True
    change={'username':'admin','password':OLD,'new_password':NEW}
    assert client.put('/api/security/account',json=change).status_code==503
    state=db.setting(sync.SETTING)
    assert 'pending' in state and NEW not in repr(state)
    assert client.get('/api/security').json()['emby_password_sync']['pending']
    assert client.put('/api/security/account',json=change|{'new_password':'unrelated-new-password'}).status_code==409
    assert client.put('/api/security/account',json=change).json()['emby_password_synced']
    assert native.mutations==1 and 'pending' not in db.setting(sync.SETTING)
