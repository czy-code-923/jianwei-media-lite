"""Disposable PostgreSQL with an in-process Emby API double, no provider credentials."""
import copy
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI,Header,HTTPException
from fastapi.testclient import TestClient
from orchestrator import config,db,libraries,library_routes,lite_emby,request_dispatch,scan_schedule,workflow
from orchestrator.adapters import Deferred
from test_automation import resource,row
from test_sources_and_retention import source
from test_workflow import IDENT,isolated


def native(lid,name,root):
    return {'Name':name,'ItemId':lid,'Guid':str(uuid.uuid4()),'CollectionType':'movies','Locations':[root]}


class EmbyDouble:
    def __init__(self):
        self.folders=[native('1','电影','/media/jianwei/catalog/chinese_movies')]
        self.users=[{'Id':'admin','Name':'管理员','Policy':{'IsAdministrator':True,'EnableAllFolders':True}},
                    {'Id':'alice','Name':'小林','Policy':{'EnableAllFolders':True,'SimultaneousStreamLimit':3}},
                    {'Id':'bob','Name':'小陈','Policy':{'EnableAllFolders':False,'EnabledFolders':[]}}]
        self.items=[];self.writes=[];self.ignore_policy=False

    def api(self,method,path,**kwargs):
        body=kwargs.get('json',{})
        if method=='POST':self.writes.append((path,body))
        if path=='/Library/VirtualFolders' and method=='POST':
            assert not body['RefreshLibrary'] and not body['LibraryOptions']['EnableRealtimeMonitor']
            item=native(str(len(self.folders)+1),body['Name'],body['Paths'][0])
            item['CollectionType']=body['CollectionType']
            self.folders.append(item)
            return
        if path=='/Library/VirtualFolders/Delete':
            self.folders[:]=[x for x in self.folders if x['ItemId']!=body['Id']]
            return
        if path=='/Library/VirtualFolders/Paths':
            next(x for x in self.folders if x['ItemId']==body['Id'])['Locations'].append(body['Path'])
            return
        if path.startswith('/Users/') and path.endswith('/Policy'):
            user=next(u for u in self.users if u['Id']==path.split('/')[2])
            assert not user['Policy'].get('IsAdministrator')
            if not self.ignore_policy:user['Policy']=body
            return
        if path=='/Library/VirtualFolders':result=self.folders
        elif path=='/Library/VirtualFolders/Query':
            first=kwargs['params']['StartIndex']
            result={'Items':self.folders[first:first+1],'TotalRecordCount':len(self.folders)}
        elif path=='/Users':result=self.users
        elif path=='/Items':result={'Items':self.items,'TotalRecordCount':len(self.items)}
        else:raise AssertionError((method,path,kwargs))
        return SimpleNamespace(json=lambda:copy.deepcopy(result))


@pytest.fixture
def admin_client(monkeypatch):
    emby=EmbyDouble()
    source('emby')
    libraries.record_catalog(emby.folders)
    monkeypatch.setattr(lite_emby,'HouseholdEmby',lambda row:emby)
    app=FastAPI()
    def admin(x_role:str=Header(default='')):
        if x_role!='admin':raise HTTPException(403)
    for module in (lite_emby,libraries,library_routes,request_dispatch):module.install(app,admin)
    with TestClient(app,headers={'x-role':'admin'}) as client:yield client,emby


def test_new_private_library_verifies_whole_policy_and_stays_off_other_drives(admin_client):
    client,emby=admin_client
    body={'name':'家庭旅行','kind':'movies','dedicated':True,'user_ids':['bob'],'cover':False}
    assert client.post('/api/libraries/custom',json=body,headers={'x-role':'member'}).status_code==403
    assert client.post('/api/libraries/custom',json=body|{'user_ids':['on']}).status_code==409
    assert not emby.writes
    result=client.post('/api/libraries/custom',json=body)
    assert result.status_code==200,result.text
    lib=result.json()['library']
    assert lib['paths'][0].startswith('/media/jianwei/private/')
    assert (config.ROOT/'library/private'/lib['paths'][0].split('/')[-1]).is_dir()
    assert emby.users[1]['Policy']=={'EnableAllFolders':False,'SimultaneousStreamLimit':3,'EnabledFolders':[emby.folders[0]['Guid']]}
    assert emby.users[2]['Policy']['EnabledFolders']==[emby.folders[1]['Guid']]
    assert db.setting('emby-image-acl:alice')
    assert client.post('/api/libraries/custom',json=body).status_code==409
    assert client.put('/api/libraries/bindings',json={'category':'chinese_movies','library_id':lib['id']}).status_code==409
    for root in ('/A','/B'):
        assert lib['id'] not in libraries.cloud_folders({'id':root,'config':{'root':root}},db.setting('library_catalog_live'))
    assert client.get('/api/libraries').json()['emby'][1]['dedicated']
    assert client.get('/api/lite/emby/users').json()['items'][2]['libraries']==[lib['id']]


def test_policy_write_without_readback_keeps_private_library_paused(admin_client):
    client,emby=admin_client
    emby.ignore_policy=True
    result=client.post('/api/libraries/custom',json={'name':'旅行','kind':'tvshows','dedicated':True,'cover':False})
    assert result.status_code==409 and '暂停' in result.text
    assert db.setting('paused_library_ids')==['2']
    with pytest.raises(Deferred):library_routes.target(IDENT|{'library_id':'2'})
    assert client.put('/api/lite/emby/libraries/2/viewers',json={'user_ids':[]}).status_code==409


def test_only_confirmed_empty_custom_library_can_be_removed(admin_client):
    client,emby=admin_client
    emby.folders.clear()
    db.save_setting('library_catalog_live',[])
    lib=client.post('/api/libraries/custom',json={'name':'空库','kind':'mixed','cover':False}).json()['library']
    endpoint='/api/libraries/'+lib['id']+'/remove-empty'
    remove=lambda:client.post(endpoint,json={'name':lib['name']})
    assert client.post(endpoint,json={'name':'另一库'}).status_code==409
    emby.users[2]['Policy']['EnabledFolders']=[emby.folders[0]['Guid'].replace('-','').upper()]
    assert '单独授权' in remove().text
    emby.users[2]['Policy']['EnabledFolders']=[]
    emby.items=[{'Type':'Movie','Path':'/physical/other.mkv'}]
    assert '存在条目' in remove().text
    emby.items.clear()
    directory=config.ROOT/'library/custom'/lib['paths'][0].split('/')[-1]
    media=directory/'kept.strm';media.touch()
    assert remove().status_code==409 and media.exists()
    media.unlink()
    db.save_setting('library_bindings',{'documentary':lib['id']})
    assert '仍有入库绑定' in remove().text
    db.save_setting('library_bindings',{})
    db.save_setting('paused_library_ids',[lib['id']])
    assert remove().status_code==200
    assert directory.is_dir() and not db.setting('paused_library_ids') and not db.setting('library_catalog_live')
    assert [p for p,_ in emby.writes if 'Delete' in p]==['/Library/VirtualFolders/Delete']


def test_duplicate_mount_paths_are_independent_and_a_stale_editor_cannot_drop_a_rule(admin_client):
    client,emby=admin_client
    endpoint='/api/libraries/folder-routes'
    a,b=source('openlist',root='/A'),source('openlist',root='/B')
    rules=[{'account_id':cid,'path':'/旅行','library_id':'1'} for cid in (a,b)]
    assert client.put(endpoint,json={'items':[rules[0]|{'path':'/'}]}).status_code==400
    assert client.put(endpoint,json={'items':[rules[0],rules[0]|{'path':'/A/旅行/'}]}).status_code==400
    assert client.put(endpoint,json={'items':rules}).status_code==200
    state=client.get(endpoint).json()
    assert [x['path'] for x in state['items']]==['/A/旅行','/B/旅行']
    accounts={str(x['id']):x for x in db.connectors('openlist')}
    assert scan_schedule.media_roots(accounts[a])==['/A/旅行']
    files=[dict(path=rule['path']+'/Movie.mkv',connector_id=rule['account_id']) for rule in state['items']]
    for f in files:f['id']=str(resource(f['path'],IDENT,f['connector_id']))
    job=workflow.create_job('旅行',IDENT,context={'files':files})
    library_routes.apply_job(job)
    for entry,rule in zip(files,state['items']):
        ident=row(entry['id'])['identity']
        assert ident['library_route_id']==rule['id']
        assert libraries.cloud_directory(accounts[entry['connector_id']],ident,{},'Movie')==rule['path']+'/Movie'
    with pytest.raises(Deferred):libraries.cloud_directory(accounts[b],job['identity'],{},'Movie')
    state['items'][1]['enabled']=False
    assert client.put(endpoint,json={'items':state['items'],'revision':state['revision']}).status_code==200
    assert client.put(endpoint,json={'items':[],'revision':state['revision']}).status_code==409
    assert not scan_schedule.media_roots(accounts[b])
    with pytest.raises(Deferred):library_routes.apply_job(job)
    updated=client.get(endpoint).json()
    assert client.put(endpoint,json={'items':[],'revision':updated['revision']}).status_code==200
    with pytest.raises(Deferred):library_routes.target(job['identity'])


def test_ssd_overlap_rejected_before_any_emby_mutation(admin_client):
    client,emby=admin_client
    emby.folders.append(native('2','独立','/media/jianwei'))
    assert client.post('/api/libraries/1/ssd-directory',json={}).status_code==409
    assert client.put('/api/libraries/bindings',json={'category':'chinese_movies','library_id':'1'}).status_code==409
    assert client.post('/api/libraries/custom',json={'name':'独立2','kind':'movies'}).status_code==409
    assert not emby.writes
    emby.folders[1]['Locations']=['/external/independent']
    assert client.post('/api/libraries/2/ssd-directory',json={}).status_code==200
    assert client.post('/api/libraries/2/ssd-directory',json={}).status_code==200
    assert len(emby.writes)==1
    assert client.put('/api/libraries/bindings',json={'category':'chinese_movies','library_id':'2'}).status_code==200
    assert libraries.binding(IDENT|{'category':'chinese_movies'})['paths']==['/media/jianwei/dedicated/2']


def test_request_drive_ids_roundtrip_and_respect_write_limits(admin_client):
    client,_=admin_client
    a,b=source('openlist',root='/A'),source('openlist',root='/B')
    readonly=source('openlist',root='/C',read_only=True)
    endpoint='/api/tracking/dispatch'
    assert client.put(endpoint,json={'storage_accounts':['on']}).status_code==422
    assert client.put(endpoint,json={'storage_accounts':[readonly]}).status_code==400
    result=client.put(endpoint,json={'storage_accounts':[a,b],'storage_mode':'cloud_direct'})
    assert result.status_code==200,result.text
    assert client.get(endpoint).json()['storage_accounts']==[a,b]
