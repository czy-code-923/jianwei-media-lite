"""Independent, bounded lanes so scans cannot starve queued media jobs."""
import threading,time
from concurrent.futures import ThreadPoolExecutor
from . import db,automation,queue_capacity

def report(key,error):
    # Error storage can fail in the same database outage that caused the task
    # failure. Observability must never terminate the dispatch/recovery loop.
    try:
        from .observability import error as record
        record(key,error)
    except Exception:
        print('queue_error',key,type(error).__name__,flush=True)

def business_activity():
    with db.tx() as c:
        return {key:c.execute('SELECT count(*) AS n FROM '+table+' WHERE lease_until>now()').fetchone()['n']
                for key,table in [('workflow_concurrency','jobs'),('recognition_concurrency','resource_automation'),('transfer_concurrency','feed_entries')]}


def stage_activity():
    with db.tx() as c:
        jobs=c.execute("""SELECT state,count(*) AS count FROM jobs WHERE lease_until>now()
           AND archived_at IS NULL GROUP BY state""").fetchall()
        scan=c.execute('SELECT count(*) AS count FROM index_cursors WHERE lease_until>now()').fetchone()['count']
        recognition=c.execute("SELECT count(*) AS count FROM resource_automation WHERE state='running' AND lease_until>now()").fetchone()['count']
        feeds=c.execute('SELECT count(*) AS count FROM feed_entries WHERE lease_until>now()').fetchone()['count']
    counts={row['state']:row['count'] for row in jobs}
    return {'searching':counts.get('searching',0),'recognition':recognition+counts.get('verifying',0),
            'importing':counts.get('importing',0)+counts.get('scraping',0),'downloading':counts.get('downloading',0),
            'transfer':counts.get('uploading',0)+feeds,'scanning':scan,'other':sum(count for state,count in counts.items()
              if state not in ('searching','verifying','importing','scraping','downloading','uploading'))}


class Lanes:
    def __init__(self):
        self.pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='intake')
        self.running={}

    def tick(self,owner):
        from . import workflow,recognition,feeds
        cfg=automation.settings();self.capacity=queue_capacity.decision(cfg);limits=self.capacity['effective']
        self.effective=limits
        manual=db.system()['paused'] or not automation.in_window(cfg)
        def job():
            return workflow.work_once(owner,manual_only=manual,foreground_only=True) or workflow.work_once(owner,manual_only=manual)
        def transfer():
            return feeds.transfer_one(manual_only=manual,foreground_only=True) or feeds.transfer_one(manual_only=manual)
        actions={'workflow_concurrency':job,
                 'recognition_concurrency':lambda:recognition.one(manual_only=manual),
                 'transfer_concurrency':transfer}
        for name,old in list(self.running.items()):
            if not old.done():continue
            try:old.result()
            except Exception as error:
                report(name[0],error)
            del self.running[name]
        # Rotate admission across the classes so one available slot cannot
        # be permanently monopolized by a backlog in another class.
        order=list(actions)
        offset=getattr(self,'offset',0)
        self.offset=(offset+1)%len(order)
        total=self.capacity['effective_total']
        for slot in range(max(limits.values())):
            for key in order[offset:]+order[:offset]:
                if len(self.running)>=total:break
                name=key,slot
                count=sum(kind==key for kind,_ in self.running)
                if slot>=limits[key] or count>=limits[key] or name in self.running:continue
                self.running[name]=self.pool.submit(actions[key])
        return {key:sum(1 for (kind,_),f in self.running.items() if kind==key and not f.done()) for key in actions}

def start(owner):
    stop=threading.Event()
    def run():
        lanes=Lanes();last=0
        try:
            while not stop.is_set():
                try:
                    active=lanes.tick(owner)
                    if time.monotonic()-last>=10:
                        db.save_setting('queue_activity',{'at':int(time.time()),'running':business_activity(),'threads':active,**lanes.capacity});last=time.monotonic()
                except Exception as error:
                    report('queue-lanes',error)
                stop.wait(2)
        finally:lanes.pool.shutdown(wait=True)
    thread=threading.Thread(target=run,name='queue-dispatch',daemon=True);thread.start()
    return stop,thread
