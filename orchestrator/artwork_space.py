"""Replace oversized managed JPEGs while preserving every artwork path."""
import os
import stat
import time
import uuid
from pathlib import Path

from . import storage_meter
from . import artwork, background_budget, config


def signature(info):
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns


def groups():
    links={}
    for folder in ('metadata','library'):
        root=config.ROOT/folder
        for parent,dirs,files in os.walk(root,followlinks=False):
            dirs[:]=[d for d in dirs if not (Path(parent)/d).is_symlink()]
            for name in files:
                if not name.lower().endswith('.jpg'):continue
                path=Path(parent)/name
                try:info=path.lstat()
                except FileNotFoundError:continue
                if not stat.S_ISREG(info.st_mode):continue
                key=info.st_dev,info.st_ino
                if key not in links:links[key]=(info,[])
                links[key][1].append(path)
    return links.values()


def candidate(info,paths):
    if len(paths)!=info.st_nlink or info.st_size<=112*1024:return False
    if time.time()-info.st_mtime<120:return False
    return all('history' not in p.parts and not any(part.startswith('library-covers') for part in p.parts) for p in paths)


def replace(info,paths):
    for path in paths:
        if signature(path.lstat())!=signature(info):return 0
    content=artwork.jpeg(paths[0].read_bytes())
    if len(content)>=info.st_size*0.85:return 0
    temp=paths[0].with_name('.'+uuid.uuid4().hex+'.compact')
    try:
        with temp.open('xb') as output:
            output.write(content);output.flush();os.fsync(output.fileno())
        os.chmod(temp,stat.S_IMODE(info.st_mode))
        if hasattr(os,'chown'):os.chown(temp,info.st_uid,info.st_gid)
        for path in paths:
            if signature(path.lstat())!=signature(info):return 0
        for path in paths:
            if signature(path.lstat())!=signature(info):return 0
            target=path.with_name('.'+uuid.uuid4().hex+'.compact')
            try:
                os.link(temp,target);os.replace(target,path)
                storage_meter.changed(path)
            finally:target.unlink(missing_ok=True)
        current=temp.stat()
        return max(0,getattr(info,'st_blocks',(info.st_size+511)//512)*512-
                   getattr(current,'st_blocks',(current.st_size+511)//512)*512)
    finally:temp.unlink(missing_ok=True)


def compact(limit=0):
    """One bounded process, skipping active playback and changing files."""
    replaced=freed=skipped=processed=0
    for info,paths in groups():
        if not candidate(info,paths):continue
        if limit and processed>=limit or background_budget.playback_active():break
        processed+=1
        try:saved=replace(info,paths)
        except (OSError,ValueError):skipped+=1;continue
        if saved:freed+=saved;replaced+=1
    return {'groups':replaced,'allocated_bytes_freed':freed,'skipped':skipped}
