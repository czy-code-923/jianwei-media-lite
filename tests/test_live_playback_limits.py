"""Real PostgreSQL slot admission. Mock only the external media providers."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from orchestrator import adapters, api, db, gateway, lite_emby, play_capacity, stream_proxy
from test_automation import resource
from test_sources_and_retention import source
from test_workflow import IDENT, isolated


def usage():
    with db.tx() as c:
        return c.execute("""SELECT delivery,state,expires_at>now() AS live
            FROM playback_leases ORDER BY viewer""").fetchall()


def device(key):
    return {'device_key':key*64,'device_name':key}


def drive(monkeypatch,limit=1):
    cloud=source('openlist',root='/drive',delivery_mode='auto',redirect_compatible=True,
                 stream_proxy_enabled=True,play_max_concurrent=6,playback_limit=limit)
    resource('/drive/movie.mkv',IDENT,cloud,'a'*40,mapped=True)
    class Cloud:
        def __init__(self,*args):pass
        def link(self,*args,**kwargs):
            return adapters.VerifiedMediaURL('https://cdn.example.test/movie.mkv')
        def proxy_link(self,*args,**kwargs):
            return {'url':'https://fixture.example/p/movie.mkv','headers':{},'host':'fixture.example'}
    monkeypatch.setattr(gateway,'OpenList',Cloud)
    return cloud


def test_public_routes_share_one_drive_slot_and_stop_immediately(monkeypatch):
    client=TestClient(api.app)
    emby=source('emby',url='http://emby:8096')
    drive(monkeypatch)
    db.save_setting('playback_lines',[{'key':key,'enabled':True,'mode':mode} for key,mode in
                    [('direct','direct'),('relay','proxy'),('both','auto')]])
    uid=str(uuid.uuid4())
    for key in ('one','two'):
        lite_emby.remember_session(emby,json.dumps({'User':{'Id':uid},'AccessToken':key,'SessionInfo':{'DeviceId':key}}))
    async def native(request):
        if request.url.path=='/Users/'+uid:
            return httpx.Response(200,json={'Id':uid,'Policy':{'SimultaneousStreamLimit':3}})
        if request.url.path=='/Users/'+uid+'/Items/native':
            return httpx.Response(200,json={'Id':'native','MediaSources':[{'Id':'version'}]})
        if request.url.path.startswith('/Sessions/'):return httpx.Response(204)
        raise AssertionError(request.url.path)
    def upstream(request):
        return httpx.Response(206,headers={'Content-Range':'bytes 3-3/100'},stream=httpx.ByteStream(b'd'))
    async_client=httpx.AsyncClient
    sync_client=httpx.Client
    monkeypatch.setattr(httpx,'AsyncClient',lambda **k:async_client(transport=httpx.MockTransport(native)))
    monkeypatch.setattr(httpx,'Client',lambda **k:sync_client(transport=httpx.MockTransport(upstream)))
    monkeypatch.setattr(stream_proxy,'endpoint',lambda *a,**k:a[0])

    def play(line,who,method='GET'):
        return client.request(method,f'/emby/line/{line}/Videos/native/stream?MediaSourceId=version',
                       headers={'X-Emby-Token':who,'Range':'bytes=3-3'},follow_redirects=False)
    def event(path,who):
        response=client.post('/emby/Sessions/'+path,headers={'X-Emby-Token':who},json={'ItemId':'native'})
        assert response.status_code==204

    assert play('direct','one','HEAD').status_code==200 and not usage()
    assert play('direct','one').status_code==302
    assert usage()==[{'delivery':'direct','state':'reserved','live':True}]
    assert play('relay','two').status_code==429
    assert play('both','two').status_code==429
    event('Playing/Progress','one')
    event('Playing/Progress','one')
    assert play('relay','one').content==b'd'
    assert play('relay','one').headers['X-JW-Range-Cache']=='hit'
    assert usage()==[{'delivery':'proxy','state':'playing','live':True}]
    assert play('direct','two').status_code==429
    assert client.post('/emby/line/relay/Sessions/Playing/Stopped?ItemId=native',
                       headers={'X-Emby-Token':'one'}).status_code==204
    assert not usage()
    assert play('relay','two').status_code==206
    event('Logout','two')
    assert not usage()
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM emby_active_devices').fetchone()
        assert not c.execute('SELECT 1 FROM proxy_transfers').fetchone()


def test_losing_final_device_race_and_busy_proxy_do_not_occupy_drive(monkeypatch):
    emby=source('emby')
    drive(monkeypatch,2)
    user={'Id':'user','Policy':{'SimultaneousStreamLimit':1}}
    barrier=Barrier(2)
    def play(key):
        admit=partial(lite_emby.active_device,emby,user,device(key),'native')
        admit(check=True)
        def synchronized(**values):
            barrier.wait(8)
            return admit(**values)
        try:
            gateway.choose('native','Player','client','emby:user:'+key*24,delivery=True,
                           route_mode='direct',admit_direct=synchronized)
            return 302
        except HTTPException as e:return e.status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(play,'ab'))==[302,429]
    with db.tx() as c:
        assert c.execute('SELECT count(*) AS n FROM emby_active_devices').fetchone()['n']==1
    def busy(ticket,alternate):raise HTTPException(429,'busy')
    with pytest.raises(HTTPException) as exc:
        gateway.choose('native','Player','client','another',delivery=True,route_mode='proxy',open_relay=busy)
    assert exc.value.status_code==429
    assert usage()==[{'delivery':'direct','state':'reserved','live':True}]


def test_transfer_renewal_and_late_events_cannot_revive_a_released_or_expired_lease(monkeypatch):
    emby=source('emby')
    cloud=drive(monkeypatch)
    viewer='emby:user:'+'a'*24
    admit=partial(lite_emby.active_device,emby,{'Id':'user'},device('a'),'native')
    def start():
        assert gateway.reserve(cloud,'native',viewer,'version')
        return admit(drive=(cloud,'version','proxy'))
    old=start()
    assert lite_emby.playback_event_item([('itemId','native')],b'{"ItemId":"other"}')==''
    with db.tx() as c:
        for table in ('emby_active_devices','playback_leases'):
            c.execute("UPDATE "+table+" SET expires_at=now()+interval '1 second'")
        assert play_capacity.renew_transfer(c,viewer,'native',cloud,*old)
        for table in ('emby_active_devices','playback_leases'):
            assert c.execute("SELECT 1 FROM "+table+" WHERE expires_at>now()+interval '170 seconds'").fetchone()
    admit(stop=True)
    with db.tx() as c:assert not play_capacity.renew_transfer(c,viewer,'native',cloud,*old)
    current=start()
    with db.tx() as c:
        assert not play_capacity.renew_transfer(c,viewer,'native',cloud,*old)
        c.execute("UPDATE playback_leases SET expires_at=now()-interval '1 second'")
        assert not play_capacity.renew_transfer(c,viewer,'native',cloud,*current)
    assert gateway.reserve(cloud,'native','other','version')
    admit(refresh=True)
    with db.tx() as c:assert play_capacity.usage(c,cloud)['playing']==1
    assert usage()[0]=={'delivery':'proxy','state':'reserved','live':False}


def test_alias_event_releases_both_limits_and_removal_stops_renewal(monkeypatch):
    emby=source('emby')
    cloud=drive(monkeypatch)
    user={'Id':'user'}
    session=device('a')
    viewer='emby:user:'+'a'*24
    assert gateway.reserve(cloud,'group',viewer,'version')
    lite_emby.active_device(emby,user,session,'group',drive=(cloud,'version','proxy'))
    lite_emby.active_device(emby,user,session,'native',refresh=True)
    assert usage()==[{'delivery':'proxy','state':'playing','live':True}]
    lite_emby.active_device(emby,user,session,'native',stop=True)
    with db.tx() as c:
        assert not c.execute('SELECT 1 FROM emby_active_devices').fetchone()
        assert not c.execute('SELECT 1 FROM playback_leases').fetchone()
    assert gateway.reserve(cloud,'group',viewer,'version')
    active=lite_emby.active_device(emby,user,session,'group',drive=(cloud,'version','proxy'))
    lite_emby.clear_user_sessions(emby,user['Id'])
    assert not usage()
    with db.tx() as c:assert not play_capacity.renew_transfer(c,viewer,'group',cloud,*active)


def test_lower_device_limit_allows_continuing_stream_only():
    emby=source('emby')
    user={'Id':'user','Policy':{'SimultaneousStreamLimit':2}}
    for key in 'ab':lite_emby.active_device(emby,user,device(key),'native')
    user['Policy']['SimultaneousStreamLimit']=1
    for key in 'ab':lite_emby.active_device(emby,user,device(key),'native')
    for key,item in [('a','other'),('c','native')]:
        with pytest.raises(HTTPException) as exc:
            lite_emby.active_device(emby,user,device(key),item,check=True)
        assert exc.value.status_code==429
