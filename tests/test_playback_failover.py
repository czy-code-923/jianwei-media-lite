import asyncio
import uuid

import httpx
import pytest
from psycopg.types.json import Jsonb

from orchestrator import cloud_links, db, gateway, stream_proxy
from orchestrator.adapters import VerifiedMediaURL
from orchestrator.play_deadline import SlowResolution, remaining
from orchestrator.security import unseal
from test_sources_and_retention import source
from test_workflow import isolated


VIEWER='a'*64


def copies(*, native=False):
    accounts=[]
    with db.tx() as conn:
        for name in ('primary','replica'):
            account=source('openlist')
            rid=uuid.uuid4()
            policy={'delivery_mode':'auto','redirect_compatible':True,'stream_proxy_enabled':True,
                    'weight':4 if name=='primary' else 1,'native_id_links':native}
            conn.execute('UPDATE connectors SET config=config||%s WHERE id=%s',(Jsonb(policy),account))
            conn.execute("""INSERT INTO resources(id,asset_key,connector_id,path,size,provider_hash,verified_at,emby_item_id,emby_source_id)
                VALUES(%s,'test-release',%s,%s,100,%s,now(),'77','version')""",(rid,account,'/drive/'+name+'.mkv','a'*40))
            accounts.append(uuid.UUID(account))
    return accounts


def test_slow_direct_uses_same_file_within_the_original_request(monkeypatch):
    first,second=copies()
    calls=[]

    class Cloud:
        def __init__(self,account):self.account=account['id']

        def link(self,path,ua,priority=False):
            calls.append(self.account)
            if self.account==first:
                assert remaining()<=2.5
                raise SlowResolution()
            return VerifiedMediaURL('https://fixture.example/replica',100,ua)

    monkeypatch.setattr(gateway,'OpenList',Cloud)
    first_answer=gateway.choose('77','Player','client',VIEWER,media_source_id='version',delivery=True,route_mode='direct')
    assert first_answer['mode']=='redirect' and first_answer['url'].endswith('/replica')
    assert calls==[first,second]
    assert gateway.choose('77','Player','client',VIEWER,media_source_id='version',delivery=True,route_mode='direct')['cache_hit']
    assert calls==[first,second]
    with db.tx() as conn:
        row=conn.execute('SELECT connector_id FROM playback_leases WHERE viewer=%s',(VIEWER,)).fetchone()
        assert row['connector_id']==second
        assert conn.execute('SELECT circuit_until FROM connectors WHERE id=%s',(first,)).fetchone()['circuit_until'] is None


def test_only_native_direct_keeps_time_for_range_after_account_queue(monkeypatch):
    from types import SimpleNamespace
    from orchestrator import play_deadline
    first,second=copies(native=True)
    with db.tx() as conn:conn.execute('UPDATE connectors SET enabled=false WHERE id=%s',(second,))
    elapsed=[0.]
    monkeypatch.setattr(play_deadline,'time',SimpleNamespace(monotonic=lambda:elapsed[0]))

    def prepared(resource,account,ua,*,priority,relay):
        assert account['id']==first and priority and not relay
        elapsed[0]+=4.25
        assert 1<remaining()<=1.75
        return VerifiedMediaURL('https://fixture.example/original',100,ua)

    monkeypatch.setattr(cloud_links,'prepared',prepared)
    monkeypatch.setattr(gateway,'OpenList',lambda account:pytest.fail('already signed source must not be fetched twice'))
    result=gateway.choose('77','Player','client',VIEWER,media_source_id='version',delivery=True,route_mode='direct')
    assert result['mode']=='redirect' and result['link_source']=='115-id'


def test_proxy_header_failure_fails_over_before_sending_any_bytes(monkeypatch):
    first,second=copies()
    calls=[]

    class Cloud:
        def __init__(self,account):self.account=account['id']

        def proxy_link(self,path,ua,priority=False):
            host='first.example' if self.account==first else 'second.example'
            return {'url':f'https://{host}/p/file','headers':{},'allow_private':False,'host':host}

    def origin(request):
        calls.append((request.url.host,request.headers['Range'],request.extensions['timeout']['read']))
        if request.url.host=='first.example':raise httpx.ReadTimeout('slow origin',request=request)
        return httpx.Response(206,headers={'Content-Range':'bytes 25-27/100'},stream=httpx.ByteStream(b'abc'))

    real=httpx.Client
    monkeypatch.setattr(gateway,'OpenList',Cloud)
    monkeypatch.setattr(stream_proxy,'endpoint',lambda url,*args:url)
    monkeypatch.setattr(httpx,'Client',lambda **kwargs:real(transport=httpx.MockTransport(origin),timeout=kwargs['timeout']))

    def open_relay(ticket,alternate):
        return stream_proxy.response(stream_proxy.Request(ticket=ticket,viewer=VIEWER,ua='Player',ip='client',range='bytes=25-27'),alternate=alternate)

    answer=gateway.choose('77','Player','client',VIEWER,media_source_id='version',delivery=True,route_mode='proxy',open_relay=open_relay)
    response=answer['response']
    try:
        assert unseal(answer['ticket'])['connector']==str(second)
        assert response.status_code==206 and response.headers['content-range']=='bytes 25-27/100'
        assert calls==[('first.example','bytes=25-27',3.5),('second.example','bytes=25-27',45)]
        with db.tx() as conn:
            assert conn.execute('SELECT count(*) AS n FROM proxy_transfers').fetchone()['n']==1
    finally:response.finish()


@pytest.mark.parametrize('source_id',['version',''])
def test_proxy_reconnect_after_partial_body_uses_verified_copy_for_the_same_viewer(monkeypatch,source_id):
    first,second=copies()

    class Cloud:
        def __init__(self,account):self.id=account['id']

        def proxy_link(self,path,ua,priority=False):
            host='first.example' if self.id==first else 'second.example'
            return {'url':f'https://{host}/p/file','headers':{},'allow_private':False,'host':host}

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'a'
            raise httpx.RemoteProtocolError('origin disconnected mid-response')

    def origin(request):
        broken=request.url.host=='first.example'
        return httpx.Response(206,headers={'Content-Range':'bytes 25-27/100' if broken else 'bytes 26-27/100'},
                              stream=BrokenStream() if broken else httpx.ByteStream(b'bc'))

    real=httpx.Client
    monkeypatch.setattr(gateway,'OpenList',Cloud)
    monkeypatch.setattr(stream_proxy,'endpoint',lambda url,*args:url)
    monkeypatch.setattr(httpx,'Client',lambda **kwargs:real(transport=httpx.MockTransport(origin),timeout=kwargs['timeout']))

    def play(viewer,span):
        def relay(ticket,alternate):
            body=stream_proxy.Request(ticket=ticket,viewer=viewer,ua='Player',ip='client',range=span)
            return stream_proxy.response(body,alternate=alternate)
        answer=gateway.choose('77','Player','client',viewer,media_source_id=source_id,delivery=True,route_mode='proxy',open_relay=relay)
        return unseal(answer['ticket'])['connector'],answer['response']

    async def read(response,payload):
        async for chunk in response.body_iterator:payload.extend(chunk)

    account,broken=play(VIEWER,'bytes=25-27')
    assert account==str(first)
    prefix=bytearray()
    try:
        with pytest.raises(httpx.RemoteProtocolError):asyncio.run(read(broken,prefix))
        assert prefix==b'a'
    finally:broken.finish()
    account,resumed=play(VIEWER,'bytes=26-27')
    assert account==str(second)
    try:
        asyncio.run(read(resumed,prefix))
        assert prefix==b'abc'
    finally:resumed.finish()
    account,other=play('c'*64,'bytes=25-27')
    try:assert account==str(first)
    finally:other.finish()


def test_native_proxy_uses_server_only_url_and_verifies_exact_range(monkeypatch):
    copies(native=True)
    calls=[]

    def prepared(resource,account,ua, *, relay,priority):
        assert relay and priority
        return 'https://cdn.example/file?private=token'

    def origin(request):
        calls.append(request.url.host)
        assert 'Authorization' not in request.headers and request.headers['Range']=='bytes=25-27'
        return httpx.Response(206,headers={'Content-Range':'bytes 25-27/100'},stream=httpx.ByteStream(b'abc'))

    real=httpx.Client
    monkeypatch.setattr(cloud_links,'prepared',prepared)
    monkeypatch.setattr(stream_proxy,'endpoint',lambda url,*args:url)
    monkeypatch.setattr(httpx,'Client',lambda **kwargs:real(transport=httpx.MockTransport(origin),timeout=kwargs['timeout']))
    answer=gateway.choose('77','Player','client',VIEWER,media_source_id='version',delivery=True,route_mode='proxy')
    assert answer['mode']=='proxy' and 'cdn.example' not in str(answer)
    body=stream_proxy.Request(ticket=answer['ticket'],viewer=VIEWER,ua='Player',ip='client',range='bytes=25-27')
    response=stream_proxy.response(body)
    try:assert response.headers['X-JW-Relay-Origin']=='115-id' and calls==['cdn.example']
    finally:response.finish()
