import uuid
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb
from orchestrator import db,config,path_repair as repair,libraries,workflow,reconcile
from orchestrator.adapters import Deferred,UpstreamError,CloudObjectMissing,account_slot
from orchestrator.task_priority import operation
from test_workflow import isolated
from test_automation import resource,row
from test_sources_and_retention import source

IDENT={'source':'tmdb','media_id':223911,'media_type':'tv','season':1,'episode':169}
SHA='a'*40


def fixture(tmp_path,driver='115 Cloud'):
    cid=uuid.UUID(source('openlist',root='/drive',driver=driver))
    mapping=config.ROOT/'library/tv/Series/Season 01/Series.S01E169.strm'
    mapping.parent.mkdir(parents=True);mapping.write_text('internal source')
    rid=resource('/drive/old/Series.S01E169.mkv',IDENT,cid,SHA,mapped=True,labels={'library_path':str(mapping)})
    with db.tx() as c:c.execute('UPDATE resources SET available=false,missing_since=now() WHERE id=%s',(rid,))
    repair.enqueue(row(rid))
    with db.tx() as c:task=c.execute('SELECT * FROM resource_repairs').fetchone()
    account=next(x for x in db.connectors('openlist') if x['id']==cid)
    return rid,task,account,mapping


@pytest.mark.parametrize('mode',['direct','proxy'])
def test_failed_old_path_repairs_then_retries_same_play_request(tmp_path,monkeypatch,mode):
    from orchestrator import gateway,feeds
    from orchestrator.adapters import VerifiedMediaURL
    rid,_,account,mapping=fixture(tmp_path)
    old=row(rid)['path'];new='/drive/new/Series.S01E169.mkv';calls=[]
    with db.tx() as c:
        c.execute("UPDATE resources SET available=true,missing_since=NULL WHERE id=%s",(rid,))
        c.execute("DELETE FROM resource_repairs WHERE resource_id=%s",(rid,))
        c.execute('UPDATE connectors SET config=config||%s WHERE id=%s',
          (Jsonb({'delivery_mode':'auto','redirect_compatible':True,'stream_proxy_enabled':True}),account['id']))

    class Drive:
        def __init__(self,*a):pass
        def link(self,path,ua,priority=False):
            calls.append(path)
            if path==old:raise CloudObjectMissing()
            return VerifiedMediaURL('https://media.example/recovered',100,ua)
        def proxy_link(self,path,ua,priority=False):
            calls.append(path)
            if path==old:raise CloudObjectMissing()
            return {'url':'https://media.example/p/recovered','headers':{}}

    class Provider:
        addition={'root_folder_id':'0'}
        def __init__(self,*args,priority=False):assert priority
        def request(self,method,path,**kwargs):
            if path=='/files/search':
                assert kwargs['params']['search_value']=='Series.S01E169.mkv'
                return {'count':1,'data':[{'fid':'12','cid':'22','n':'Series.S01E169.mkv','s':100,'sha':SHA}]}
            return {'path':[{'cid':'0','name':'root'},{'cid':'22','name':'new'}]}

    monkeypatch.setattr(gateway,'OpenList',Drive)
    monkeypatch.setattr(feeds,'Share115',Provider)
    answer=gateway.choose('native','Player','1.2.3.4','a'*64,media_source_id='version',delivery=True,route_mode=mode)
    assert answer['mode']==('redirect' if mode=='direct' else 'proxy')
    result=row(rid)
    assert calls==[old,new] and result['path']==new and result['available']
    assert result['emby_item_id']=='native' and mapping.read_text()=='internal source'


def test_scanning_missing_nested_directory_only_queues_owned_resource_checks(tmp_path):
    rid,_,account,mapping=fixture(tmp_path)
    with db.tx() as c:
        c.execute("UPDATE resources SET available=true,missing_since=NULL WHERE id=%s",(rid,))
        c.execute('DELETE FROM resource_repairs WHERE resource_id=%s',(rid,))
    sibling=resource('/drive/older/Series.S01E168.mkv',IDENT,account['id'],SHA,mapped=True)
    with db.tx() as c:
        reconcile.missing_directory(c,account['id'],'/drive/old')
        tasks=c.execute('SELECT resource_id FROM resource_repairs').fetchall()
    assert [task['resource_id'] for task in tasks]==[rid]
    assert row(rid)['available'] and row(sibling)['available'] and mapping.exists()


def test_native_id_playback_still_checks_moved_path_without_waiting_for_scan(tmp_path,monkeypatch):
    from orchestrator import background_budget
    rid,_,_,mapping=fixture(tmp_path)
    with db.tx() as c:
        c.execute("UPDATE resources SET available=true,missing_since=NULL,provider_file_id='12' WHERE id=%s",(rid,))
        c.execute('DELETE FROM resource_repairs WHERE resource_id=%s',(rid,))
    target='/drive/new/Series.S01E169.mkv'
    def locate(task,resource,account):
        assert resource['id']==rid and task['context']['played_path_check']
        repair.checkpoint(task,candidate={'id':'12','size':100,'sha1':SHA,'is_dir':False})
        return target
    monkeypatch.setattr(repair,'locate_native',locate)
    monkeypatch.setattr(background_budget,'busy',lambda **kwargs:True)
    repair.check_played_path(row(rid))
    assert repair.one()
    assert row(rid)['path']==target and row(rid)['emby_item_id']=='native' and mapping.exists()
    repair.check_played_path(row(rid))
    assert not repair.one()


def test_physical_move_refuses_same_size_collision_and_preserves_native_binding(tmp_path,monkeypatch):
    from orchestrator import media_move
    rid,_,account,_=fixture(tmp_path)
    old=row(rid)['path']
    directory='/drive/new'
    target=directory+'/'+old.rsplit('/',1)[1]
    item={'size':row(rid)['size'],'id':'fixture-id','sha1':SHA}
    objects={old:item,target:item|{'sha1':'b'*40},directory:{'is_dir':True}}
    moves=[]
    class Cloud:
        def __init__(self,account):pass
        def stat(self,path):
            if path not in objects:raise CloudObjectMissing()
            return objects[path]
        def call(self,action,args):
            moves.append((action,args))
            objects[target]=objects.pop(old)
    monkeypatch.setattr(media_move,'OpenList',Cloud)
    with pytest.raises(UpstreamError,match='目标已存在'):media_move.move(rid,account,directory)
    assert not moves and row(rid)['path']==old
    objects.pop(target)
    original=row(rid)
    with db.tx() as c:
        c.execute("INSERT INTO link_cache VALUES('unrelated',%s,'fixture',now()+interval '1 minute',1)",(account['id'],))
    assert media_move.move(rid,account,directory)==target
    final=row(rid)
    assert final['mapping_version']==original['mapping_version']+1
    with db.tx() as c:
        assert c.execute("SELECT 1 FROM link_cache WHERE cache_key='unrelated'").fetchone()
    assert len(moves)==1 and final['path']==target and final['available']
    assert final['emby_item_id']==original['emby_item_id'] and final['emby_source_id']==original['emby_source_id']
    assert media_move.move(rid,account,directory)==target and len(moves)==1


def test_error_signals_are_coalesced_and_terminal_cooldown(tmp_path):
    rid,task,account,mapping=fixture(tmp_path)
    assert not repair.enqueue(row(rid))
    with db.tx() as c:c.execute("UPDATE resource_repairs SET state='missing'")
    assert not repair.enqueue(row(rid))
    with db.tx() as c:c.execute("UPDATE resource_repairs SET updated_at=now()-interval '6 minutes'")
    assert repair.enqueue(row(rid))
    with db.tx() as c:assert c.execute('SELECT count(*) AS n FROM resource_repairs').fetchone()['n']==1


def test_new_move_or_mapping_version_bypasses_old_negative_cooldown(tmp_path):
    rid,task,account,mapping=fixture(tmp_path)
    with db.tx() as c:
        c.execute("UPDATE resource_repairs SET state='completed'")
        c.execute("UPDATE resources SET path='/drive/moved-again.mkv',mapping_version=mapping_version+1 WHERE id=%s",(rid,))
    assert repair.enqueue(row(rid))
    with db.tx() as c:
        t=c.execute('SELECT * FROM resource_repairs').fetchone()
        assert t['context']['observed_path']=='/drive/moved-again.mkv' and not t['context'].get('candidate')


def test_native_search_is_one_page_and_fuzzy_same_name_is_not_proof(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    from orchestrator import feeds
    calls=[]
    class Native:
        addition={'root_folder_id':'0'}
        def __init__(self,*a):pass
        def request(self,*a,**kw):
            calls.append((a,kw));return {'count':1000,'data':[{'fid':'12','cid':'22','n':'Series.S01E169.mkv','s':100,'sha':'b'*40}]}
    monkeypatch.setattr(feeds,'Share115',Native)
    assert repair.locate_native(task,row(rid),account) is None
    assert len(calls)==1 and calls[0][1]['params']['limit']==20
    assert not task['context']['lookup_complete'] and mapping.exists()


def test_stable_id_looks_up_renamed_file_and_keeps_root_boundary(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    from orchestrator import feeds
    with db.tx() as c:c.execute("UPDATE resources SET provider_file_id='12' WHERE id=%s",(rid,))
    calls=[]
    class Native:
        addition={'root_folder_id':'0'}
        def __init__(self,*a):pass
        def request(self,method,path,**kw):
            calls.append(path)
            if path.endswith('get_info'):return {'data':[{'fid':'12','cid':'22','n':'Renamed.mkv','s':100,'sha':SHA}]}
            return {'path':[{'cid':'0','name':'root'},{'cid':'22','name':'new'}]}
    monkeypatch.setattr(feeds,'Share115',Native)
    assert repair.locate_native(task,row(rid),account)=='/drive/new/Renamed.mkv'
    assert calls==['/files/get_info','/files']
    with pytest.raises(UpstreamError):repair.native_path(account,{'path':[{'cid':'999','name':'outside'}]},'a.mkv','0')


def test_move_rebinds_exact_resource_without_rewriting_strm_or_native_identity(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    original=mapping.read_bytes();before=row(rid)
    task['context']={'candidate':{'id':'12','sha1':SHA},'target':'/drive/new/renamed.mkv'}
    monkeypatch.setattr(repair,'locate_native',lambda *a:'/drive/new/renamed.mkv')
    class Drive:
        def __init__(self,*a):pass
        def stat(self,p):return {'size':100,'sha1':SHA}
    monkeypatch.setattr(repair,'OpenList',Drive)
    monkeypatch.setattr(repair,'refresh_parent',lambda *a:None)
    assert repair.perform(task,before,account)=='completed'
    after=row(rid)
    assert after['path']=='/drive/new/renamed.mkv' and after['available'] and after['provider_file_id']=='12'
    assert after['emby_item_id']==before['emby_item_id'] and after['emby_source_id']==before['emby_source_id']
    assert mapping.read_bytes()==original


def missing_drive(monkeypatch,listing=None):
    class Drive:
        def __init__(self,*a):pass
        def stat(self,p):raise CloudObjectMissing()
    monkeypatch.setattr(repair,'OpenList',Drive)
    monkeypatch.setattr(repair,'locate_native',lambda *a:None)
    monkeypatch.setattr(repair,'refresh_parent',lambda *a:listing or {'total':0,'content':[]})


def test_115_missing_file_number_requires_search_and_fresh_directory_before_hiding(tmp_path,monkeypatch):
    from orchestrator import feeds
    rid,task,account,mapping=fixture(tmp_path)
    with db.tx() as c:c.execute("UPDATE resources SET provider_file_id='12' WHERE id=%s",(rid,))
    current=row(rid);calls=[]
    class Native:
        addition={'root_folder_id':'0'}
        def __init__(self,*args):pass
        def request(self,method,path,params):
            calls.append(path)
            if path=='/files/get_info':raise CloudObjectMissing()
            assert params['search_value']==Path(current['path']).name
            return {'data':[],'count':0}
    class Drive:
        def __init__(self,*args):pass
        def stat(self,path):raise AssertionError('a complete fresh listing proved absence')
    def fresh(task,drive,path):
        calls.append('list')
        assert mapping.is_file()
        return {'total':0,'content':[]}
    monkeypatch.setattr(feeds,'Share115',Native)
    monkeypatch.setattr(repair,'OpenList',Drive)
    monkeypatch.setattr(repair,'refresh_parent',fresh)
    monkeypatch.setattr(repair,'notify',lambda *_:None)
    assert repair.perform(task,current,account)=='missing'
    assert calls==['/files/get_info','/files/search','list']
    assert not row(rid)['available'] and not mapping.exists()


@pytest.mark.parametrize('still_present',[True,False])
def test_115_omitted_search_total_with_no_file_id_checks_exact_old_path(tmp_path,monkeypatch,still_present):
    from orchestrator import feeds
    rid,task,account,mapping=fixture(tmp_path)
    calls=[]

    class Native:
        addition={'root_folder_id':'0'}
        def __init__(self,*args):pass
        def request(self,method,path,params):
            calls.append(path)
            return {'data':[]}

    class Drive:
        def __init__(self,*args):pass
        def stat(self,path):
            calls.append('stat')
            if still_present:return {'size':100,'sha1':SHA}
            raise CloudObjectMissing()

    monkeypatch.setattr(feeds,'Share115',Native)
    monkeypatch.setattr(repair,'OpenList',Drive)
    monkeypatch.setattr(repair,'refresh_parent',lambda *_:{'total':1,'content':[{'name':'other-version.mkv'}]})
    monkeypatch.setattr(repair,'notify',lambda *_:None)
    if still_present:
        with pytest.raises(Deferred):repair.perform(task,row(rid),account)
        assert mapping.is_file() and not task['context'].get('absence')
    else:
        assert repair.perform(task,row(rid),account)=='missing'
        assert not mapping.exists() and not row(rid)['available']
    assert calls==['/files/search','stat']


def test_absent_file_is_reversibly_hidden_and_can_restore_same_strm(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path);data=mapping.read_bytes();notified=[]
    missing_drive(monkeypatch)
    monkeypatch.setattr(repair,'notify',lambda path,kind:notified.append(kind))
    assert repair.perform(task,row(rid),account)=='missing'
    saved=row(rid);assert not mapping.exists() and not saved['available'] and saved['emby_item_id']=='native'
    quarantine=__import__('pathlib').Path(saved['labels']['mapping_quarantine'])
    assert quarantine.read_bytes()==data and notified==['Deleted']
    repair.restore_mapping(saved)
    assert not mapping.exists() and quarantine.read_bytes()==data
    with db.tx() as c:reconcile.observed(c,account,saved['path'],{'size':100,'sha1':SHA})
    repair.restore_mapping(row(rid))
    assert mapping.read_bytes()==data and not quarantine.exists() and notified==['Deleted','Created']


@pytest.mark.parametrize('status',[401,403,409,429,500])
def test_upstream_errors_never_hide_or_move_mapping(tmp_path,monkeypatch,status):
    rid,task,account,mapping=fixture(tmp_path)
    def fail(*a):raise UpstreamError('upstream unavailable',status)
    monkeypatch.setattr(repair,'OpenList',lambda *a:None)
    monkeypatch.setattr(repair,'locate_native',fail)
    assert repair.one()
    assert mapping.exists()
    with db.tx() as c:
        t=c.execute('SELECT * FROM resource_repairs').fetchone()
        assert t['state']=='queued' and t['attempts']==1 and not t['context'].get('absence')


def test_partial_directory_snapshot_never_hides(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    missing_drive(monkeypatch,{'total':500,'content':[]})
    with pytest.raises(UpstreamError):repair.perform(task,row(rid),account)
    assert mapping.exists()


def test_confirmed_parent_removal_hides_only_owned_mapping(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    missing_drive(monkeypatch)
    def absent(*a):raise CloudObjectMissing()
    monkeypatch.setattr(repair,'refresh_parent',absent)
    monkeypatch.setattr(repair,'notify',lambda *a:None)
    assert repair.perform(task,row(rid),account)=='missing' and not mapping.exists()
    assert task['context']['parent_missing'] and task['context']['absence']


def test_fresh_absence_wins_over_stale_get_metadata(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    missing_drive(monkeypatch)
    class Stale:
        def __init__(self,*a):pass
        def stat(self,path):pytest.fail('fresh empty directory must not revive cached deleted file')
    monkeypatch.setattr(repair,'OpenList',Stale)
    monkeypatch.setattr(repair,'notify',lambda *a:None)
    assert repair.perform(task,row(rid),account)=='missing' and not mapping.exists()


def test_cross_mount_quarantine_and_restore_are_verified_copies(tmp_path,monkeypatch):
    from pathlib import Path
    import errno
    rid,task,account,mapping=fixture(tmp_path);original=mapping.read_bytes()
    actual=Path.replace
    def cross_device(self,target):
        if self==mapping or self.parent.name==str(rid):raise OSError(errno.EXDEV,'different filesystem')
        return actual(self,target)
    monkeypatch.setattr(Path,'replace',cross_device)
    missing_drive(monkeypatch);monkeypatch.setattr(repair,'notify',lambda *a:None)
    assert repair.perform(task,row(rid),account)=='missing' and not mapping.exists()
    with db.tx() as c:reconcile.observed(c,account,row(rid)['path'],{'size':100,'sha1':SHA})
    repair.restore_mapping(row(rid));assert mapping.read_bytes()==original


def test_openlist_null_content_is_empty_only_with_explicit_zero_total(tmp_path):
    rid,task,account,mapping=fixture(tmp_path)
    class Drive:
        row=account;secret={}
        def path(self,p):return p
        def call(self,*a):return {'content':None,'total':0}
    result=repair.refresh_parent(task,Drive(),'/drive/empty/file.mkv')
    assert result=={'content':[],'total':0}


@pytest.mark.parametrize('secondary',[False,True])
def test_deleted_episode_notifies_and_validates_known_ssd_season_only(tmp_path,monkeypatch,secondary):
    from orchestrator import adapters
    rid,task,account,mapping=fixture(tmp_path);source('emby');calls=[]
    remote='/media/jianwei/'+mapping.relative_to(config.ROOT/'library').as_posix()
    class Reply:
        def json(self):return {'Items':[{'Type':'Episode','Path':'other.strm' if secondary else remote,
                                          'MediaSources':[{'Path':remote}] if secondary else [],'SeasonId':'season'}]}
    class Native:
        def __init__(self,*a):pass
        def api(self,*a,**kw):calls.append((a,kw));return Reply()
    monkeypatch.setattr(adapters,'Emby',Native)
    repair.notify(mapping,'Deleted')
    assert calls[0][0]==('POST','/Library/Media/Updated')
    refresh=next(c for c in calls if c[0][1]=='/Items/season/Refresh')
    assert refresh[1]['params']['MetadataRefreshMode']=='ValidationOnly'
    assert refresh[1]['params']['ReplaceAllMetadata']=='false'
    assert not any(c[0][1]=='/Library/Refresh' for c in calls)
    assert row(rid)['labels']['mapping_parent_id']=='season'


def test_deleted_movie_validates_only_its_physical_folder(tmp_path,monkeypatch):
    from orchestrator import adapters,background_budget
    _,_,_,mapping=fixture(tmp_path);source('emby')
    remote='/media/jianwei/'+mapping.relative_to(config.ROOT/'library').as_posix()
    folder=str(Path(remote).parent)
    calls=[]
    class Reply:
        def __init__(self,items):self.items=items
        def json(self):return {'Items':self.items}
    class Native:
        def __init__(self,*args):pass
        def api(self,method,path,**kwargs):
            calls.append((method,path,kwargs))
            if method=='GET' and 'Ids' in kwargs['params']:
                return Reply([{'Type':'Movie','Path':remote,'ParentId':'collection'}])
            if method=='GET':
                return Reply([{'Type':'Folder','Path':folder,'Id':'physical'}])
            return Reply([])
    monkeypatch.setattr(adapters,'Emby',Native)
    monkeypatch.setattr(background_budget,'busy',lambda **kwargs:False)
    repair.notify(mapping,'Deleted')
    assert [(verb,path) for verb,path,_ in calls]==[('POST','/Library/Media/Updated'),('GET','/Items'),('GET','/Items'),('POST','/Items/physical/Refresh')]
    assert calls[2][2]['params']['Path']==folder
    assert calls[-1][2]['params']['Recursive']=='false' and calls[-1][2]['params']['MetadataRefreshMode']=='ValidationOnly'


def test_native_validation_retry_never_repeats_cloud_lookup(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path);task['context']['absence']=True
    monkeypatch.setattr(repair,'OpenList',lambda *a:pytest.fail('no repeated cloud lookup'))
    monkeypatch.setattr(repair,'notify',lambda *a:None)
    assert repair.perform(task,row(rid),account)=='missing'


def test_verified_equal_backup_keeps_shared_mapping(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    resource('/drive/backup/Series.mkv',IDENT,account['id'],SHA,mapped=True,labels={'library_path':str(mapping)})
    missing_drive(monkeypatch);monkeypatch.setattr(repair,'notify',lambda *a:pytest.fail('healthy shared mapping must stay'))
    assert repair.perform(task,row(rid),account)=='missing' and mapping.exists()


def test_deferred_repair_does_not_consume_attempts(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    def wait(*a):raise Deferred('playback priority',retry_after=15)
    monkeypatch.setattr(repair,'perform',wait)
    assert repair.one() and mapping.exists()
    with db.tx() as c:assert c.execute('SELECT attempts FROM resource_repairs').fetchone()['attempts']==0


def test_local_file_cannot_be_hidden_by_path_repair(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    real=mapping.with_suffix('.mp4');real.write_bytes(b'video')
    with db.tx() as c:c.execute('UPDATE resources SET labels=%s WHERE id=%s',(Jsonb({'library_path':str(real)}),rid))
    with pytest.raises(UpstreamError):repair.hide_mapping(task,row(rid))
    assert real.read_bytes()==b'video'


def test_live_manual_waiter_yields_background_but_never_playback(tmp_path):
    rid,task,account,mapping=fixture(tmp_path)
    with db.tx() as c:c.execute("INSERT INTO account_task_waiters VALUES(%s,%s,now()+interval '1 minute')",(uuid.uuid4(),account['id']))
    with pytest.raises(Deferred):
        with account_slot(account):pass
    with operation():
        with account_slot(account):pass
    with db.tx() as c:c.execute('UPDATE connectors SET next_allowed=now() WHERE id=%s',(account['id'],))
    with account_slot(account,'link'):pass
    with db.tx() as c:c.execute("INSERT INTO playback_demands(id,connector_id,expires_at) VALUES(%s,%s,now()+interval '1 minute')",(uuid.uuid4(),account['id']))
    with operation(),pytest.raises(Deferred):
        with account_slot(account):pass


def test_classified_share_reuses_verified_custom_series_and_season_folder(tmp_path,monkeypatch):
    cid=uuid.UUID(source('openlist',root='/drive'))
    resource('/drive/见微媒体库/国漫/仙逆 (2023) {tmdb-223911}/Season 1/Old.mkv',IDENT,cid,SHA,mapped=True)
    account=next(x for x in db.connectors('openlist') if x['id']==cid)
    assert libraries.cloud_directory(account,IDENT,{'_title':'仙逆','origin_country':['CN'],'genres':[16]},'Renegade Immortal')=='/drive/见微媒体库/国漫/仙逆 (2023) {tmdb-223911}/Season 1'
    assert libraries.cloud_directory(account,IDENT|{'season':2},{'_title':'仙逆','origin_country':['CN'],'genres':[16]},'仙逆').endswith('/仙逆 (2023) {tmdb-223911}/Season 02')


def test_unknown_show_defaults_to_its_category_without_cloud_scan(tmp_path):
    cid=uuid.UUID(source('openlist',root='/drive'));account=next(x for x in db.connectors('openlist') if x['id']==cid)
    assert libraries.cloud_directory(account,IDENT,{'origin_country':['CN'],'genres':[16]},'仙逆')=='/drive/见微媒体库/国漫/仙逆/Season 01'


@pytest.mark.parametrize('source_id,sha,size,anchor,keep',[
    ('','b'*40,100,False,False),('',SHA,100,False,False),('',SHA,100,True,True),
    ('version','b'*40,100,False,False),('version',SHA,200,False,False),
    ('version','',100,False,False),('version',SHA,100,False,True),
])
def test_variant_removal_requires_an_equivalent_copy(tmp_path,monkeypatch,source_id,sha,size,anchor,keep):
    rid,task,account,mapping=fixture(tmp_path)
    other=mapping.with_name('Series.S01E169.4k.strm')
    other.write_bytes(b'other version')
    labels={'strm_anchor':str(rid)} if anchor else {'library_path':str(other)}
    other_id=resource('/drive/backup/other.mkv',IDENT,account['id'],sha,size,mapped=True,labels=labels)
    with db.tx() as c:
        c.execute('UPDATE resources SET emby_source_id=%s WHERE id=ANY(%s)',(source_id,[rid,other_id]))
    events=[]
    monkeypatch.setattr(repair,'notify',lambda path,kind:events.append((path,kind)))
    repair.hide_mapping(task,row(rid))
    assert mapping.exists()==keep and events==([] if keep else [(mapping,'Deleted')])
    assert other.read_bytes()==b'other version' and row(other_id)['available']


def recovered(tmp_path,monkeypatch):
    rid,task,account,mapping=fixture(tmp_path)
    monkeypatch.setattr(repair,'notify',lambda *_:None)
    repair.hide_mapping(task,row(rid))
    old=row(rid)
    with db.tx() as c:reconcile.observed(c,account,old['path'],{'size':100,'sha1':SHA})
    return row(rid),mapping


@pytest.mark.parametrize('change',[
    'mapping_version=mapping_version+1',"path='/drive/renamed.mkv'",'retired_at=now()',
    'available=false','missing_since=now()', "provider_hash=repeat('b',40)",
    "labels=labels||jsonb_build_object('content_changed',true)",
    "labels=labels||jsonb_build_object('library_path','/other.strm')",
])
def test_restore_requires_current_verified_resource(tmp_path,monkeypatch,change):
    old,mapping=recovered(tmp_path,monkeypatch)
    with db.tx() as c:c.execute('UPDATE resources SET '+change+' WHERE id=%s',(old['id'],))
    monkeypatch.setattr(repair,'notify',lambda *_:pytest.fail('stale restore must not notify'))
    repair.restore_mapping(old)
    assert not mapping.exists() and Path(old['labels']['mapping_quarantine']).is_file()


def test_restore_refuses_quarantine_owned_by_another_resource(tmp_path,monkeypatch):
    old,mapping=recovered(tmp_path,monkeypatch)
    other=config.ROOT/'quarantine'/'mappings'/str(uuid.uuid4())/mapping.name
    other.parent.mkdir(parents=True)
    other.write_bytes(Path(old['labels']['mapping_quarantine']).read_bytes())
    with db.tx() as c:
        c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb({'mapping_quarantine':str(other)}),old['id']))
    with pytest.raises(UpstreamError,match='隔离映射与当前资源不符'):
        repair.restore_mapping(row(old['id']))
    assert not mapping.exists() and other.is_file()


def test_restore_retry_does_not_accept_new_strm_after_notification_failure(tmp_path,monkeypatch):
    old,mapping=recovered(tmp_path,monkeypatch)
    def offline(*_):raise Deferred('offline',retry_after=30)
    monkeypatch.setattr(repair,'notify',offline)
    with pytest.raises(Deferred):repair.restore_mapping(old)
    mapping.write_bytes(b'new version')
    with pytest.raises(UpstreamError,match='原映射位置已被占用'):repair.restore_mapping(row(old['id']))
    assert mapping.read_bytes()==b'new version' and row(old['id'])['labels']['mapping_quarantine']


def test_new_version_during_notify_never_clears_its_quarantine(tmp_path,monkeypatch):
    old,mapping=recovered(tmp_path,monkeypatch)
    def change(*_):
        with db.tx() as c:c.execute('UPDATE resources SET mapping_version=mapping_version+1 WHERE id=%s',(old['id'],))
    monkeypatch.setattr(repair,'notify',change)
    repair.restore_mapping(old)
    assert mapping.is_file() and row(old['id'])['labels']['mapping_quarantine']


def test_old_applied_checkpoint_never_runs_on_a_different_version(tmp_path,monkeypatch):
    old,mapping=recovered(tmp_path,monkeypatch)
    task={'context':{'applied':True,'observed_path':old['path'],'observed_version':old['mapping_version']-1}}
    assert repair.perform(task,old,{})=='completed'
    assert not mapping.exists() and Path(old['labels']['mapping_quarantine']).is_file()


@pytest.mark.parametrize('version,expected',[('removed',False),('other',False),('secondary',None),('primary',None)])
def test_created_notice_confirms_restored_version_not_just_emby_id(tmp_path,monkeypatch,version,expected):
    from orchestrator import adapters
    _,_,_,mapping=fixture(tmp_path);source('emby')
    remote='/media/jianwei/'+mapping.relative_to(config.ROOT/'library').as_posix()
    item={'Id':'native','Type':'Movie','Path':remote if version=='primary' else 'other.strm',
          'MediaSources':[{'Path':remote}] if version=='secondary' else []}
    class Native:
        def __init__(self,*a):pass
        def api(self,*a,**kw):return self
        def json(self):return {'Items':[] if version=='removed' else [item]}
    monkeypatch.setattr(adapters,'Emby',Native)
    assert repair.notify(mapping,'Created') is expected
