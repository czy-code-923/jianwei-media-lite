import json
import os
import sys
import subprocess
import time
import pytest
from fastapi.testclient import TestClient
from orchestrator import resource_budget as budget


def test_cloudflare_dns_dry_run_keeps_existing_token_and_limits_lineage(tmp_path,monkeypatch):
    pytest.importorskip('fcntl')
    from scripts import manager
    instance=manager.Manager(tmp_path)
    instance.runtime.mkdir()
    path=instance.runtime/'cloudflare-dns.ini'
    previous='dns_cloudflare_api_token = previous_fixture_value\n'
    temporary='temporary_fixture_for_testing'
    manager.write(path,previous)
    monkeypatch.setattr(instance,'status',lambda:{'domain':{'enabled':True,'mode':'external','domain':'admin.example.net',
        'playback':'media.example.net'},'dns_certificate':{'available':True,'configured':True,'lineage':'jianwei-lite-rn'}})
    calls=[]
    def test_run(command,**kwargs):
        calls.append(command)
        assert path.read_text()=='dns_cloudflare_api_token = '+temporary+'\n'
        assert path.stat().st_mode&0o777==0o600
    monkeypatch.setattr(manager,'run',test_run)
    assert instance.cloudflare_certificate({'operation':'test','token':temporary})['ok']
    assert len(calls)==1
    assert calls[0][:3]==['certbot','certonly','--dry-run']
    assert 'jianwei-lite-rn' in calls[0] and 'admin.example.net' in calls[0] and 'media.example.net' in calls[0]
    assert temporary not in calls[0] and path.read_text()==previous


@pytest.fixture
def resource_state(tmp_path,monkeypatch):
    pytest.importorskip('fcntl')
    monkeypatch.delenv('JW_TEST_MODE',raising=False)
    monkeypatch.setenv('JW_RESOURCE_SHARED','1')
    monkeypatch.setattr(budget,'TELEMETRY',tmp_path/'resources.json')
    monkeypatch.setattr(budget,'LANE',tmp_path/'operation.lock')
    def save(available=512*1024**2,age=0):
        budget.TELEMETRY.write_text(json.dumps({'at':time.time()-age,'available_bytes':available}))
    save()
    return save


def test_shared_pressure_blocks_before_starting_work(resource_state):
    resource_state(8*1024**2)
    with pytest.raises(budget.ResourceBusy,match='预算不足'):
        with budget.heavy_lane(160):pytest.fail('low memory work started')


def test_frame_reclaims_clean_cache_without_lowering_its_memory_floor(resource_state,monkeypatch):
    from orchestrator import artwork
    from orchestrator.adapters import Deferred
    observed=[]
    available=[230]
    def snapshot(reclaim_clean_cache=False):
        observed.append(reclaim_clean_cache)
        return {'shared_ready':True,'available_bytes':(available[0] if reclaim_clean_cache else 196)*1024**2}
    monkeypatch.setattr(budget,'snapshot',snapshot)
    monkeypatch.setattr(artwork,'_decode_frame',lambda *a:True)
    assert artwork._first_frame({},None)
    assert observed==[True,True]
    available[0]=223
    with pytest.raises(Deferred):
        artwork._first_frame({},None)


def test_stale_host_telemetry_fails_closed(resource_state):
    resource_state(age=30)
    with pytest.raises(budget.ResourceBusy,match='监测未就绪'):
        with budget.heavy_lane(160):pytest.fail('stale telemetry admitted work')


def test_heavy_operations_share_a_nonblocking_cross_process_lane(resource_state):
    with budget.heavy_lane(160):
        with pytest.raises(budget.ResourceBusy,match='正在运行'):
            with budget.heavy_lane(160):pytest.fail('two heavy operations started')
    child=subprocess.Popen([sys.executable,'-c',"import sys,time,fcntl;f=open(sys.argv[1],'w');fcntl.flock(f,fcntl.LOCK_EX);print('locked',flush=True);time.sleep(30)",str(budget.LANE)],stdout=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip()=='locked'
        with pytest.raises(budget.ResourceBusy):
            with budget.heavy_lane(160):pytest.fail('foreign process lease was ignored')
    finally:child.terminate();child.wait(timeout=3)
    with budget.heavy_lane(160):pass


def test_lane_symlink_never_overwrites_another_file(resource_state,tmp_path):
    target=tmp_path/'private';target.write_text('keep')
    budget.LANE.symlink_to(target)
    with pytest.raises(budget.ResourceBusy):
        with budget.heavy_lane(160):pytest.fail('symlink lane was accepted')
    assert target.read_text()=='keep'


def test_collector_pressure_returns_retry_without_provider_action(resource_state,monkeypatch):
    from orchestrator import dian_browser
    resource_state(8*1024**2)
    monkeypatch.setenv('JW_BROWSER_TOKEN','x'*40)
    async def forbidden(*args):pytest.fail('provider action under resource pressure')
    monkeypatch.setattr(dian_browser,'perform',forbidden)
    response=TestClient(dian_browser.app).post('/collect',json={'action':'search','media_id':1},headers={'Authorization':'Bearer '+'x'*40})
    assert response.status_code==429 and response.headers['Retry-After']=='60'
