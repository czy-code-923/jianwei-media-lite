"""Verify and refresh offline IPv4/IPv6 data from the official upstream."""
import hashlib
import json
import os
import re
import shutil
import tempfile
import time

import httpx

from . import config, db
from .region_format import compact

UPSTREAM='https://api.github.com/repos/lionsoul2014/ip2region'
RAW='https://raw.githubusercontent.com/lionsoul2014/ip2region/'
SHA=re.compile(r'[a-f0-9]{40}')
MAX_BYTES=110*1024**2


def manifest():
    try:
        value=json.loads((config.ROOT/'geo'/'current.json').read_text(encoding='utf8'))
        if re.fullmatch(r'upstream-[a-f0-9]{20}',value['directory']):
            return value
    except (OSError,ValueError,TypeError,KeyError):
        pass
    return {}


def raw_verified(client,revision,name,work):
    details=client.get(f'{UPSTREAM}/contents/{name}',params={'ref':revision})
    details.raise_for_status()
    entry=details.json()
    size,sha=entry['size'],entry['sha']
    if not isinstance(size,int) or not 0<size<=MAX_BYTES or not SHA.fullmatch(sha):
        raise ValueError('GitHub returned unexpected region data metadata')
    digest=hashlib.sha1(f'blob {size}\0'.encode(),usedforsecurity=False)
    actual=0
    with work.open('wb') as dest,client.stream('GET',RAW+revision+'/'+name) as received:
        received.raise_for_status()
        for chunk in received.iter_bytes(256*1024):
            actual+=len(chunk)
            if actual>size:raise ValueError('IP source exceeded expected size')
            dest.write(chunk)
            digest.update(chunk)
    if actual!=size or digest.hexdigest()!=sha:raise ValueError('IP source checksum mismatch')


def refresh(provinces,version):
    geo=config.ROOT/'geo'
    geo.mkdir(parents=True,exist_ok=True)
    if shutil.disk_usage(geo).free<256*1024**2:raise ValueError('Offline IP update requires 256 MiB free')
    with httpx.Client(timeout=httpx.Timeout(20,connect=5),trust_env=False,follow_redirects=False,
                      headers={'Accept':'application/vnd.github+json','User-Agent':'Jianwei-Media-Lite-region'}) as client:
        revisions={}
        dates={}
        for family in (4,6):
            name=f'data/ipv{family}_source.txt'
            res=client.get(UPSTREAM+'/commits',params={'path':name,'per_page':1})
            res.raise_for_status()
            value=res.json()[0]
            sha=value['sha']
            if not SHA.fullmatch(sha):raise ValueError('Invalid IP source revision')
            revisions[str(family)]=sha
            dates[str(family)]=value['commit']['committer']['date']
        directory='upstream-'+hashlib.sha256(''.join(revisions.values()).encode()).hexdigest()[:20]
        if manifest().get('directory')==directory and all((geo/directory/f'{version}-v{family}.bin').is_file() for family in (4,6)):
            return manifest()
        with tempfile.TemporaryDirectory(prefix='.refresh-',dir=geo) as folder:
            from pathlib import Path
            stage=Path(folder)
            tables=stage/'tables';tables.mkdir()
            counts={}
            for family in (4,6):
                source=stage/'source'
                raw_verified(client,revisions[str(family)],f'data/ipv{family}_source.txt',source)
                with source.open(encoding='utf8') as rows:
                    counts[str(family)]=compact(rows,tables/f'{version}-v{family}.bin',family,provinces)
                source.unlink()
            raw_verified(client,revisions['4'],'LICENSE.md',tables/'IP2REGION-LICENSE.md')
            (tables/'IP2REGION-NOTICE.txt').write_text('Derived from lionsoul2014/ip2region. Apache-2.0. Upstream revisions: '+json.dumps(revisions),encoding='utf8')
            value={'directory':directory,'revisions':revisions,'source_dates':dates,'ranges':counts,'installed_at':int(time.time())}
            if not (geo/directory).exists():os.replace(tables,geo/directory)
            pointer=stage/'current.json'
            pointer.write_text(json.dumps(value),encoding='utf8')
            os.replace(pointer,geo/'current.json')
    for old in geo.glob('upstream-*'):
        if old.name!=directory and re.fullmatch(r'upstream-[a-f0-9]{20}',old.name) and old.is_dir() and not old.is_symlink():
            shutil.rmtree(old)
    return value


def one():
    from . import playback_regions
    from .background_budget import busy
    options=playback_regions.policy()
    state=db.setting('region_update_status',{})
    now=int(time.time())
    requested=db.setting('region_update_requested',0)>state.get('checked_at',0)
    if not requested and (not options['auto_update'] or now<state.get('next_at',0)):
        return
    if busy():return
    try:
        refresh(playback_regions.PROVINCES,playback_regions.VERSION)
        state={'checked_at':now,'next_at':now+30*86400,'status':'current'}
    except (httpx.HTTPError,OSError,KeyError,IndexError,TypeError,ValueError):
        state={'checked_at':now,'next_at':now+86400,'status':'failed'}
    db.save_setting('region_update_status',state)
