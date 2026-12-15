"""Build small, memory-mapped mainland province tables from pinned IP data."""
import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from orchestrator.region_format import compact

REV='5244ebad081e9f32b2113bc08e980489f0e6c6fe'
BASE='https://raw.githubusercontent.com/lionsoul2014/ip2region/'+REV+'/'
INPUTS={
    'data/ipv4_source.txt':'5dd91debec0705650507922856d26aacee299e5d735f3a378325acbd89b7b7cf',
    'data/ipv6_source.txt':'edf8debc9b328073581bfa029795e668a8c63a8b40374983b1253854097797e9',
    'LICENSE.md':'4416735adc725546aea1d352879eac20932e76bc3050a4c81ec9fa6a3a3a125c',
}


def build(source,output,provinces):
    output.mkdir(parents=True,exist_ok=True)
    mapped={}
    for name,digest in INPUTS.items():
        path=source/Path(name).name
        if not path.is_file():
            with urllib.request.urlopen(BASE+name,timeout=60) as upstream,path.open('wb') as target:
                shutil.copyfileobj(upstream,target,1024**2)
        with path.open('rb') as stream:
            if hashlib.file_digest(stream,'sha256').hexdigest()!=digest:raise ValueError('IP2Region source checksum mismatch: '+name)
        mapped[path.name]=path
    for family in (4,6):
        target=output/f'ip2region-v3.15.0-v{family}.bin'
        with mapped[f'ipv{family}_source.txt'].open(encoding='utf-8') as rows:
            written=compact(rows,target,family,provinces)
        print(f'{target.name}: {written} ranges, {target.stat().st_size} bytes')
    shutil.copyfile(mapped['LICENSE.md'],output/'IP2REGION-LICENSE.md')
    (output/'IP2REGION-NOTICE.txt').write_text('IP2Region, Copyright (c) lionsoul2014 and contributors. Apache-2.0.\nMainland province subset with merged ranges, derived from '+BASE+'data/.\n',encoding='utf-8')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--source',type=Path,help='Local copy of upstream sources; download missing files from the fixed revision')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    provinces=json.loads((Path(__file__).resolve().parents[1]/'orchestrator/playback_provinces.json').read_text(encoding='utf-8'))
    with tempfile.TemporaryDirectory() as work:build(args.source or Path(work),args.output,provinces)
