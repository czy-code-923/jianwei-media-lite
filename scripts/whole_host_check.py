"""Whole-host memory acceptance in a disposable KVM guest, never a remote VPS."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from build_release import checksums,hashfile
from load_check import PEER,bencode

SOURCE=Path(__file__).resolve().parents[1]

def run(args,**kwargs):return subprocess.run([str(x) for x in args],check=True,**kwargs)

def download(url,path):
    with urllib.request.urlopen(url,timeout=120) as response,path.open('wb') as out:shutil.copyfileobj(response,out)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--assets',type=Path,default=SOURCE/'dist');args=parser.parse_args()
    if not os.getenv('GITHUB_ACTIONS') or not Path('/dev/kvm').exists():raise RuntimeError('Requires an isolated Linux CI runner with KVM; no emulated CPU substitute')
    assets=args.assets.resolve();manifest=json.loads((assets/'release.json').read_text())
    result={'scope':'KVM whole guest, 1 vCPU, 30,000,000,000 byte virtual system disk, no swap; Ubuntu OS, Docker and all seven services included; external test driver and synthetic remote BT peer excluded',
            'source_commit':manifest['commit'],'probe_commit':run(['git','rev-parse','HEAD'],capture_output=True,text=True).stdout.strip(),'fixture':'300 synthetic local two-frame clips/local NFO; 64MiB synthetic BT payload; sandboxed browser; local TLS; no real suppliers/films/public ACME',
            'preparation':'OS packages, offline image import, initial installation and fixture preparation at 2GiB, then clean cold boots at 1/1.5/2GiB with a 1024MiB service slice; if its budget defers the browser at 2GiB, retain those failures and retest 1.5/2GiB with a 1536MiB slice; cold installation at 1GiB is not asserted','runs':{}}
    with tempfile.TemporaryDirectory(prefix='jianwei-lite-vm-') as temporary:
        work=Path(temporary);key=work/'id';known=work/'known_hosts';disk=work/'guest.qcow2'
        run(['ssh-keygen','-q','-t','ed25519','-N','','-f',key])
        base='https://cloud-images.ubuntu.com/releases/noble/release/'
        name='ubuntu-24.04-server-cloudimg-amd64.img'
        download(base+'SHA256SUMS',work/'SHA256SUMS')
        expected=next(line.split()[0] for line in (work/'SHA256SUMS').read_text().splitlines() if line.split()[-1].lstrip('*')==name)
        download(base+name,disk)
        if hashfile(disk)!=expected:raise ValueError('Ubuntu cloud image checksum mismatch')
        result['guest_image']={'url':base+name,'sha256':expected}
        run(['qemu-img','resize',disk,'30000000000'])
        public=key.with_suffix('.pub').read_text().strip()
        (work/'user-data').write_text('#cloud-config\nusers:\n  - name: liteci\n    sudo: ALL=(ALL) NOPASSWD:ALL\n    shell: /bin/bash\n    ssh_authorized_keys:\n      - '+public+'\nssh_pwauth: false\npackage_update: true\npackages: [docker.io, docker-compose-v2, apparmor, python3, openssl]\nwrite_files:\n  - path: /etc/jianwei-lite-disposable-vm\n    content: isolated-ci-only\nruncmd:\n  - [swapoff, -a]\n  - [systemctl, enable, --now, docker]\n  - [systemctl, disable, --now, apt-daily.timer, apt-daily-upgrade.timer]\n')
        (work/'meta-data').write_text('instance-id: jianwei-lite-isolated\nlocal-hostname: jianwei-lite-isolated\n')
        seed=work/'seed.iso'
        run(['genisoimage','-quiet','-output',seed,'-volid','cidata','-joliet','-rock',work/'user-data',work/'meta-data'])
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        ssh=['ssh','-i',str(key),'-p',str(port),'-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile='+str(known),'-o','ConnectTimeout=3','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=6','liteci@127.0.0.1']
        scp=['scp','-q','-i',str(key),'-P',str(port),'-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+str(known)]
        console=(work/'console.log').open('ab')
        def boot(mib):
            proc=subprocess.Popen(['qemu-system-x86_64','-enable-kvm','-cpu','host','-smp','1','-m',str(mib),'-drive','file='+str(disk)+',if=virtio,format=qcow2','-drive','file='+str(seed)+',media=cdrom,readonly=on','-nic','user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:'+str(port)+'-:22','-nographic','-no-reboot'],stdout=console,stderr=console)
            deadline=time.monotonic()+180
            while time.monotonic()<deadline:
                if proc.poll() is not None:raise RuntimeError('Disposable VM failed to boot')
                if subprocess.run(ssh+['true'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:return proc
                time.sleep(2)
            proc.terminate();proc.wait(timeout=15);raise RuntimeError('Disposable VM SSH not ready')
        def shutdown(proc):
            subprocess.run(ssh+['sudo poweroff'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=20)
            try:proc.wait(timeout=45)
            except subprocess.TimeoutExpired:proc.terminate();proc.wait(timeout=15)
        vm=boot(2048)
        peer=None
        try:
            run(ssh+['sudo cloud-init status --wait'],timeout=900)
            run(ssh+['sudo mkdir -p /srv/assets /srv/source && sudo chown liteci:liteci /srv/assets /srv/source'])
            selected=[assets/'release.json',assets/'SHA256SUMS',assets/manifest['source']]+[assets/x['archive'] for x in manifest['images'].values() if not x.get('external')]
            run(scp+selected+['liteci@127.0.0.1:/srv/assets/'],timeout=600)
            personal=work/'emby-personal.tar.gz'
            run([sys.executable,SOURCE/'scripts/manager.py','fetch-emby','--assets',assets,'--export-emby',personal],timeout=300)
            run(scp+[personal,'liteci@127.0.0.1:/home/liteci/emby-personal.tar.gz'],timeout=300)
            run(ssh+['sudo docker load -i /home/liteci/emby-personal.tar.gz && tar -xzf /srv/assets/'+manifest['source']+' -C /srv/source'],timeout=300)
            run(scp+[SOURCE/'scripts/whole_host_guest.py',SOURCE/'scripts/load_check.py','liteci@127.0.0.1:/srv/source/scripts/'])
            run(ssh+['sudo python3 /srv/source/scripts/whole_host_guest.py prepare'],timeout=600)
            shutdown(vm);vm=None
            piece=bytes(range(256))*1024
            info={b'name':b'fixture.bin',b'piece length':len(piece),b'length':64*1024**2,b'pieces':hashlib.sha1(piece).digest()*256,b'private':1}
            peer_script=work/'peer.py';peer_script.write_text(PEER.replace("('0.0.0.0',6881)","('127.0.0.1',6881)"))
            peer=subprocess.Popen([sys.executable,str(peer_script),hashlib.sha1(bencode(info)).hexdigest()],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            def probe_case(mib,label):
                nonlocal vm
                try:
                    vm=boot(mib)
                    run(ssh+['sudo python3 /srv/source/scripts/whole_host_guest.py probe'],timeout=480)
                    path=work/('guest-'+str(mib)+'.json')
                    run(scp+['liteci@127.0.0.1:/tmp/whole-host.json',path],timeout=30)
                    result['runs'][label]=json.loads(path.read_text())
                except (subprocess.SubprocessError,OSError,RuntimeError):result['runs'][label]={'passed':False,'error':'guest probe could not complete; no success inferred'}
                if vm is not None:shutdown(vm);vm=None
                (assets/'whole-host-verification.json').write_text(json.dumps(result,indent=2))
            for mib in (1024,1536,2048):probe_case(mib,str(mib))
            # A cold engine can charge mapped executable pages inside the
            # service slice, unlike a warm build host. If only its admission
            # budget prevents the browser, verify a larger slice explicitly;
            # retain the failed 1GiB-slice cases rather than relabeling them.
            base=result['runs']['2048']
            if not base.get('passed') and 'error' not in base and base.get('checks',{}).get('native_service_health') and not base.get('checks',{}).get('browser_admitted_and_completed'):
                vm=boot(2048)
                run(ssh+['sudo python3 /srv/source/scripts/manager.py resources --root /opt/jianwei-lite --resource-memory-mib 1536 --resource-cpus 1'],timeout=120)
                shutdown(vm);vm=None
                for mib in (1536,2048):probe_case(mib,str(mib)+'-group1536')
            checksums(assets)
            print('WHOLE_VM_RESULTS',json.dumps({k:{'passed':v.get('passed'),'checks':v.get('checks'),'idle_memory':v.get('idle_memory'),'oom_kill_since_boot':v.get('oom_kill_since_boot')} for k,v in result['runs'].items()}))
            if not any(v.get('passed') for k,v in result['runs'].items() if k.startswith('2048')):raise RuntimeError('Whole 2GiB guest acceptance did not pass')
        finally:
            if vm is not None:
                try:shutdown(vm)
                except Exception:vm.terminate()
            if peer is not None:peer.terminate();peer.wait(timeout=10)
            console.close()

if __name__=='__main__':main()
