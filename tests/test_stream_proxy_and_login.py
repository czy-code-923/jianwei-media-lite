import uuid
import anyio,httpx,pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from starlette.requests import ClientDisconnect
from orchestrator import db,gateway,stream_proxy,api,cloud_login,cloud
from orchestrator.security import seal,unseal
from test_workflow import isolated
from test_sources_and_retention import source
from test_automation import resource

def test_relay_batches_small_reads_after_first_and_keeps_partial_tail(monkeypatch):
    monkeypatch.setattr(stream_proxy.time,'monotonic',lambda:0)
    piece=b'm'*4096
    consumed=[]
    def origin():
        for index in range(20):
            consumed.append(index)
            yield piece
    stream=stream_proxy.relay_chunks(origin())
    assert next(stream)==piece and consumed==[0]
    assert list(stream)==[piece*16,piece*3]
    consumed.clear()
    stream=stream_proxy.relay_chunks(origin(),128*1024)
    assert next(stream)==piece and consumed==[0]
    assert list(stream)==[piece*19]

    def interrupted():
        yield b'first'
        yield b'tail'
        raise httpx.ReadError('connection interrupted')
    stream=stream_proxy.relay_chunks(interrupted())
    assert next(stream)==b'first'
    assert next(stream)==b'tail'
    with pytest.raises(httpx.ReadError):next(stream)

def setup_proxy(monkeypatch):
    cid=source('openlist');db.save_setting('gateway_secret',seal({'token':'s'*40}))
    with db.tx() as c:c.execute('UPDATE connectors SET config=%s WHERE id=%s',(Jsonb({'root':'/drive','stream_proxy_enabled':True,'play_max_concurrent':2,'play_max_starts':20,'provider_capabilities':{'only_proxy':True}}),cid))
    rid=resource('/drive/film.mp4',{'source':'tmdb','media_type':'movie','media_id':123},cid,mapped=True)
    class Cloud:
        def __init__(self,*a):pass
        def proxy_link(self,*a,**k):return {'url':'https://fixture.example/p/film.mp4?sign=private','headers':{'Authorization':'private-credential'},'host':'fixture.example','allow_private':False}
    monkeypatch.setattr(gateway,'OpenList',Cloud);monkeypatch.setattr(stream_proxy,'endpoint',lambda *a,**k:a[0])
    return cid,rid

def test_proxy_range_head_binding_revocation_and_secret_isolation(monkeypatch):
    cid,rid=setup_proxy(monkeypatch);calls=[];real=httpx.Client
    def upstream(r):
        calls.append(r)
        return httpx.Response(206,headers={'Content-Length':'1','Content-Range':'bytes 3-3/10','Content-Type':'video/mp4','Set-Cookie':'must-not-leak'},stream=httpx.ByteStream(b'' if r.method=='HEAD' else b'd'))
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **k:real(transport=httpx.MockTransport(upstream)))
    headers={'X-JW-Resolver':'s'*40};body={'emby_item_id':'native','viewer':'a'*64,'ua':'Player','ip':'1.2.3.4','media_source_id':'version'}
    with TestClient(gateway.app) as client:
        metadata=client.post('/internal/resolve',json=body|{'method':'HEAD'},headers=headers).json()
        assert metadata=={'mode':'metadata','size':100,'content_type':'video/mp4'} and not calls
        with db.tx() as c:
            assert c.execute('SELECT count(*) AS n FROM playback_leases').fetchone()['n']==0
        data=client.post('/internal/resolve',json=body,headers=headers).json()
        assert data['mode']=='proxy' and 'url' not in data and 'private' not in str(data)
        p={'ticket':data['ticket'],'viewer':body['viewer'],'ua':body['ua'],'ip':body['ip'],'range':'bytes=3-3'}
        assert client.post('/internal/proxy',json=p).status_code==403
        assert client.post('/internal/proxy',json=p|{'viewer':'b'*64},headers=headers).status_code==403
        response=client.post('/internal/proxy',json=p,headers=headers)
        assert response.status_code==206 and response.content==b'd' and response.headers['content-range']=='bytes 3-3/10'
        assert 'set-cookie' not in response.headers and 'private-credential' not in str(response.headers)
        assert calls[-1].headers['Authorization']=='private-credential' and calls[-1].headers['Range']=='bytes=3-3'
        response=client.post('/internal/proxy',json=p|{'method':'HEAD'},headers=headers)
        assert response.status_code==206 and not response.content and response.headers['X-JW-Source-Length']=='1'
        assert client.post('/internal/proxy',json=p|{'range':'bytes=0-1,5-9'},headers=headers).status_code==416
        with db.tx() as c:
            assert c.execute('SELECT count(*) AS n FROM proxy_transfers').fetchone()['n']==0
            c.execute("UPDATE connectors SET config=config||'{\"stream_proxy_enabled\":false}' WHERE id=%s",(cid,))
        assert client.post('/internal/proxy',json=p,headers=headers).status_code==409
        assert client.post('/internal/resolve',json=body,headers=headers).status_code==409

def test_proxy_capacity_and_mapping_change_are_enforced(monkeypatch):
    cid,rid=setup_proxy(monkeypatch)
    data=gateway.choose('native','Player','ip','a'*64,media_source_id='version',delivery=True)
    body=stream_proxy.Request(ticket=data['ticket'],viewer='a'*64,ua='Player',ip='ip')
    with db.tx() as c:
        for _ in range(2):c.execute("INSERT INTO proxy_transfers(id,connector_id,viewer,expires_at) VALUES(%s,%s,'x',now()+interval '1 minute')",(uuid.uuid4(),cid))
    with pytest.raises(Exception) as e:stream_proxy.response(body)
    assert e.value.status_code==429
    with db.tx() as c:c.execute('DELETE FROM proxy_transfers');c.execute('UPDATE resources SET mapping_version=mapping_version+1 WHERE id=%s',(rid,))
    with pytest.raises(Exception) as e:stream_proxy.response(body)
    assert e.value.status_code==409


def test_proxy_transfer_is_released_when_client_disconnects_before_body(monkeypatch):
    cid,_=setup_proxy(monkeypatch)
    original_client=httpx.Client
    upstream=httpx.Response(206, headers={'Content-Range':'bytes 0-0/10'}, stream=httpx.ByteStream(b'd'))
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **k:original_client(transport=httpx.MockTransport(lambda request:upstream)))
    viewer='a'*64
    ticket=gateway.choose('native','Player','ip',viewer,media_source_id='version',delivery=True)['ticket']
    relay=stream_proxy.response(stream_proxy.Request(ticket=ticket,viewer=viewer,ua='Player',ip='ip',range='bytes=0-0'))
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM proxy_transfers WHERE connector_id=%s',(cid,)).fetchone()['n']==1

    async def receive():
        await anyio.sleep_forever()

    async def disconnect(_message):
        raise OSError('client disconnected before headers')

    with pytest.raises(ClientDisconnect):
        anyio.run(relay,{'type':'http','asgi':{'spec_version':'2.4'}},receive,disconnect)
    assert upstream.is_closed
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM proxy_transfers WHERE connector_id=%s',(cid,)).fetchone()['n']==0


def test_range_seek_waits_for_same_player_to_close_without_overbooking(monkeypatch):
    cid,_=setup_proxy(monkeypatch)
    original_client=httpx.Client
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **k:original_client(transport=httpx.MockTransport(
        lambda req:httpx.Response(206,headers={'Content-Range':'bytes 3-3/10'},stream=httpx.ByteStream(b'd')))))
    viewer='a'*64
    ticket=gateway.choose('native','Player','ip',viewer,media_source_id='version',delivery=True)['ticket']
    old=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO proxy_transfers(id,connector_id,viewer,expires_at) VALUES(%s,%s,%s,now()+interval '1 minute')",(old,cid,viewer))

    def close_after_seek_started(_delay):
        with db.tx() as c:
            assert c.execute('SELECT id FROM proxy_transfers').fetchone()['id']==old
            c.execute('DELETE FROM proxy_transfers WHERE id=%s',(old,))

    monkeypatch.setattr(stream_proxy.time,'sleep',close_after_seek_started)
    body=stream_proxy.Request(ticket=ticket,viewer=viewer,ua='Player',ip='ip',range='bytes=3-3')
    response=stream_proxy.response(body)
    assert response.status_code==206
    response.finish()


def test_relay_account_and_global_limits_take_effect_on_new_connections(monkeypatch):
    cid,rid=setup_proxy(monkeypatch)
    ticket={'resource':str(rid),'connector':str(cid),'system_probe':True,'mapping_version':0}
    with db.tx() as c:
        row=c.execute('SELECT mapping_version FROM resources WHERE id=%s',(rid,)).fetchone()
        ticket['mapping_version']=row['mapping_version']
        c.execute("""UPDATE connectors SET config=config||'{"relay_max_transfers":12}' WHERE id=%s""",(cid,))
    probe=type('Probe',(),{'viewer':'a','range':''})()
    leases=[uuid.uuid4() for _ in range(12)]
    for lease in leases:
        assert stream_proxy.try_transfer(probe,ticket,lease,24)[0]
    assert not stream_proxy.try_transfer(probe,ticket,uuid.uuid4(),24)[0]
    with db.tx() as c:
        c.execute("""UPDATE connectors SET config=config||'{"relay_max_transfers":24}' WHERE id=%s""",(cid,))
    assert not stream_proxy.try_transfer(probe,ticket,uuid.uuid4(),12)[0]
    assert stream_proxy.try_transfer(probe,ticket,uuid.uuid4(),13)[0]


def test_relay_reuses_verified_small_range_and_checks_mapping_first(monkeypatch):
    cid,rid=setup_proxy(monkeypatch)
    real=httpx.Client
    calls=[]
    with db.tx() as c:c.execute("UPDATE resources SET provider_hash='media-fingerprint' WHERE id=%s",(rid,))
    def upstream(request):
        calls.append(request)
        return httpx.Response(206,headers={'Content-Range':'bytes 0-1/100'},stream=httpx.ByteStream(b'ab'))
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **k:real(transport=httpx.MockTransport(upstream)))
    viewer='a'*64
    ticket=gateway.choose('native','Player','ip',viewer,media_source_id='version',delivery=True)['ticket']
    auth={'X-JW-Resolver':'s'*40}
    payload={'ticket':ticket,'viewer':viewer,'ua':'Player','ip':'ip','range':'bytes=0-1'}
    with TestClient(gateway.app) as client:
        assert client.post('/internal/proxy',json=payload,headers=auth).content==b'ab'
        cached=client.post('/internal/proxy',json=payload,headers=auth)
        assert cached.content==b'ab' and cached.headers['x-jw-range-cache']=='hit'
        assert len(calls)==1
        with db.tx() as c:c.execute('UPDATE resources SET mapping_version=mapping_version+1 WHERE id=%s',(rid,))
        assert client.post('/internal/proxy',json=payload,headers=auth).status_code==409


def test_relay_reuses_prefix_of_open_ended_seek_without_another_provider_request(monkeypatch):
    cid,rid=setup_proxy(monkeypatch)
    real=httpx.Client
    calls=[]
    file_size=1024*1024
    start=128
    content=b'x'*(file_size-start)
    with db.tx() as c:
        c.execute("UPDATE resources SET provider_hash='media-fingerprint',size=%s WHERE id=%s",(file_size,rid))
    def upstream(request):
        calls.append(request)
        return httpx.Response(206,headers={'Content-Range':f'bytes {start}-{file_size-1}/{file_size}',
            'Content-Length':str(len(content))},stream=httpx.ByteStream(content))
    monkeypatch.setattr(stream_proxy.httpx,'Client',lambda **k:real(transport=httpx.MockTransport(upstream)))
    viewer='a'*64
    ticket=gateway.choose('native','Player','ip',viewer,media_source_id='version',delivery=True)['ticket']
    auth={'X-JW-Resolver':'s'*40}
    payload={'ticket':ticket,'viewer':viewer,'ua':'Player','ip':'ip','range':f'bytes={start}-'}
    with TestClient(gateway.app) as client:
        assert client.post('/internal/proxy',json=payload,headers=auth).content==content
        cached=client.post('/internal/proxy',json=payload|{'range':f'bytes={start+1}-{start+2}'},headers=auth)
        assert cached.status_code==206 and cached.content==b'xx' and cached.headers['x-jw-range-cache']=='hit'
        assert cached.headers['content-range']==f'bytes {start+1}-{start+2}/{file_size}'
        assert len(calls)==1

def test_cookie_guide_never_reads_existing_credentials_and_preserves_driver(monkeypatch):
    cid=source('openlist');saved=[]
    with db.tx() as c:c.execute('UPDATE connectors SET config=%s WHERE id=%s',(Jsonb({'root':'/quark','managed_cloud':True,'driver':'Quark','read_only':False}),cid))
    class Control:
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def drivers(self):return {'Quark':{'additional':[{'name':'cookie','required':True},{'name':'root_folder_id'}]}}
        def storages(self):return [{'mount_path':'/quark','addition':'{"cookie":"private-never-return"}','status':'work'}]
    monkeypatch.setattr(cloud,'Control',Control);monkeypatch.setattr(cloud,'save',lambda body:saved.append(body) or {'ok':True})
    api.app.dependency_overrides[api.admin]=lambda:None
    try:
        with TestClient(api.app) as client:
            h={'X-JW-Intent':'admin'};g=client.get('/api/cloud/accounts/'+cid+'/authorization').json()
            assert g['login_url']=='https://pan.quark.cn/' and not g['read_only'] and [f['name'] for f in g['fields']]==['cookie']
            assert client.post('/api/cloud/accounts/'+cid+'/credentials',json={'addition':{'cookie':'test-secret'}},headers=h).status_code==200
            assert saved[0]['driver']=='Quark' and saved[0]['mount_path']=='/quark' and saved[0]['addition']['cookie']=='test-secret'
            assert client.post('/api/cloud/accounts/'+cid+'/credentials',json={'addition':{'root_folder_id':'0'}},headers=h).status_code==400
    finally:api.app.dependency_overrides.clear()

def test_proxy_switch_updates_native_storage_and_keeps_credentials(monkeypatch):
    cid=source('openlist');calls=[]
    with db.tx() as c:c.execute('UPDATE connectors SET config=%s WHERE id=%s',(Jsonb({'managed_cloud':True,'root':'/quark','provider_capabilities':{}}),cid))
    storage={'id':1,'mount_path':'/quark','driver':'Quark','addition':'{"cookie":"private"}','web_proxy':False,'proxy_range':True,'status':'work'}
    class Control:
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def storages(self):return [storage]
        def call(self,*a,**k):calls.append(k['json']);storage.update(k['json'])
    monkeypatch.setattr(cloud,'Control',Control)
    cloud.sync_stream_proxy(cid,True)
    assert storage['web_proxy'] and storage['addition']=='{"cookie":"private"}' and storage['proxy_range']
    cloud.sync_stream_proxy(cid,False)
    assert not storage['web_proxy'] and 'status' not in calls[0]
def test_relay_range_cache_reuses_verified_subrange():
    from orchestrator import playback_ranges
    total=1048576
    proof=('fixture-relay-range',1,'a'*40,total)
    data=b'abcdefgh'
    playback_ranges.store((*proof,4,11),data,{'content-range':f'bytes 4-11/{total}',
                           'content-length':'8','content-type':'video/x-matroska'},4096,30)
    payload,headers=playback_ranges.get((*proof,6,9),4096)
    assert payload==b'cdef' and headers['content-range']==f'bytes 6-9/{total}' and headers['content-length']=='4'
    assert playback_ranges.get((*proof,3,10),4096) is None
    assert playback_ranges.get((proof[0],2,*proof[2:],6,9),4096) is None
    playback_ranges.get(None,0)
