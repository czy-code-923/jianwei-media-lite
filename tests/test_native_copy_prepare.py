import threading,time,uuid
from contextlib import nullcontext
from types import SimpleNamespace
import pytest,httpx
from orchestrator import share_mirrors,mirror_runtime,cloud_mirrors,adapters,replicas,db,link_flight,security

def test_origin_and_target_prepare_overlap_and_keep_playback_priority(monkeypatch):
    barrier=threading.Barrier(2);seen=[];task={'id':uuid.uuid4(),'context':{}}
    def prepare(*args):
        barrier.wait(timeout=2);seen.append(('target',mirror_runtime.urgent.get()));return '123'
    def create(*args):
        barrier.wait(timeout=2);seen.append(('source',mirror_runtime.urgent.get()));return {'id':1}
    monkeypatch.setattr(mirror_runtime,'prepare',prepare)
    monkeypatch.setattr(share_mirrors,'create',create)
    monkeypatch.setattr(share_mirrors,'restrict',lambda *a:None)
    monkeypatch.setattr(share_mirrors,'timed',lambda task,phase,fn,*a,**kw:fn(*a,**kw))
    monkeypatch.setattr(cloud_mirrors,'checkpoint',lambda task,ctx,**patch:ctx.update(patch))
    token=mirror_runtime.urgent.set(True)
    try:share_mirrors.prepare_copy(task,{}, {}, {},None,'/B/dir/file.mkv')
    finally:mirror_runtime.urgent.reset(token)
    assert sorted(seen)==[('source',True),('target',True)]
    assert task['context']['target_cid']=='123'

def test_failed_source_does_not_lose_completed_directory_receipt(monkeypatch):
    task={'id':uuid.uuid4(),'context':{}}
    monkeypatch.setattr(mirror_runtime,'prepare',lambda *a:'123')
    monkeypatch.setattr(share_mirrors,'create',lambda *a:(_ for _ in ()).throw(adapters.UpstreamError('uncertain share')))
    monkeypatch.setattr(share_mirrors,'timed',lambda task,phase,fn,*a,**kw:fn(*a,**kw))
    saved=[]
    def checkpoint(task,ctx,**patch):ctx.update(patch);saved.append(dict(ctx))
    monkeypatch.setattr(cloud_mirrors,'checkpoint',checkpoint)
    with pytest.raises(adapters.UpstreamError):share_mirrors.prepare_copy(task,{}, {}, {},None,'/B/dir/file.mkv')
    assert task['context']['target_cid']=='123' and saved[-1]['remote']=='/B/dir/file.mkv'


def test_reserved_destination_check_overlaps_source_preparation_without_receiving(monkeypatch):
    barrier=threading.Barrier(2);seen=[];task={'id':uuid.uuid4(),'context':{'target_cid':'123'}}
    class Target:
        row={}
        def request(self,*args,**kwargs):
            barrier.wait(timeout=2);seen.append(('target',mirror_runtime.urgent.get()));return {'data':[]}
    def create(*args):
        barrier.wait(timeout=2);seen.append(('source',mirror_runtime.urgent.get()));return {'id':1}
    monkeypatch.setattr(share_mirrors,'create',create)
    monkeypatch.setattr(share_mirrors,'restrict',lambda *a:None)
    monkeypatch.setattr(share_mirrors,'timed',lambda task,phase,fn,*a,**kw:fn(*a,**kw))
    token=mirror_runtime.urgent.set(True)
    try:assert share_mirrors.destination_listing(task,{}, {},Target())=={'data':[]}
    finally:mirror_runtime.urgent.reset(token)
    assert sorted(seen)==[('source',True),('target',True)]
    task['context']['share_receive_intent']=int(time.time());seen.clear()
    class Recovery:
        def request(self,*args,**kwargs):return {'data':[]}
    assert share_mirrors.destination_listing(task,{}, {},Recovery())=={'data':[]}
    assert seen==[] # An uncertain receive never starts another share preparation.


def test_failed_destination_waits_for_source_receipt_before_lease_can_release(monkeypatch):
    done=threading.Event();task={'id':uuid.uuid4(),'context':{'target_cid':'123'}}
    class Target:
        row={}
        def request(self,*args,**kwargs):raise adapters.UpstreamError('target failed')
    def create(*args):
        time.sleep(.05);done.set();return {'id':1}
    monkeypatch.setattr(share_mirrors,'create',create)
    monkeypatch.setattr(share_mirrors,'restrict',lambda *a:None)
    monkeypatch.setattr(share_mirrors,'timed',lambda task,phase,fn,*a,**kw:fn(*a,**kw))
    with pytest.raises(adapters.UpstreamError,match='target failed'):share_mirrors.destination_listing(task,{}, {},Target())
    assert done.is_set()

def test_source_restriction_reuses_same_thread_and_overlaps_destination_check(monkeypatch):
    restricted=threading.Event();threads=[];task={'id':uuid.uuid4(),'context':{'target_cid':'123'}}
    target={'id':uuid.uuid4()}
    class Target:
        row=target
        def request(self,*args,**kwargs):
            assert restricted.wait(2),'source restriction must not wait for directory completion'
            return {'data':[]}
    def create(*args):threads.append(threading.get_ident());return {'id':1}
    def restrict(receipt,origin,destination):
        assert destination is target
        threads.append(threading.get_ident());restricted.set()
    monkeypatch.setattr(share_mirrors,'create',create)
    monkeypatch.setattr(share_mirrors,'restrict',restrict)
    monkeypatch.setattr(share_mirrors,'timed',lambda task,phase,fn,*a,**kw:fn(*a,**kw))
    assert share_mirrors.destination_listing(task,{}, {},Target())=={'data':[]}
    assert len(threads)==2 and threads[0]==threads[1]

def test_native_proof_is_bound_to_account_hash_path_and_short_expiry():
    task={'id':uuid.uuid4(),'context':{'target_cid':'123','remote_fid':'456','share_generation':'one'}}
    source={'id':uuid.uuid4(),'size':10,'provider_hash':'a'*40,'mapping_version':2}
    target={'id':uuid.uuid4(),'config':{'root':'/B','driver':'115 Cloud'},'secret':'fixture'}
    task['context']['native_copy_proof']=mirror_runtime.save_copy_proof(task,source,target,'/B/dir/file','456')
    assert mirror_runtime.copy_proof(task,source,target,'/B/dir/file')
    for changed in ({'target_cid':'789'},{'remote_fid':'457'},{'remote_fid':''},{'share_generation':'two'}):
        assert not mirror_runtime.copy_proof(task|{'context':task['context']|changed},source,target,'/B/dir/file')
    for changed in ({'id':uuid.uuid4()},{'secret':'rotated'},{'config':target['config']|{'root':'/C'}},
                    {'config':target['config']|{'driver':'other'}}):
        assert not mirror_runtime.copy_proof(task,source,target|changed,'/B/dir/file')
    for changed in ({'id':uuid.uuid4()},{'size':11},{'provider_hash':'b'*40},{'mapping_version':3}):
        assert not mirror_runtime.copy_proof(task,source|changed,target,'/B/dir/file')
    assert not mirror_runtime.copy_proof(task,source,target,'/B/other/file')
    task['context']['native_copy_proof']['at']-=31
    assert not mirror_runtime.copy_proof(task,source,target,'/B/dir/file')


def test_copy_checkpoint_encrypts_pickcode_with_its_receipt(monkeypatch,tmp_path):
    monkeypatch.setattr(security,'ROOT',tmp_path)
    writes=[]
    conn=SimpleNamespace(execute=lambda sql,args:writes.append(args[1].obj))
    monkeypatch.setattr(db,'tx',lambda:nullcontext(conn))
    task={'id':uuid.uuid4(),'context':{'method':'share115','target_cid':'123','remote_fid':'456','remote_pickcode':'abcdefghijkl'}}
    source={'size':10,'provider_hash':'a'*40}
    target={'id':uuid.uuid4(),'config':{'root':'/B','driver':'115 Cloud'},'secret':'fixture'}
    task['context']['native_copy_proof']=mirror_runtime.save_copy_proof(task,source,target,'/B/dir/file','456')
    replicas.update(task,'verifying',task['context'])
    task['context']=writes[0]
    assert 'remote_pickcode' not in writes[0] and 'abcdefghijkl' not in str(writes[0])
    assert mirror_runtime.copy_proof(task,source,target,'/B/dir/file')['pickcode']=='abcdefghijkl'
    task['context']['native_copy_proof']='broken'
    assert not mirror_runtime.copy_proof(task,source,target,'/B/dir/file')


def test_prime_only_verified_https_link_with_exact_size_ua_and_fresh_client(monkeypatch,tmp_path):
    monkeypatch.setattr(security,'ROOT',tmp_path)
    writes=[]
    c=SimpleNamespace(execute=lambda sql,args:writes.append(args))
    a={'id':uuid.uuid4(),'config':{}}
    rid=uuid.uuid4()
    client={'ua':'Player','viewer':'viewer','ip':'192.0.2.1','at':time.time()}
    url='https://example.test/movie'
    link=adapters.VerifiedMediaURL(url,10,'Player')
    for invalid in (url,adapters.VerifiedMediaURL(url,11,'Player'),adapters.VerifiedMediaURL(url,10,'other'),
                    adapters.VerifiedMediaURL('http://example.test/movie',10,'Player'),
                    adapters.VerifiedMediaURL(url+'?exp='+str(int(time.time())+12),10,'Player')):
        mirror_runtime.prime_link(c,rid,a,7,invalid,client,size=10)
    for stamp in (time.time()-91,time.time()+91):
        mirror_runtime.prime_link(c,rid,a,7,link,client|{'at':stamp},size=10)
    assert not writes
    mirror_runtime.prime_link(c,rid,a,7,link,client,size=10,source='115-id')
    (key,connector,ciphertext,ttl,version),=writes
    assert key==link_flight.cache_key(rid,7,'redirect','viewer','Player','192.0.2.1')
    assert connector==a['id'] and version==7 and 0<ttl<=120 and url not in ciphertext
    assert security.unseal(ciphertext)=={'url':url,'source':'115-id'}
    # Existing gateway entries keep their key layout through an upgrade.
    assert key==security.digest(chr(0).join((str(rid),'7','redirect','viewer','Player','192.0.2.1')))


@pytest.mark.parametrize('method',['cloud115','share115'])
def test_cloud_only_verification_preserves_rate_limit_and_never_uses_local_payload(monkeypatch,tmp_path,method):
    from orchestrator import lite_storage
    a={'id':uuid.uuid4()};b={'id':uuid.uuid4(),'config':{'root':'/B'}}
    source={'connector_id':a['id'],'size':80*1024**3,'path':'/A/movie.mkv'}
    ctx={'method':method,'cloud_received':True,'remote_fid':'123'}
    task={'id':uuid.uuid4(),'state':'verifying','target_id':b['id'],'source_id':uuid.uuid4(),'context':ctx}
    conn=SimpleNamespace(execute=lambda *_:SimpleNamespace(fetchone=lambda:source))
    monkeypatch.setattr(replicas,'policy',lambda:{})
    monkeypatch.setattr(replicas.config,'ROOT',tmp_path)
    monkeypatch.setattr(db,'tx',lambda:nullcontext(conn))
    monkeypatch.setattr(db,'connectors',lambda _:[a,b])
    monkeypatch.setattr(db,'audit',lambda *_:None)
    monkeypatch.setattr(replicas,'download',lambda *_:pytest.fail('no payload download'))
    def reserve(*_):raise adapters.Deferred('local limit',retry_after=600)
    def stat(path):raise adapters.UpstreamError('provider throttle',429,120)
    monkeypatch.setattr(lite_storage,'reserve_transfer',reserve)
    monkeypatch.setattr(replicas,'OpenList',lambda _:SimpleNamespace(stat=stat))
    with pytest.raises(adapters.UpstreamError,match='provider throttle') as throttled:replicas.step(task)
    assert throttled.value.status==429 and throttled.value.retry_after==120
    for change in ({'cloud_received':False},{'method':'server'}):
        with pytest.raises(adapters.Deferred,match='local limit'):replicas.step(task|{'context':ctx|change})
    with pytest.raises(adapters.Deferred,match='local limit'):replicas.step(task|{'state':'uploading'})
    assert not (tmp_path/'staging').exists()
    # A payload remaining from an unrelated local attempt must not be removed.
    path=tmp_path/'staging'/'replicas'/str(task['id'])/'payload.part'
    path.parent.mkdir(parents=True);path.write_bytes(b'keep')
    replicas.step(task|{'state':'cleaning','context':ctx|{'resource_id':'r','verified':True}})
    assert path.read_bytes()==b'keep'

def test_anonymous_range_proof_carries_size_and_exact_ua(monkeypatch):
    from contextlib import contextmanager
    from orchestrator import network_pool
    @contextmanager
    def client():
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(206,headers={'content-range':'bytes 0-0/1234','content-length':'1'},content=b'x'))) as c:yield c
    monkeypatch.setattr(network_pool,'range_client',client);monkeypatch.setattr(adapters,'endpoint',lambda *a:None)
    value=adapters.anonymous_media_link('https://cdn.example.test/movie','specific-ua')
    assert value.verified_total_size==1234 and value.verified_ua=='specific-ua'
