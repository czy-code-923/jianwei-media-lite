from uuid import uuid4

import pytest
from fastapi import FastAPI,HTTPException,Request
from fastapi.testclient import TestClient

from orchestrator import playback_entrances as entrances,playback_lines,playback_regions


def test_external_addresses_are_https_and_probe_stays_on_same_host():
    origin,path=entrances.external_url('https://EDGE.example:8443/stream/emby/line/home/')
    assert origin=='https://edge.example:8443'
    assert entrances.default_probe(path)=='/stream/emby/line/home/route-status'
    assert entrances.default_probe('/stream')=='/stream/emby/route-status'
    for address in ('http://edge.example','https://a@edge.example','https://edge.example?token=x',
                    'https://edge.example/%2f/x','https://edge.example/../x','https://127.0.0.1','https://router.local'):
        with pytest.raises(HTTPException):entrances.external_url(address)


def test_domain_audience_applies_to_every_suffix_and_hidden_entries_cannot_be_probed(monkeypatch):
    routing={'domain':{'enabled':True,'playback':'main.example','playback_aliases':[{'host':'secondary.example','line':'home'}]},
             'playback_lines':[{'key':'home','name':'家庭直连','enabled':True},{'key':'test','name':'停用测试','enabled':False}]}
    cfg={'domains':{'secondary.example':{'mode':'allow','members':['lite:alice']}},'external':[
        {'id':'external:'+str(uuid4()),'name':'远端反代','url':'https://remote.example/watch','probe_path':'/custom-status',
         'visibility':{'mode':'exclude','members':['lite:alice']}}]}
    records=entrances.entries(cfg,routing)
    monkeypatch.setattr(entrances,'entries',lambda:records)
    def admin(request:Request):
        if request.headers.get('x-role')!='admin':raise HTTPException(401)
    def member(request):
        user=request.headers.get('x-user')
        if not user:raise HTTPException(401)
        return {'username':user,'owner_key':user}
    monkeypatch.setattr(entrances.standalone,'member',member)
    app=FastAPI();entrances.install(app,admin)
    with TestClient(app) as client:
        path='/api/lite/playback-entrances'
        assert client.get(path).status_code==401
        admin_items=client.get(path,headers={'x-role':'admin'}).json()['items']
        assert len(admin_items)==5 and all('visibility' in row for row in admin_items)
        alice=client.get(path,headers={'x-user':'Alice'}).json()['items']
        assert {x['url'] for x in alice}=={'https://main.example','https://main.example/emby/line/home',
                                         'https://secondary.example','https://secondary.example/emby/line/home'}
        bob=client.get(path,headers={'x-user':'Bob'}).json()['items']
        assert {x['url'] for x in bob}=={'https://main.example','https://main.example/emby/line/home','https://remote.example/watch'}
        assert all('visibility' not in row and 'probe' not in row for row in bob)
        assert client.get('/playback-check/line:secondary.example:home',headers={'x-user':'Bob'}).status_code==404
        result=client.get('/playback-check/'+cfg['external'][0]['id'],headers={'x-user':'Bob'})
        assert result.status_code==200 and 'https://remote.example/custom-status' in result.text
        assert "connect-src https://remote.example;" in result.headers['content-security-policy']
    assert not entrances.audience({'mode':'admin','members':[]},'lite:bob')


def test_rule_visibility_can_override_domain_per_address_and_restore_inheritance(monkeypatch):
    routing={'domain':{'enabled':True,'playback':'main.example','playback_aliases':[{'host':'secondary.example','line':'home'}]},
             'playback_lines':[{'key':'home','name':'家庭直连','enabled':True},{'key':'relay','name':'代理','enabled':True}]}
    cfg={'domains':{'secondary.example':{'mode':'admin','members':[]}},'external':[],'lines':{}}
    load_entries=entrances.entries
    monkeypatch.setattr(entrances,'entries',lambda:load_entries(cfg,routing))
    monkeypatch.setattr(entrances,'edit',lambda update:update(cfg))
    monkeypatch.setattr(entrances.standalone,'member',lambda request:{'username':request.headers['x-user'],'owner_key':request.headers['x-user']})

    def admin(request:Request):
        if request.headers.get('x-role')!='admin':raise HTTPException(401)

    app=FastAPI();entrances.install(app,admin)
    with TestClient(app) as client:
        path='/api/playback/entrances/line/secondary.example/home'
        check='/playback-check/line:secondary.example:home'
        admin_headers={'x-role':'admin'}
        permission={'mode':'allow','members':['lite:alice']}
        assert client.put(path,headers={'x-user':'Alice'},json=permission).status_code==401
        assert client.put(path.replace('/home','/relay'),headers=admin_headers,json=permission).status_code==404
        assert client.put(path,headers=admin_headers,json=permission).status_code==200
        for user in ('Alice','Bob'):
            headers={'x-user':user}
            items=client.get('/api/lite/playback-entrances',headers=headers).json()['items']
            local={x['id'] for x in items}
            base={'host:main.example','line:main.example:home','line:main.example:relay'}
            assert local==(base|{'line:secondary.example:home'} if user=='Alice' else base)
            assert client.get(check,headers=headers).status_code==(200 if user=='Alice' else 404)
        assert client.put(path,headers=admin_headers|{'content-type':'application/json'},content='null').status_code==200
        assert client.get(check,headers={'x-user':'Alice'}).status_code==404
        row=next(x for x in entrances.entries() if x['id']=='line:secondary.example:home')
        assert row['inherits_visibility'] is True and not cfg['lines']


def test_only_configured_origin_reads_public_route_status(monkeypatch):
    monkeypatch.setenv('JW_ORIGINS','https://console.example')
    monkeypatch.setattr(playback_lines,'match',lambda *args:({'key':'home','mode':'direct'},'route-status','/emby/line/home/'))
    monkeypatch.setattr(playback_regions,'identify',lambda ip:'四川')
    app=FastAPI();playback_regions.install(app,lambda:None)
    with TestClient(app) as client:
        path='/emby/line/home/route-status'
        response=client.get(path,headers={'Origin':'https://console.example'})
        assert response.json()['regional_mode']=='direct'
        assert response.headers['access-control-allow-origin']=='https://console.example'
        assert 'access-control-allow-credentials' not in response.headers
        assert response.headers['vary']=='Origin' and 'no-store' in response.headers['cache-control']
        assert 'access-control-allow-origin' not in client.get(path,headers={'Origin':'https://unknown.example'}).headers


def test_legacy_single_and_explicit_multi_account_settings():
    a,b=uuid4(),uuid4()
    assert playback_lines.allowed_accounts({'connector_id':str(a)})==(a,)
    assert playback_lines.allowed_accounts({'connector_id':str(a),'connector_ids':[str(b),str(a),str(b)]})==(b,a)
    assert playback_lines.allowed_accounts({'connector_ids':[]})==()
