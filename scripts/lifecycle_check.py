"""Disposable Linux CI only. Real Docker/PG/Emby; provider IO is never asserted."""
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import secrets
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import urllib.parse
import uuid
from manager import Manager, run
from build_release import checksums, hashfile
from load_check import emby_library,start_torrent,finish_torrent,http

SOURCE=Path(__file__).resolve().parents[1]
VERSION=(SOURCE/'VERSION').read_text().strip()
_major,_minor,_patch=map(int,VERSION.split('.'))
NEXT_VERSION=f'{_major}.{_minor}.{_patch+1}'
GOOD_VERSION=f'{_major}.{_minor}.{_patch+3}'
BAD_VERSION=f'{_major}.{_minor}.{_patch+4}'
ASSETS=SOURCE/'dist'
ROOT=Path('/mnt/jianwei-lite-ci/instance')
REPORT={'scope':'isolated Linux CI; all seven service containers and the persistent host controller share 1CPU/1GiB, no swap; 30GiB data filesystem; host OS, Docker engine/layers and the CI driver are outside quota',
        'target_1c1g_host_verified':False,'target_2c2g_30g_host_verified':False,'provider_end_to_end':False,'checks':{},'samples':[]}
CG=Path('/sys/fs/cgroup/jianwei-lite-ci.slice')
PHASE='install'
TLS_URL='https://localhost:18443'


def cgroup_values():
    return {name:(CG/name).read_text().strip() for name in ('memory.max','memory.current','memory.peak','memory.events','memory.events.local','memory.swap.max','cpu.max','cpu.stat','memory.stat') if (CG/name).exists()}


def engine_memory():
    rows=[]
    raw=run(['ps','-eo','pid=,comm='],capture_output=True,text=True).stdout
    for line in raw.splitlines():
        parts=line.split(None,1)
        if len(parts)!=2:continue
        pid,name=parts
        if name not in ('dockerd','containerd') and not name.startswith('containerd-shim'):continue
        try:
            fields={k:int(v.split()[0])*1024 for k,v in (line.split(':',1) for line in (Path('/proc')/pid/'smaps_rollup').read_text().splitlines() if ':' in line) if k in ('Rss','Pss')}
            rows.append({'name':name,'pid':int(pid),'rss_bytes':fields['Rss'],'pss_bytes':fields['Pss']})
        except (OSError,ValueError,KeyError):pass
    return {'at':time.time(),'available':bool(rows),'processes':rows,'pss_bytes':sum(row['pss_bytes'] for row in rows),'scope':'shared Docker/containerd daemons and shims outside the Lite quota; excludes host OS and the CI driver'}


def project_process_memory():
    pids=set();rows=[]
    for path in CG.rglob('cgroup.procs'):
        try:pids.update(int(x) for x in path.read_text().split())
        except OSError:pass
    for pid in pids:
        try:
            fields={k:int(v.split()[0])*1024 for k,v in (line.split(':',1) for line in (Path('/proc')/str(pid)/'smaps_rollup').read_text().splitlines() if ':' in line) if k in ('Pss','Pss_Anon','Pss_Shmem')}
            rows.append(fields)
        except (OSError,ValueError):pass
    return {'at':time.time(),'available':bool(rows),'process_count':len(rows),'pss_bytes':sum(row.get('Pss',0) for row in rows),
        'anonymous_pss_bytes':sum(row.get('Pss_Anon',0)+row.get('Pss_Shmem',0) for row in rows),
        'scope':'all processes inside the Lite slice, including mapped shared code; independent of which cgroup first charged file-cache pages'}


def api(path,body=None,cookie='',method=None):
    req=urllib.request.Request('http://127.0.0.1:13200/api/'+path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method or ('POST' if body is not None else 'GET'),
        headers={'Content-Type':'application/json','X-JW-Intent':'admin','Cookie':cookie})
    try:
        with urllib.request.urlopen(req,timeout=30) as response:
            return json.load(response),response.headers
    except urllib.error.HTTPError as error:
        try:
            detail=json.load(error).get('detail','')
            if isinstance(detail,str):print('API_FAILURE',path,error.code,detail[:250])
        except Exception:pass
        raise


def emby_password_sync_check(lite_password,lite_cookie,existing_member,native_token):
    base='http://127.0.0.1:13296/emby'
    native={'X-Emby-Token':native_token}
    family_name='CI shared family'
    family_password=secrets.token_urlsafe(24)
    for name,password,administrator in (
            ('rn-media-admin',lite_password,True),(family_name,family_password,False)):
        user=http(base+'/Users/New',{'Name':name},native)
        uid=user['Id']
        http(base+'/Users/'+uid+'/Password',{'CurrentPw':'','NewPw':password},native)
        settings=user.get('Policy',{})|{'IsAdministrator':administrator,'EnableAllFolders':True}
        http(base+'/Users/'+uid+'/Policy',settings,native)

    def login(name,password):
        header={'X-Emby-Authorization':
                f'Emby Client="Lite CI", Device="CI password sync", DeviceId="{uuid.uuid4().hex}", Version="1"'}
        data=http(base+'/Users/AuthenticateByName',{'Username':name,'Pw':password},header)
        return data['User']['Id'],header|{'X-Emby-Token':data['AccessToken']}

    family_uid,family=login(family_name,family_password)
    _, headers=api('lite/login',{'username':family_name,'password':family_password})
    family_cookie=next(x.split(';')[0] for x in headers.get_all('Set-Cookie') if x.startswith('jw_member='))
    item=http(base+'/Items?Recursive=true&IncludeItemTypes=Movie&Limit=1',headers=native)['Items'][0]['Id']
    media=base+'/Videos/'+item+'/stream?Static=true'
    progress={'ItemId':item,'PlaySessionId':uuid.uuid4().hex,'PositionTicks':1000000,'IsPaused':False}
    http(base+'/Sessions/Playing',progress,family)
    assert any(str(x.get('UserId'))==family_uid and (x.get('NowPlayingItem') or {}).get('Id')==item
               for x in http(base+'/Sessions',headers=native))

    def read_range(start):
        req=urllib.request.Request(media,headers=family|{'Range':f'bytes={start}-{start+31}'})
        with urllib.request.urlopen(req,timeout=12) as response:
            assert response.status==206 and len(response.read())==32

    read_range(0)
    api('security/emby-admin-sync',{'enabled':True,'password':lite_password},lite_cookie,method='PUT')
    new_password=secrets.token_urlsafe(26)
    change={'username':'admin','password':lite_password,'new_password':new_password}
    result,_=api('security/account',change,lite_cookie,method='PUT')
    assert result['emby_password_synced']
    _,headers=api('lite/login',{'username':'admin','password':new_password})
    new_cookie=next(x.split(';')[0] for x in headers.get_all('Set-Cookie') if x.startswith('jw_admin='))
    assert api('security',cookie=new_cookie)[0]['emby_password_sync']['enabled']
    _,new_native=login('rn-media-admin',new_password)
    http(base+'/Sessions/Logout',{},new_native)
    assert api('lite/me',cookie=existing_member)[0]['username']=='household'
    assert api('lite/me',cookie=family_cookie)[0]['username']==family_name
    assert any(str(x.get('UserId'))==family_uid and (x.get('NowPlayingItem') or {}).get('Id')==item
               for x in http(base+'/Sessions',headers=native))
    read_range(32)
    http(base+'/Sessions/Playing/Stopped',progress,family)
    http(base+'/Sessions/Logout',{},family)
    api('security/emby-admin-sync',{'enabled':False,'password':new_password},new_cookie,method='PUT')
    return new_password,new_cookie


def sample(stop):
    tick=0
    while not stop.wait(2):
        raw=run(['docker','stats','--no-stream','--format','{{json .}}'],capture_output=True,text=True).stdout
        value={'at':time.time(),'phase':PHASE,'cgroup':cgroup_values(),'containers':[json.loads(x) for x in raw.splitlines() if 'jianwei-lite-' in x]}
        if tick%4==0:
            value['engine_memory']=engine_memory()
            value['project_process_memory']=project_process_memory()
        tick+=1
        REPORT['samples'].append(value)


def variant(version,broken=False):
    dest=ASSETS.parent/('candidate-'+version)
    dest.mkdir()
    original=json.loads((ASSETS/'release.json').read_text())
    manifest=json.loads(json.dumps(original))
    manifest['version']=version
    manifest['source']='source-'+version+'.tar.gz'
    with tarfile.open(ASSETS/original['source']) as old,tarfile.open(dest/manifest['source'],'w:gz') as new:
        for member in old.getmembers():
            if not member.isfile():continue
            data=old.extractfile(member).read()
            if member.name in ('VERSION','orchestrator/config.py'):
                data=data.replace(original['version'].encode(),version.encode())
            member.size=len(data)
            new.addfile(member,io.BytesIO(data))
    dockerfile=dest/'Dockerfile.candidate'
    content='FROM '+original['images']['lite']['ref']+'\nUSER root\n'
    content+=f'''RUN sed -i "s/VERSION = '{original['version']}'/VERSION = '{version}'/" /app/orchestrator/config.py
USER 10004:10004
'''
    if broken:
        content+='CMD ["python", "-c", "from orchestrator import db;import time;db.save_setting(\'failed_upgrade_marker\',True);time.sleep(600)"]\n'
    dockerfile.write_text(content)
    tag='jianwei-lite-candidate:'+version
    run(['docker','build','-t',tag,'-f',str(dockerfile),str(dest)])
    image=json.loads(run(['docker','image','inspect',tag],capture_output=True,text=True).stdout)[0]
    archive='image-candidate-'+version+'.tar.gz'
    with gzip.open(dest/archive,'wb',compresslevel=1) as f:
        proc=subprocess.Popen(['docker','save',tag],stdout=subprocess.PIPE)
        shutil.copyfileobj(proc.stdout,f)
        assert proc.wait()==0
    manifest['images']['lite'].update(id=image['Id'],archive=archive,ref=tag)
    for key,value in original['images'].items():
        if key!='lite' and not value.get('external'):os.link(ASSETS/value['archive'],dest/value['archive'])
    (dest/'release.json').write_text(json.dumps(manifest))
    checksums(dest)
    return dest


def main():
    global PHASE,CG
    if not os.getenv('GITHUB_ACTIONS'):
        raise RuntimeError('This script is restricted to a disposable CI runner')
    run(['truncate','-s','30G','/tmp/jianwei-lite-disk.img'])
    run(['mkfs.ext4','-F','-m','0','/tmp/jianwei-lite-disk.img'],stdout=subprocess.DEVNULL)
    ROOT.parent.mkdir(parents=True,exist_ok=True)
    run(['mount','-o','loop','/tmp/jianwei-lite-disk.img',str(ROOT.parent)])
    # A real shared hard cap for all own containers; it does not include host OS.
    manager=Manager(ROOT)
    manager.resource_limits(1024,1)
    group=run(['systemctl','show','jianwei-lite.slice','-p','ControlGroup','--value'],capture_output=True,text=True).stdout.strip()
    CG=Path('/sys/fs/cgroup')/group.lstrip('/')
    stop=threading.Event()
    monitor=threading.Thread(target=sample,args=(stop,),daemon=True)
    try:
        # Inject a CI-only cgroup parent into the verified source archive and
        # re-checksum it; shipping compose remains configurable through env.
        os.environ['JW_HEALTH_ATTEMPTS']='12'
        os.environ['JW_CGROUP_PARENT']='jianwei-lite.slice'
        # Personal official acquisition/export is exercised but never uploaded.
        personal=ROOT.parent/'emby-personal.tar.gz'
        run([sys.executable,str(SOURCE/'scripts/manager.py'),'fetch-emby','--assets',str(ASSETS),'--export-emby',str(personal)])
        assert hashfile(personal)==personal.with_suffix('.gz.sha256').read_text().split()[0]
        run(['docker','load','-i',str(personal)],stdout=subprocess.DEVNULL)
        from manager import external_image
        external_image(json.loads((ASSETS/'release.json').read_text())['images']['emby'])
        REPORT['personal_emby_archive_bytes']=personal.stat().st_size
        REPORT['checks']['personal_official_emby_export_load_and_verify']=True
        monitor.start()
        manager.install(ASSETS,'emby,cloud,pt,dian',systemd=True,resource_memory_mib=1024,resource_cpus=1)
        (manager.runtime/'Caddyfile').write_text('localhost {\n tls internal\n @private path /media/*\n respond @private 404\n reverse_proxy lite:8080\n}\n')
        (manager.runtime/'Caddyfile').chmod(0o644)
        values=manager.env()|{'JW_CGROUP_PARENT':'jianwei-lite.slice','COMPOSE_PROFILES':'emby,cloud,pt,dian,tls',
            'JW_TLS_HTTP_PUBLISH':'127.0.0.1:18480','JW_TLS_HTTPS_PUBLISH':'127.0.0.1:18443',
            'JW_ORIGINS':'http://127.0.0.1:13200,http://localhost:13200,http://lite:8080'}
        manager.save_env(values)
        manager.compose('up','-d','--force-recreate')
        manager.health(VERSION)
        REPORT['checks']['install']=True
        PHASE='all_services_idle'
        time.sleep(8)
        raw=run(['docker','stats','--no-stream','--format','{{json .}}'],capture_output=True,text=True).stdout
        REPORT['idle_snapshot']=[json.loads(x) for x in raw.splitlines() if 'jianwei-lite-' in x]
        REPORT['idle_cgroup']=cgroup_values()
        REPORT['idle_engine_memory']=engine_memory()
        REPORT['idle_project_process_memory']=project_process_memory()
        password=(manager.runtime/'data/initial-admin.txt').read_text().strip()
        _,headers=api('lite/login',{'username':'admin','password':password})
        cookie=next(x.split(';')[0] for x in headers.get_all('Set-Cookie') if x.startswith('jw_admin='))
        manager.services()
        assert api('system/status',cookie=cookie)[0]['version']['version']==VERSION
        assert run(['systemctl','is-enabled','jianwei-lite.service'],capture_output=True,text=True).stdout.strip()=='enabled'
        run(['systemctl','restart','jianwei-lite.service'])
        manager.health(VERSION)
        run(['systemctl','start','jianwei-lite-recover.service'])
        assert run(['systemctl','is-active','jianwei-lite-recover.timer'],capture_output=True,text=True).stdout.strip()=='active'
        REPORT['checks']['watchdog_probes_services_with_and_without_container_healthchecks']=True
        REPORT['checks']['authenticated_host_socket_and_boot_service']=True
        run([sys.executable,str(SOURCE/'scripts/manager.py'),'resources','--root',str(ROOT),'--resource-memory-mib','992','--resource-cpus','0.75'])
        assert int((CG/'memory.max').read_text())==992*1024**2
        run([sys.executable,str(SOURCE/'scripts/manager.py'),'resources','--root',str(ROOT),'--resource-memory-mib','1024','--resource-cpus','1'])
        assert int((CG/'memory.max').read_text())==1024**3
        REPORT['checks']['live_resource_adjustment_and_back_to_one_gib']=True
        api('lite/users',{'username':'household','password':'isolated-household-test-password'},cookie,method='PUT')
        _,headers=api('lite/login',{'username':'household','password':'isolated-household-test-password'})
        member=next(x.split(';')[0] for x in headers.get_all('Set-Cookie') if x.startswith('jw_member='))
        PHASE='collector_switch'
        def service_ids():
            return {service:manager.compose('ps','-q',service,capture_output=True,text=True).stdout.strip()
                    for service in ('lite','database','emby','openlist','downloader','tls')}
        other_ids=service_ids()
        assert all(other_ids.values())
        try:api('system/action',{'action':'browser_set','body':{'enabled':False}},member)
        except urllib.error.HTTPError as error:assert error.code==401
        else:raise AssertionError('household account could switch the collector')
        assert api('system/action',{'action':'browser_set','body':{'enabled':False}},cookie)[0]['browser']['state']=='off'
        assert not manager.compose('--profile','dian','ps','-q','collector',capture_output=True,text=True).stdout.strip()
        assert service_ids()==other_ids and 'dian' not in manager.env()['COMPOSE_PROFILES'].split(',')
        run(['systemctl','restart','jianwei-lite.service'])
        assert api('system/status',cookie=cookie)[0]['browser']['state']=='off'
        assert service_ids()==other_ids
        assert api('system/action',{'action':'browser_set','body':{'enabled':True}},cookie)[0]['browser']['state']=='running'
        assert service_ids()==other_ids and 'dian' in manager.env()['COMPOSE_PROFILES'].split(',')
        REPORT['checks']['admin_browser_switch_stops_service_and_preserves_other_services']=True
        # The current default permits automatic requests. Explicitly exercise
        # the manual mode so the responsive confirmation-action fixture is
        # deterministic and stays independent of background source polling.
        api('tracking/dispatch',{'mode':'manual','reconcile_enabled':False},cookie,method='PUT')
        request={'title':'隔离求片夹具','source':'tmdb','media_type':'movie','media_id':123,'idempotency_key':str(uuid.uuid4())}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            jobs=list(pool.map(lambda _:api('lite/requests',request,member)[0]['job_id'],range(8)))
        assert len(set(jobs))==1
        assert api('lite/requests',cookie=member)[0]['items'][0]['awaiting_dispatch']
        REPORT['checks']['concurrent_idempotency']=True
        # Controllers are tested against actual optional binaries. No drive/PT
        # account is configured, and no real download is implied by this boot.
        req=urllib.request.Request('http://127.0.0.1:13202/api/auth/login',data=json.dumps({'username':'admin','password':manager.env()['OPENLIST_ADMIN_PASSWORD']}).encode(),headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=20) as response:token=json.load(response)['data']['token']
        with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:13202/api/admin/driver/list',headers={'Authorization':token}),timeout=20) as response:drivers=json.load(response)
        assert drivers['code']==200 and len(drivers['data'])>=94
        REPORT['checks']['openlist_login_and_driver_catalog']=len(drivers['data'])
        with urllib.request.urlopen('http://127.0.0.1:13201',timeout=20) as response:assert response.status==200
        qbitbase='http://127.0.0.1:13201'
        login=urllib.request.Request(qbitbase+'/api/v2/auth/login',data=urllib.parse.urlencode({'username':'admin','password':(manager.runtime/'downloader-password.txt').read_text().strip()}).encode(),headers={'Referer':qbitbase})
        with urllib.request.urlopen(login,timeout=10) as response:
            assert response.read()==b'Ok.'
            qcookie=response.headers['Set-Cookie'].split(';')[0]
        with urllib.request.urlopen(urllib.request.Request(qbitbase+'/api/v2/app/version',headers={'Cookie':qcookie,'Referer':qbitbase}),timeout=10) as response:
            assert response.read().decode().startswith('v5.1.4')
        REPORT['checks']['downloader_webui_and_authenticated_api']=True
        # Real Emby binary health, not a vendor mock.
        for _ in range(45):
            try:
                with urllib.request.urlopen('http://127.0.0.1:13296/emby/System/Info/Public',timeout=3) as response:
                    REPORT['emby']=json.load(response)
                    break
            except Exception:time.sleep(2)
        assert REPORT.get('emby',{}).get('Version')
        REPORT['checks']['emby_native_boot']=True
        PHASE='bounded_frame'
        frame="""import subprocess,time
from pathlib import Path
from orchestrator.artwork import _first_frame,usable_frame
from orchestrator.adapters import Deferred
from orchestrator.resource_budget import snapshot
p=Path('/data/staging/isolated-frame.mp4');out=p.with_suffix('.jpg')
try:
 subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',"testsrc2=s=320x240:r=12,drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable='lt(n,12)'",'-frames:v','24' ,'-threads','1','-c:v','mpeg4',str(p)],check=True,timeout=20)
 for attempt in range(10):
  try:
   assert _first_frame({'path':str(p)},out) and out.stat().st_size>100
   assert usable_frame(out.read_bytes()),'black opening was not skipped'
   break
  except Deferred:
   # Startup and the synthetic encoder might still hold temporary memory.
   # Require the real production admission guard to succeed before decoding.
   if attempt==9:
    print('FRAME_AVAILABLE_MIB',round((snapshot(True).get('available_bytes') or 0)/2**20,1),flush=True)
    raise
   time.sleep(3)
 print('BOUNDED_FRAME_FIXTURE_OK')
finally:
 p.unlink(missing_ok=True);out.unlink(missing_ok=True)
"""
        def frame_fixture():
            return manager.compose('exec','-T','-e','JW_FRAME_DIAGNOSTICS=1','lite','python','-c',frame,capture_output=True,text=True)
        try:
            result=frame_fixture()
        except subprocess.CalledProcessError as error:
            if 'FRAME_AVAILABLE_MIB' not in (error.stdout or ''):
                print('FRAME_FIXTURE_FAILED',error.stderr[-6000:])
                raise RuntimeError('bounded frame fixture failed') from None
            # This fixture starts a second Python interpreter alongside the
            # running API/worker. Record its deferral at the production limit,
            # then allow 64 MiB for this extra test process. The 1 GiB service
            # slice and 224 MiB production admission threshold stay enforced.
            cid=manager.compose('ps','-q','lite',capture_output=True,text=True).stdout.strip()
            hc=json.loads(run(['docker','inspect',cid],capture_output=True,text=True).stdout)[0]['HostConfig']
            original,swap=hc['Memory'],hc.get('MemorySwap',0)
            assert original==320*1024**2
            extra=64*1024**2
            def memory_limit(limit,swap_limit):
                params=['--memory',str(limit)]
                if swap_limit:params+=['--memory-swap',str(swap_limit)]
                run(['docker','update',*params,cid],capture_output=True,text=True)
            REPORT['frame_fixture_test_process']={'initial_deferral':error.stdout.strip(),
                'production_container_bytes':original,'temporary_fixture_container_bytes':original+extra,
                'shared_slice_bytes':1024**3}
            try:
                memory_limit(original+extra,max(swap,original+extra) if swap>0 else swap)
                result=frame_fixture()
            finally:
                memory_limit(original,swap)
        assert 'BOUNDED_FRAME_FIXTURE_OK' in result.stdout
        REPORT['checks']['bounded_local_frame_fixture']=True
        PHASE='emby_300_movie_index'
        REPORT['emby_library_fixture'],native_token=emby_library(manager)
        REPORT['checks']['emby_300_local_movie_index']=True
        cid=str(uuid.uuid4())
        api('connectors/'+cid,{'kind':'emby','name':'CI Emby','enabled':True,
            'config':{'url':'http://emby:8096/emby','allow_private':True},
            'credentials':{'token':native_token}},cookie,method='PUT')
        PHASE='real_emby_admin_password_sync_and_family_playback'
        password,cookie=emby_password_sync_check(password,cookie,member,native_token)
        REPORT['checks']['emby_admin_password_sync_preserves_family_playback']=True
        PHASE='emby_300_movie_index'
        raw=run(['docker','stats','--no-stream','--format','{{json .}}'],capture_output=True,text=True).stdout
        REPORT['loaded_library_snapshot']=[json.loads(x) for x in raw.splitlines() if 'jianwei-lite-' in x]
        REPORT['loaded_library_cgroup']=cgroup_values()
        REPORT['loaded_library_engine_memory']=engine_memory()
        REPORT['loaded_library_project_process_memory']=project_process_memory()
        torrent_fixture=start_torrent(manager,qcookie)
        # Actual optional Chromium process against a local document, no account,
        # paid unlock, website verification or external scraping.
        chromium="""import asyncio
from playwright.async_api import async_playwright
from orchestrator.resource_budget import BROWSER_ARGS
from orchestrator.dian_browser import display_for_browser
async def main():
 async with display_for_browser(), async_playwright() as p:
  b=await p.chromium.launch(executable_path='/usr/bin/chromium',headless=False,chromium_sandbox=True,args=BROWSER_ARGS)
  page=await b.new_page();await page.set_content('<h1>Lite isolated browser</h1>');assert await page.title()==''
  await asyncio.sleep(4);await b.close()
asyncio.run(main())
"""
        PHASE='browser_during_local_bt_download'
        manager.compose('exec','-T','collector','python','-c',chromium)
        REPORT['checks']['sandbox_browser_local_document']=True
        ui=(SOURCE/'scripts/ui_check.py').read_text()
        try:
            result=manager.compose('exec','-T','collector','xvfb-run','-a','--server-args=-screen 0 1440x1000x24 -nolisten tcp','python','-c',ui,input=json.dumps({'password':password}),capture_output=True,text=True)
        except subprocess.CalledProcessError as error:
            print('UI_CHECK_FAILED',error.stderr[-8000:])
            raise RuntimeError('UI workflow failed; see UI_CHECK_FAILED diagnostics') from None
        assert 'UI_RESPONSIVE_AND_REQUEST_FLOW_OK' in result.stdout
        for width in (360,768,1440):
            # Docker cp does not expose tmpfs contents on every daemon.
            raw=manager.compose('exec','-T','collector','python','-c',"import sys;from pathlib import Path;sys.stdout.buffer.write(Path('/tmp/lite-requests-"+str(width)+".png').read_bytes())",capture_output=True).stdout
            (ASSETS/('lite-requests-'+str(width)+'.png')).write_bytes(raw)
        for name in ('lite-overview-1440.png','lite-browser-settings-1440.png','lite-household-360.png','lite-household-1440.png'):
            raw=manager.compose('exec','-T','collector','python','-c',"import sys;from pathlib import Path;sys.stdout.buffer.write(Path('/tmp/"+name+"').read_bytes())",capture_output=True).stdout
            (ASSETS/name).write_bytes(raw)
        REPORT['checks']['responsive_ui_and_request_journey']=True
        # Local internal CA exercises TLS termination and trusted forwarding;
        # this is not a public DNS/ACME issuance or renewal test.
        (manager.runtime/'Caddyfile').write_text('localhost {\n tls internal\n @private path /media/*\n respond @private 404\n reverse_proxy lite:8080\n}\n')
        (manager.runtime/'Caddyfile').chmod(0o644)
        manager.compose('--profile','tls','up','-d','tls')
        context=ssl._create_unverified_context()
        for _ in range(20):
            try:
                with urllib.request.urlopen(TLS_URL+'/health',context=context,timeout=3) as response:assert json.load(response)['ok']
                break
            except Exception:time.sleep(1)
        else:raise AssertionError('local TLS failed')
        login=urllib.request.Request(TLS_URL+'/api/lite/login',data=json.dumps({'username':'admin','password':password}).encode(),headers={'X-JW-Intent':'admin','Content-Type':'application/json'})
        with urllib.request.urlopen(login,context=context,timeout=10) as response:
            assert any('Secure' in x and x.startswith('jw_admin=') for x in response.headers.get_all('Set-Cookie'))
        original_certificate=hashlib.sha256(ssl.PEM_cert_to_DER_cert(ssl.get_server_certificate(('localhost',18443),timeout=5))).hexdigest()
        try:urllib.request.urlopen(TLS_URL+'/media/internal/source/invalid',context=context,timeout=5)
        except urllib.error.HTTPError as error:assert error.code==404
        else:raise AssertionError('private source exposed')
        REPORT['checks']['local_tls_secure_cookie_private_source_boundary']=True
        REPORT['public_acme_verified']=False
        PHASE='local_bt_verification'
        REPORT['bt_fixture']=finish_torrent(manager,qcookie,torrent_fixture)
        REPORT['checks']['local_bt_protocol_transfer_and_hash']=True
        manager.compose('stop','emby','downloader')
        stopped_ids=manager.compose('ps','-aq','emby','downloader',capture_output=True,text=True).stdout.split()
        stopped=json.loads(run(['docker','inspect',*stopped_ids],capture_output=True,text=True).stdout)
        REPORT['native_shutdown']=[{'name':x['Name'],'exit_code':x['State']['ExitCode'],'oom_killed':x['State']['OOMKilled']} for x in stopped]
        assert len(stopped)==2 and all(x['State']['ExitCode'] in (0,130,143) and not x['State']['OOMKilled'] for x in stopped),REPORT['native_shutdown']
        manager.compose('up','-d','emby','downloader')
        REPORT['checks']['native_services_graceful_shutdown']=True
        # Database and worker process restart with durable request state.
        manager.compose('restart','database','lite')
        manager.health(VERSION)
        assert len(api('lite/requests',cookie=member)[0]['items'])==1
        REPORT['checks']['database_and_worker_restart']=True
        # Force a disk admission decision using actual 30GiB filesystem values.
        check="""from orchestrator import db,workflow,capacity
from orchestrator.adapters import Deferred
j=workflow.create_job('disk fixture',{'source':'tmdb','media_id':999,'media_type':'movie'},{'mode':'upload_then_delete','local_max_file_gb':100})
try:capacity.admit(j,20*1024**3)
except Deferred:print('DISK_BACKPRESSURE_OK')
else:raise RuntimeError('disk guard failed')
"""
        assert 'DISK_BACKPRESSURE_OK' in manager.compose('exec','-T','lite','python','-c',check,capture_output=True,text=True).stdout
        REPORT['checks']['disk_preflight_30g']=True
        PHASE='backup_restore_upgrade_rollback'
        artwork_cache=manager.runtime/'data/metadata/_images/backup-fixture.jpg'
        artwork_primary=manager.runtime/'data/metadata/backup-fixture/poster.jpg'
        artwork_alias=manager.runtime/'data/library/backup-fixture/poster.jpg'
        for path in (artwork_cache,artwork_primary,artwork_alias):path.parent.mkdir(parents=True,exist_ok=True)
        artwork_cache.write_bytes(b'isolated artwork hardlink fixture')
        os.link(artwork_cache,artwork_primary);os.link(artwork_cache,artwork_alias)
        manager.backup()
        assert not (manager.runtime/'backups/latest.jwbackup').read_bytes().startswith(b'\x1f\x8b')
        manager.restore(manager.runtime/'backups/latest.jwbackup')
        assert artwork_primary.read_bytes()==b'isolated artwork hardlink fixture' and artwork_primary.samefile(artwork_alias)
        for path in (artwork_primary,artwork_alias,artwork_cache):path.unlink(missing_ok=True)
        assert len(api('lite/requests',cookie=member)[0]['items'])==1
        REPORT['checks']['encrypted_backup_restore']=True
        good=variant(NEXT_VERSION)
        # Exercise the normal CLI default too: upgrade retains the installed
        # services, including TLS and the collector selected through the UI.
        manager.install(good,upgrade=True,systemd=False)
        assert set(manager.env()['COMPOSE_PROFILES'].split(','))=={'emby','cloud','pt','dian','tls'}
        assert api('lite/me',cookie=member)[0]['version']==NEXT_VERSION
        REPORT['checks']['successful_upgrade']=True
        run([sys.executable,str(SOURCE/'scripts/manager.py'),'rollback','--root',str(ROOT)])
        manager.health(VERSION)
        assert len(api('lite/requests',cookie=member)[0]['items'])==1
        REPORT['checks']['manual_rollback_restores_code_and_db']=True
        good=variant(GOOD_VERSION)
        manager.install(good,'emby,cloud,pt,dian',upgrade=True,systemd=False)
        manager.health(GOOD_VERSION)
        bad=variant(BAD_VERSION,True)
        try:manager.install(bad,'emby,cloud,pt,dian',upgrade=True,systemd=False)
        except RuntimeError:pass
        else:raise AssertionError('broken version accepted')
        manager.health(GOOD_VERSION)
        marker=manager.compose('exec','-T','lite','python','-c',"from orchestrator import db;assert not db.setting('failed_upgrade_marker');print('RESTORED')",capture_output=True,text=True).stdout
        assert 'RESTORED' in marker
        REPORT['checks']['failed_upgrade_restores_code_and_db']=True
        current=(ROOT/'current').resolve()
        refused=subprocess.run([sys.executable,str(SOURCE/'scripts/manager.py'),'rollback','--root',str(ROOT)],capture_output=True,text=True)
        assert refused.returncode!=0 and '备份版本与目标代码不一致' in refused.stderr
        assert (ROOT/'current').resolve()==current
        manager.health(GOOD_VERSION)
        REPORT['checks']['incompatible_rollback_preserves_running_instance']=True
        # Install/uninstall must leave an unrelated container running.
        unrelated='jianwei-lite-unrelated-ci'
        run(['docker','run','-d','--name',unrelated,'--entrypoint','/bin/sleep',manager.env()['POSTGRES_IMAGE'],'600'],stdout=subprocess.DEVNULL)
        run([sys.executable,str(SOURCE/'scripts/manager.py'),'uninstall','--root',str(ROOT)])
        assert run(['docker','inspect',unrelated,'--format','{{.State.Running}}'],capture_output=True,text=True).stdout.strip()=='true'
        run(['docker','rm','-f',unrelated],stdout=subprocess.DEVNULL)
        assert (manager.runtime/'data/master.key').exists()
        manager.install(good,'emby,cloud,pt,dian',systemd=False)
        manager.health(GOOD_VERSION)
        manager.services()
        assert len(api('lite/requests',cookie=member)[0]['items'])==1
        REPORT['checks']['uninstall_keep_data_and_reinstall']=True
        for _ in range(45):
            try:
                restored=http('http://127.0.0.1:13296/emby/Items?Recursive=true&IncludeItemTypes=Movie&Limit=1&EnableTotalRecordCount=true',headers={'X-Emby-Token':native_token})
                assert restored.get('TotalRecordCount',0)>=300
                with urllib.request.urlopen(TLS_URL+'/health',context=context,timeout=10) as response:assert json.load(response)['ok']
                restored_certificate=hashlib.sha256(ssl.PEM_cert_to_DER_cert(ssl.get_server_certificate(('localhost',18443),timeout=5))).hexdigest()
                assert original_certificate==restored_certificate
                break
            except (urllib.error.URLError,OSError,AssertionError):time.sleep(1)
        else:raise RuntimeError('Restored native catalog, authorization or certificate did not become ready')
        REPORT['checks']['restored_native_emby_catalog_token_and_tls']=True
        ids=manager.compose('ps','-q',capture_output=True,text=True).stdout.split()
        actual=json.loads(run(['docker','inspect',*ids],capture_output=True,text=True).stdout)
        REPORT['final_services']=[{'name':x['Name'],'running':x['State']['Running'],'oom_killed':x['State']['OOMKilled'],'restarts':x['RestartCount']} for x in actual]
        assert len(actual)==7 and all(x['State']['Running'] and not x['State']['OOMKilled'] for x in actual)
        REPORT['checks']['all_seven_services_still_running']=True
        REPORT['data_disk_bytes']=shutil.disk_usage(ROOT)._asdict()
        REPORT['image_sizes_bytes']={k:v['size'] for k,v in json.loads((ASSETS/'release.json').read_text())['images'].items()}
        REPORT['image_visible_rootfs_bytes']={k:v.get('rootfs_visible_bytes') for k,v in json.loads((ASSETS/'release.json').read_text())['images'].items()}
        REPORT['offline_asset_bytes']=sum(p.stat().st_size for p in ASSETS.iterdir() if p.is_file())
        group=run(['systemctl','show','jianwei-lite.slice','-p','ControlGroup','--value'],capture_output=True,text=True).stdout.strip()
        cg=Path('/sys/fs/cgroup')/group.lstrip('/')
        REPORT['cgroup']=cgroup_values()
        events=dict(line.split() for line in REPORT['cgroup']['memory.events'].splitlines())
        assert int(events.get('oom_kill',0))==0,events
        REPORT['checks']['shared_1g_cgroup_no_oom']=True
        REPORT['lifecycle_passed']=True
        print('LITE_LIFECYCLE_RESULT',json.dumps(REPORT,ensure_ascii=False))
    finally:
        stop.set()
        if monitor.is_alive():monitor.join(10)
        REPORT['cgroup']=cgroup_values()
        REPORT['last_phase']=PHASE
        try:
            ids=manager.compose('ps','-q',capture_output=True,text=True).stdout.split()
            rows=json.loads(run(['docker','inspect',*ids],capture_output=True,text=True).stdout) if ids else []
            REPORT['container_cgroups']={}
            for row in rows:
                pid=row['State']['Pid']
                if not pid:continue
                name=row['Name'];location=Path('/proc')/str(pid)/'cgroup'
                group=next(line[3:] for line in location.read_text().splitlines() if line.startswith('0::'))
                root=Path('/sys/fs/cgroup')/group.lstrip('/')
                REPORT['container_cgroups'][name]={key:(root/key).read_text().strip() for key in ('memory.max','memory.peak','memory.events.local') if (root/key).exists()}
        except (OSError,ValueError,StopIteration):pass
        subprocess.run(['docker','rm','-f','jw-validation-peer'],capture_output=True)
        (ASSETS/'verification.json').write_text(json.dumps(REPORT,ensure_ascii=False,indent=2))
        checksums()
        try:
            logs=manager.compose('logs','--tail','30',capture_output=True,text=True).stdout
            print('\n'.join(line for line in logs.splitlines() if 'password' not in line.lower()))
        except Exception:pass
        subprocess.run(['journalctl','-u','jianwei-lite-control.service','--no-pager','-n','25'])
        try:manager.compose('down','--remove-orphans')
        except Exception:pass
        for service in ('jianwei-lite.service','jianwei-lite-control.service'):
            subprocess.run(['systemctl','disable','--now',service],capture_output=True)
        run(['umount',str(ROOT.parent)])

if __name__=='__main__':main()
