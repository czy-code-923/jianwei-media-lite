"""Disposable QEMU guest probe. Never run against an existing installation."""
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from manager import Manager,run
from load_check import http,emby_library,start_torrent,finish_torrent,qbit

ROOT=Path('/opt/jianwei-lite')
OUT=Path('/tmp/whole-host.json')
REPORT={'scope':'whole disposable VM: OS, Docker, all seven services, host controller and this probe; external synthetic BT peer excluded',
        'real_provider_acceptance':False,'public_acme_verified':False,'samples':[],'checks':{}}

def memory():
    return {k:int(v.split()[0])*1024 for k,v in (x.split(':',1) for x in Path('/proc/meminfo').read_text().splitlines()) if k in ('MemTotal','MemAvailable','SwapTotal','SwapFree','Cached','SReclaimable','AnonPages')}

def sample(stop):
    while not stop.wait(1):REPORT['samples'].append({'at':time.time(),'memory':memory()})

def services(manager):
    ids=manager.compose('ps','-aq',capture_output=True,text=True).stdout.split()
    values=json.loads(run(['docker','inspect',*ids],capture_output=True,text=True).stdout)
    return [{'name':v['Name'],'running':v['State']['Running'],'oom_killed':v['State']['OOMKilled'],'restarts':v['RestartCount']} for v in values]

def main():
    if not Path('/etc/jianwei-lite-disposable-vm').exists():raise RuntimeError('Only the marked disposable VM may run this probe')
    manager=Manager(ROOT)
    version=json.loads(Path('/srv/assets/release.json').read_text())['version']
    if sys.argv[1]=='prepare':
        manager.install(Path('/srv/assets'),'emby,cloud,pt,dian',systemd=True,resource_memory_mib=1024,resource_cpus=1)
        (manager.runtime/'Caddyfile').write_text('localhost {\n tls internal\n @private path /media/*\n respond @private 404\n reverse_proxy lite:8080\n}\n')
        (manager.runtime/'Caddyfile').chmod(0o644)
        manager.save_env(manager.env()|{'COMPOSE_PROFILES':'emby,cloud,pt,dian,tls','JW_TLS_HTTP_PUBLISH':'127.0.0.1:18480','JW_TLS_HTTPS_PUBLISH':'127.0.0.1:18443'})
        manager.compose('up','-d')
        for _ in range(90):
            try:http('http://127.0.0.1:13296/emby/System/Info/Public');break
            except Exception:time.sleep(2)
        fixture,token=emby_library(manager)
        (manager.runtime/'ci-native-token').write_text(token);(manager.runtime/'ci-native-token').chmod(0o600)
        print('VM_PREPARED',fixture['indexed_movies'])
        return
    os.environ['JW_HEALTH_ATTEMPTS']='1'
    stop=threading.Event();monitor=threading.Thread(target=sample,args=(stop,),daemon=True);monitor.start()
    try:
        REPORT['memory_at_start']=memory()
        REPORT['cpu_count']=os.cpu_count()
        REPORT['checks']['no_swap']=memory()['SwapTotal']==0
        REPORT['checks']['native_service_health']=False
        deadline=time.monotonic()+120
        while time.monotonic()<deadline:
            if any(line.startswith('oom_kill ') and int(line.split()[1])>0 for line in Path('/proc/vmstat').read_text().splitlines()):
                raise RuntimeError('whole guest OOM during cold startup; this memory tier cannot pass')
            try:
                manager.health(version)
                with urllib.request.urlopen('http://127.0.0.1:13296/emby/System/Info/Public',timeout=3) as response:assert json.load(response)['Version']=='4.10.3.0'
                break
            except Exception:time.sleep(2)
        else:raise RuntimeError('native services not healthy after cold boot')
        time.sleep(30)
        group=run(['systemctl','show','jianwei-lite.slice','-p','ControlGroup','--value'],capture_output=True,text=True).stdout.strip()
        REPORT['service_group_memory_max_bytes']=int((Path('/sys/fs/cgroup')/group.lstrip('/')/'memory.max').read_text())
        REPORT['idle_memory']=memory()
        REPORT['checks']['native_service_health']=True
        token=(manager.runtime/'ci-native-token').read_text()
        count=http('http://127.0.0.1:13296/emby/Items?Recursive=true&IncludeItemTypes=Movie&Limit=1&EnableTotalRecordCount=true',headers={'X-Emby-Token':token})['TotalRecordCount']
        REPORT['checks']['native_300_movie_index']=count>=300
        op=http('http://127.0.0.1:13202/api/auth/login',{'username':'admin','password':manager.env()['OPENLIST_ADMIN_PASSWORD']})
        drivers=http('http://127.0.0.1:13202/api/admin/driver/list',headers={'Authorization':op['data']['token']})
        REPORT['checks']['openlist_94_drivers']=len(drivers['data'])>=94
        base='http://127.0.0.1:13201'
        req=urllib.request.Request(base+'/api/v2/auth/login',data=urllib.parse.urlencode({'username':'admin','password':(manager.runtime/'downloader-password.txt').read_text().strip()}).encode(),headers={'Referer':base})
        with urllib.request.urlopen(req,timeout=20) as response:
            assert response.read()==b'Ok.';cookie=response.headers['Set-Cookie'].split(';')[0]
        REPORT['checks']['qbit_native_login']=True
        context=ssl._create_unverified_context()
        try:
            with urllib.request.urlopen('https://localhost:18443/health',context=context,timeout=20) as response:REPORT['checks']['local_tls']=json.load(response)['ok']
        except (OSError,ValueError):REPORT['checks']['local_tls']=False
        # Each run is a new download, rather than rechecking a cached payload.
        qbit(cookie,'torrents/delete',{'hashes':'all','deleteFiles':'true'})
        time.sleep(2)
        torrent=start_torrent(manager,cookie,external_peer='10.0.2.2:6881')
        chromium="""import asyncio,json
from playwright.async_api import async_playwright
from orchestrator.resource_budget import BROWSER_ARGS,heavy_lane,snapshot,ResourceBusy
from orchestrator.dian_browser import display_for_browser
async def main():
 try:
  with heavy_lane(416):
   async with display_for_browser(), async_playwright() as p:
    b=await p.chromium.launch(executable_path='/usr/bin/chromium',headless=False,chromium_sandbox=True,args=BROWSER_ARGS)
    page=await b.new_page();await page.goto('http://lite:8080');assert await page.title()
    await asyncio.sleep(8);await b.close()
  print('BROWSER_ADMITTED_AND_COMPLETED')
 except ResourceBusy:print('BROWSER_DEFERRED_FOR_MEMORY',json.dumps(snapshot()))
asyncio.run(main())
"""
        result=manager.compose('exec','-T','collector','python','-c',chromium,capture_output=True,text=True)
        REPORT['browser_result']=result.stdout.strip()[-1200:]
        REPORT['checks']['browser_admitted_and_completed']='BROWSER_ADMITTED_AND_COMPLETED' in result.stdout
        REPORT['bt_fixture']=finish_torrent(manager,cookie,torrent)
        REPORT['checks']['real_64mib_bt_hash']=REPORT['bt_fixture']['sha256_verified']
        REPORT['final_services']=services(manager)
        REPORT['checks']['all_seven_running']=len(REPORT['final_services'])==7 and all(x['running'] and not x['oom_killed'] and x['restarts']==0 for x in REPORT['final_services'])
        if memory()['MemTotal']<1100*1024**2 and hasattr(manager,'set_browser'):
            before=memory()
            manager.set_browser(False)
            time.sleep(8)
            after=memory()
            active=manager.compose('ps','--services','--status','running',capture_output=True,text=True).stdout.split()
            assert set(active)=={'lite','emby','database','openlist','downloader','tls'},active
            manager.health(version)
            REPORT['collector_off']={'before':before,'after':after,'running':active}
            manager.set_browser(True)
    except Exception as error:
        # Do not include raw authenticated requests or native tokens in artifacts.
        REPORT['error_type']=type(error).__name__
        REPORT['error']=str(error)[:250] if not isinstance(error,subprocess.CalledProcessError) else 'disposable guest command failed'
    finally:
        stop.set();monitor.join(timeout=5)
        REPORT['oom_kill_since_boot']=int(next(x.split()[1] for x in Path('/proc/vmstat').read_text().splitlines() if x.startswith('oom_kill ')))
        REPORT['checks']['whole_host_no_oom']=REPORT['oom_kill_since_boot']==0
        fs=os.statvfs('/');REPORT['root_disk']={'total':fs.f_blocks*fs.f_frsize,'available':fs.f_bavail*fs.f_frsize}
        REPORT['passed']=bool(REPORT['checks']) and all(REPORT['checks'].values()) and 'error' not in REPORT
        OUT.write_text(json.dumps(REPORT,indent=2))
        print('WHOLE_HOST_RESULT',json.dumps({k:v for k,v in REPORT.items() if k not in ('samples','browser_result')}))

if __name__=='__main__':main()
