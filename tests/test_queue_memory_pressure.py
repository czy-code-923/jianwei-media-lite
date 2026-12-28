from orchestrator import queue_capacity,db


def test_higher_configurable_lane_and_stage_limits_keep_memory_backpressure(monkeypatch):
    cfg={'background_concurrency':8,'workflow_concurrency':8,'recognition_concurrency':6,
         'transfer_concurrency':4,'search_concurrency':2,'verify_concurrency':5,'import_concurrency':4}
    monkeypatch.setattr(queue_capacity,'host',lambda:{'memory_available_mib':1800})
    monkeypatch.setattr(queue_capacity,'worker_memory',lambda:{})
    monkeypatch.setattr(queue_capacity.background_budget,'busy',lambda **kwargs:False)
    monkeypatch.setattr(queue_capacity.resource_budget,'snapshot',lambda:{'shared_available_bytes':1024*queue_capacity.MIB})
    result=queue_capacity.decision(cfg)
    assert result['effective_total']==8 and result['effective']['recognition_concurrency']==6
    assert result['stage_limits']=={'search_concurrency':2,'verify_concurrency':5,'import_concurrency':4,'codec_concurrency':1}
    monkeypatch.setattr(queue_capacity.resource_budget,'snapshot',lambda:{'shared_available_bytes':150*queue_capacity.MIB})
    result=queue_capacity.decision(cfg)
    assert result['effective_total']==2 and result['stage_limits']=={'search_concurrency':2,'verify_concurrency':2,'import_concurrency':2,'codec_concurrency':1}

def memory(tmp_path,monkeypatch,current=768,reclaim=280,slab=40,stall=0):
    for name,value in {'memory.max':str(768*1048576),'memory.current':str(current*1048576),
                       'memory.stat':f'anon {400*1048576}\ninactive_file {reclaim*1048576}\nslab_reclaimable {slab*1048576}\n',
                       'memory.pressure':f'full avg10={stall} avg60=0.00 avg300=0.00 total=0\n'}.items():
        (tmp_path/name).write_text(value)
    monkeypatch.setattr(queue_capacity,'CGROUP',tmp_path)
    monkeypatch.setattr(queue_capacity,'host',lambda:{'memory_available_mib':9000})
    monkeypatch.setattr(queue_capacity.background_budget,'busy',lambda **kwargs:False)
    monkeypatch.setattr(queue_capacity.resource_budget,'snapshot',lambda:{})

def test_full_cgroup_with_reclaimable_cache_keeps_saved_lanes(tmp_path,monkeypatch):
    memory(tmp_path,monkeypatch)
    result=queue_capacity.decision(queue_capacity.PRESETS['fast'])
    assert result['effective']==queue_capacity.configured(queue_capacity.PRESETS['fast'])
    assert result['reasons']==[]
    assert result['worker_memory']['working_set_bytes']==448*1048576

def test_real_unreclaimable_memory_pressure_limits_new_admissions(tmp_path,monkeypatch):
    memory(tmp_path,monkeypatch,reclaim=20,slab=0)
    result=queue_capacity.decision(queue_capacity.PRESETS['fast'])
    assert set(result['effective'].values())=={1}
    assert result['effective_total']==1 and result['configured_total']==4
    assert any('85%' in x for x in result['reasons'])


def test_small_host_without_pressure_keeps_four_slots(tmp_path,monkeypatch):
    memory(tmp_path,monkeypatch,current=197,reclaim=44,slab=4)
    monkeypatch.setattr(queue_capacity,'host',lambda:{'memory_available_mib':778,'memory_total_mib':1973})
    monkeypatch.setattr(queue_capacity.resource_budget,'snapshot',lambda:{
        'shared_ready':True,'available_bytes':64*1048576,'shared_available_bytes':578*1048576,'memory_limit_bytes':1200*1048576})
    result=queue_capacity.decision(queue_capacity.PRESETS['fast'])
    assert result['effective_total']==4 and result['reasons']==[]
    assert result['memory_budget']['shared_limit_mib']==1200


def test_shared_slice_limits_admission_gradually(tmp_path,monkeypatch):
    memory(tmp_path,monkeypatch)
    monkeypatch.setattr(queue_capacity.resource_budget,'snapshot',lambda:{
        'shared_ready':True,'available_bytes':128*1048576,'shared_available_bytes':160*1048576,'memory_limit_bytes':900*1048576})
    result=queue_capacity.decision(queue_capacity.PRESETS['fast'])
    assert result['effective_total']==2 and result['effective']['workflow_concurrency']==2
    assert result['configured_total']==4 and len(result['reasons'])==1


def test_lightweight_checks_can_use_clean_cache_headroom(monkeypatch):
    from orchestrator import background_budget,resource_budget

    monkeypatch.delenv('JW_TEST_MODE',raising=False)
    monkeypatch.setattr(background_budget,'_busy',False)
    monkeypatch.setattr(background_budget,'_shared_last',None)
    monkeypatch.setattr(background_budget,'io_pressure',lambda:False)
    monkeypatch.setattr(resource_budget,'snapshot',lambda reclaim_clean_cache=False:{
        'shared_ready':True,'available_bytes':(76 if reclaim_clean_cache else 8)*1048576})
    assert background_budget.busy()
    assert not background_budget.busy(memory_floor_mib=48,reclaim_clean_cache=True)
    monkeypatch.setattr(background_budget,'io_pressure',lambda:True)
    assert background_budget.busy(memory_floor_mib=48,reclaim_clean_cache=True)

def test_memory_stalls_are_not_hidden_by_cached_pages(tmp_path,monkeypatch):
    memory(tmp_path,monkeypatch,stall=3)
    assert set(queue_capacity.limits(queue_capacity.PRESETS['fast']).values())=={1}

def test_telemetry_failure_is_not_an_invented_memory_pressure(tmp_path,monkeypatch):
    memory(tmp_path,monkeypatch)
    (tmp_path/'memory.stat').unlink()
    assert queue_capacity.worker_memory()=={'stall_avg10':0.0}
    assert queue_capacity.limits(queue_capacity.PRESETS['fast'])['workflow_concurrency']==4

def test_api_does_not_use_own_cgroup_for_worker_snapshot(monkeypatch):
    monkeypatch.setattr(queue_capacity,'host',lambda:{'cpu_threads':4,'memory_available_mib':9000})
    monkeypatch.setattr(queue_capacity,'decision',lambda cfg:(_ for _ in ()).throw(AssertionError('API cgroup is not worker telemetry')))
    monkeypatch.setattr(db,'setting',lambda *a:{'at':0,'effective':{'workflow_concurrency':4}})
    result=queue_capacity.snapshot(queue_capacity.PRESETS['fast'])
    assert result['stale'] and result['effective']['workflow_concurrency']==4
