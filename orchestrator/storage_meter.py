"""Local, rebuildable file accounting. Only the low priority worker opens SQLite.

The web process publishes a snapshot by reference. File writers only enqueue
paths, never perform SQL or walk directories. Nothing here authorizes deletion.
"""
from collections import OrderedDict
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time

from . import config

MAX_DIRTY = 8192
RECONCILE = 24 * 3600
BATCH = 256
_current = None


def _empty():
    return dict(allocated=0,logical=0,files=0,unique_files=0,size=0,bounded=False,
                artwork_bytes=dict(poster=0,backdrop=0,episode=0,other=0),
                reclaimable_cache_bytes=0)


def _change(report,rows,sign):
    if not rows:return
    report['files']+=sign*len(rows)
    report['logical']+=sign*sum(row[2] for row in rows)
    report['unique_files']+=sign
    # The metadata original wins over a library alias and a cache link.
    name,_,size,blocks,priority,role,links=min(rows,key=lambda row:(row[4],row[0]))
    report['allocated']+=sign*blocks
    report['size']+=sign*size
    if priority==2 and links==1 and len(rows)==1:
        report['reclaimable_cache_bytes']+=sign*blocks
    elif role:
        report['artwork_bytes'][role]+=sign*blocks


def _record(name,info):
    from .lite_storage import artwork_role,IMAGE_EXTENSIONS
    from .media import VIDEO,DISC_IMAGES
    ext=os.path.splitext(name)[1].lower()
    if not stat.S_ISREG(info.st_mode) or ext in VIDEO or ext in DISC_IMAGES:return
    if ext in ('.tmp','.compact','.image-link'):return
    priority=2 if name.startswith('metadata/_images/') else int(name.startswith('library/'))
    role=artwork_role(name.rsplit('/',1)[-1]) if ext in IMAGE_EXTENSIONS else ''
    inode=f'{info.st_dev:x}:{info.st_ino:x}' if info.st_ino else 'path:'+name
    return (name,inode,info.st_size,getattr(info,'st_blocks',(info.st_size+511)//512)*512,
            priority,role,info.st_nlink)


def _open(file):
    if file.is_symlink():raise ValueError('unsafe meter file')
    c=sqlite3.connect(file,timeout=2)
    c.execute('PRAGMA cache_size=-2048')
    c.execute('PRAGMA temp_store=FILE')
    return c


def _save(c,report):
    report['measured_at']=time.time()
    c.execute('INSERT OR REPLACE INTO totals VALUES (1,?)',(json.dumps(report),))


def _read(c):
    return json.loads(c.execute('SELECT report FROM totals WHERE id=1').fetchone()[0])


def _insert(c,rows):
    c.executemany('INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?)',rows)


class Meter:
    def __init__(self,root):
        self.root=root
        self.cache=root/'cache'
        self.file=self.cache/'usage-v1.sqlite'
        self.lock=threading.Lock()
        self.dirty=OrderedDict()
        self.overflow=False
        self.report=None
        self.checking=True
        self.failed=False
        self.processed=0
        self.last_check=0

    def notify(self,path,tree=False):
        try:name=path.absolute().relative_to(self.root).as_posix()
        except ValueError:return
        if not name.startswith(('metadata/','library/')) or '..' in name.split('/'):return
        if tree:name+='/'
        with self.lock:
            if len(self.dirty)>=MAX_DIRTY and name not in self.dirty:
                self.overflow=True
                return
            self.dirty[name]=None

    def snapshot(self):
        state={'checking':self.checking,'pending':len(self.dirty)+int(self.overflow),'failed':self.failed,
               'processed':self.processed,'incremental':True}
        report=self.report
        return (report or {'pending_initial':True})|state

    def _stat(self,name):
        path=self.root/name
        try:
            if any(p.is_symlink() for p in path.parents if p!=self.root and p.is_relative_to(self.root)):return
            return _record(name,path.lstat())
        except (FileNotFoundError,NotADirectoryError):return

    def build(self,pause):
        """Produce a replacement off to the side. Concurrent writes stay queued."""
        from .lite_storage import measured_files,file_info
        self.checking=True
        self.processed=0
        with self.lock:
            self.dirty.clear()
            self.overflow=False
        self.cache.mkdir(mode=0o700,exist_ok=True)
        if self.cache.is_symlink():raise ValueError('unsafe cache directory')
        temp=self.file.with_suffix('.building')
        temp.unlink(missing_ok=True)
        with closing(_open(temp)) as c:
            c.execute('PRAGMA journal_mode=OFF')
            c.execute('PRAGMA synchronous=OFF')
            c.execute('CREATE TABLE files(name TEXT UNIQUE,inode TEXT,size INTEGER,blocks INTEGER,priority INTEGER,role TEXT,links INTEGER)')
            c.execute('CREATE TABLE totals(id INTEGER PRIMARY KEY,report TEXT)')
            # Insert in directory order and let SQLite externally sort inode keys.
            batch=[]
            for start in ('metadata','library'):
                base=self.root/start
                if base.is_symlink():raise ValueError('unsafe media root')
                for entry in measured_files(base):
                    try:info=file_info(entry)
                    except FileNotFoundError:continue
                    row=_record(Path(entry.path).relative_to(self.root).as_posix(),info)
                    if row:batch.append(row)
                    if len(batch)>=BATCH:
                        _insert(c,batch)
                        self.processed+=len(batch)
                        batch.clear()
                        pause()
            _insert(c,batch)
            self.processed+=len(batch)
            pause()
            c.execute('CREATE INDEX objects ON files(inode)')
            report=_empty()
            group=[]
            for n,row in enumerate(c.execute('SELECT * FROM files ORDER BY inode')):
                if group and group[0][1]!=row[1]:
                    _change(report,group,1)
                    group=[]
                group.append(row)
                if n%1024==0:pause()
            _change(report,group,1)
            report['checked_at']=time.time()
            _save(c,report)
            c.commit()
        os.replace(temp,self.file)
        self.report=report
        self.checking=False
        self.failed=False
        self.last_check=time.monotonic()

    def apply(self,c):
        """Re-stat the final state, including surviving links of replaced inodes."""
        with self.lock:
            names=[self.dirty.popitem(last=False)[0] for _ in range(min(len(self.dirty),BATCH))]
        if not names:return
        try:
            records={}
            for name in names:
                if name.endswith('/'):
                    children=c.execute('SELECT name FROM files WHERE name>=? AND name<? LIMIT ?',
                                       (name,name[:-1]+'0',MAX_DIRTY+1)).fetchall()
                    if len(children)>MAX_DIRTY:
                        self.overflow=True
                        return
                    for child, in children:self.notify(self.root/child)
                else:records[name]=self._stat(name)
            if not records:return
            with c:
                report=_read(c)
                affected={row[1] for row in records.values() if row}
                for name in records:
                    old=c.execute('SELECT inode FROM files WHERE name=?',(name,)).fetchone()
                    if old:affected.add(old[0])
                for inode in affected:
                    group=c.execute('SELECT * FROM files WHERE inode=?',(inode,)).fetchall()
                    _change(report,group,-1)
                    for row in group:
                        if row[0] not in records:
                            # Refresh the link count when an image loses its last alias.
                            other=self._stat(row[0])
                            if other and other[1]!=inode:
                                self.notify(self.root/row[0])
                            else:records[row[0]]=other
                c.executemany('DELETE FROM files WHERE name=?',((key,) for key in records))
                _insert(c,(row for row in records.values() if row))
                for inode in affected:
                    group=c.execute('SELECT * FROM files WHERE inode=?',(inode,)).fetchall()
                    _change(report,group,1)
                _save(c,report)
            self.report=report
            self.failed=False
        except Exception:
            for name in names:self.notify(self.root/name,tree=name.endswith('/'))
            raise

    def run(self,stop):
        from . import background_budget
        if hasattr(os,'nice'):
            try:os.nice(12)
            except OSError:pass
        next_test=0
        delay=.02
        def pause():
            nonlocal next_test,delay
            if stop.wait(delay):raise InterruptedError
            while time.monotonic()>=next_test:
                if not background_budget.playback_active():
                    # Sustained I/O pressure must not permanently starve the ledger.
                    delay=.45 if background_budget.io_pressure() else .02
                    next_test=time.monotonic()+2
                    break
                if stop.wait(5):raise InterruptedError
        if self.file.is_file() and not self.cache.is_symlink():
            try:
                with closing(_open(self.file)) as c:self.report=_read(c)
            except (OSError,sqlite3.Error,ValueError,TypeError):pass
        if stop.wait(5):return
        while not stop.is_set():
            try:
                pause()
                if self.overflow or not self.last_check or time.monotonic()-self.last_check>=RECONCILE:
                    self.build(pause)
                with closing(_open(self.file)) as c:
                    while not stop.wait(1):
                        if self.overflow or time.monotonic()-self.last_check>=RECONCILE:break
                        if self.dirty:
                            pause()
                            self.apply(c)
            except InterruptedError:return
            except Exception as error:
                self.failed=True
                self.last_check=0
                print('storage_meter_error',type(error).__name__,flush=True)
                if stop.wait(60):return


def start(stop):
    global _current
    _current=Meter(config.ROOT)
    thread=threading.Thread(target=_current.run,args=(stop,),name='lite-meter',daemon=True)
    thread.start()
    return thread


def snapshot():
    meter=_current
    if meter and meter.root==config.ROOT:return meter.snapshot()


def changed(path):
    meter=_current
    if meter and meter.root==config.ROOT:meter.notify(path)


def removed_tree(path):
    meter=_current
    if meter and meter.root==config.ROOT:meter.notify(path,tree=True)


def unlink(path,**kwargs):
    path.unlink(**kwargs)
    changed(path)
