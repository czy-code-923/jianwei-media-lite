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
                for key,table in [('workflow_concurrency','job_workset'),('recognition_concurrency','resource_automation'),('transfer_concurrency','feed_entries')]}


def stage_activity():
    with db.tx() as c:
        return c.execute("""SELECT count(*) FILTER (WHERE state='searching') AS searching,
            count(*) FILTER (WHERE state='verifying')+(SELECT count(*) FROM resource_automation
                WHERE state='running' AND lease_until>now()) AS recognition,
            (SELECT count(*) FROM resource_automation WHERE state='running' AND lease_until>now()) AS identifying,
            count(*) FILTER (WHERE state='verifying') AS verifying,
            count(*) FILTER (WHERE state IN ('importing','scraping')) AS importing,
            count(*) FILTER (WHERE state='importing' AND progress IN (96,97)) AS codec,
            (SELECT count(*) FROM operation_leases WHERE key='probe:global' AND expires_at>now()) AS probes,
            count(*) FILTER (WHERE state='downloading') AS downloading,
            count(*) FILTER (WHERE state='uploading')+(SELECT count(*) FROM feed_entries WHERE lease_until>now()) AS transfer,
            (SELECT count(*) FROM index_cursors WHERE lease_until>now()) AS scanning,
            count(*) FILTER (WHERE state NOT IN ('searching','verifying','importing','scraping','downloading','uploading')) AS other
            FROM job_workset WHERE lease_until>now()""").fetchone()


def ready_lanes(manual_only):
    """Avoid assigning an execution slot to a queue with no due work."""
    from .task_priority import follow_active
    with db.tx() as c:
        defer_auto=not manual_only and follow_active(c)
        # Schedule at most one final codec check. Counting all 2,000+ due
        # probes as runnable spins up empty claimants on every heartbeat.
        return c.execute("""WITH occupied AS (
            SELECT EXISTS(SELECT 1 FROM operation_leases WHERE key='probe:global' AND expires_at>now())
              OR EXISTS(SELECT 1 FROM job_workset WHERE state='importing' AND progress IN (96,97)
                  AND lease_until>now()) AS busy
          ), due AS NOT MATERIALIZED (
            SELECT state='importing' AND progress IN (96,97) AND NOT cancel_requested AS codec
            FROM job_workset WHERE next_run<=now()
              AND (lease_until IS NULL OR lease_until<now()) AND (state NOT IN ('completed','failed','cancelled','blocked')
                OR state='blocked' AND cancel_requested)
              AND (NOT %s OR NOT automatic OR foreground OR immediate OR cancel_requested OR
                id IN (SELECT job_id FROM requests WHERE status IN ('accepted','downloading')))
              AND (NOT %s OR manual OR cancel_requested))
            SELECT (SELECT count(*) FROM (SELECT 1 FROM due WHERE NOT codec LIMIT %s) AS ordinary)
              + CASE WHEN NOT (SELECT busy FROM occupied) AND EXISTS(SELECT 1 FROM due WHERE codec)
                     THEN 1 ELSE 0 END AS workflow_concurrency,
            (SELECT count(*) FROM resource_automation WHERE state IN ('queued','running') AND next_run<=now()
              AND (lease_until IS NULL OR lease_until<now()) AND (NOT %s OR coalesce(options->>'automatic','false')<>'true')) AS recognition_concurrency,
            (SELECT count(*) FROM feed_entries e JOIN feeds f ON f.id=e.feed_id WHERE f.config->>'deleted' IS DISTINCT FROM 'true'
              AND e.state IN ('pending','transferring') AND e.next_run<=now() AND (e.lease_until IS NULL OR e.lease_until<now())
              AND (NOT %s OR e.manual_run OR f.config ? 'intake_job_id')
              AND (e.manual_run OR (NOT %s AND (f.enabled OR f.config->>'automatic_intake'='true') AND f.config->>'auto_transfer'='true')))
              AS transfer_concurrency""",(defer_auto,manual_only,queue_capacity.MAX_TOTAL,manual_only or defer_auto,defer_auto,manual_only)).fetchone()


class Lanes:
    def __init__(self):
        self.pool=ThreadPoolExecutor(max_workers=queue_capacity.MAX_TOTAL,thread_name_prefix='intake')
        self.running={}
        self.wake=threading.Event()

    def completed(self,future):
        # A successful claim can free a slot or make the next stage due now.
        # Empty claims and errors leave the next check on the idle interval.
        if not future.cancelled() and future.exception() is None and future.result():
            self.wake.set()

    def tick(self,owner):
        from . import workflow,recognition,feeds
        cfg=automation.settings();self.capacity=queue_capacity.decision(cfg);limits=self.capacity['effective']
        self.effective=limits
        manual=db.system()['paused'] or not automation.in_window(cfg)
        stages={key:value for key,value in self.capacity.get('stage_limits',{}).items() if cfg.get(key) is not None}
        admission={'stage_limits':stages} if stages else {}
        def job():
            # claim already orders cancellations and foreground work first.
            return workflow.work_once(owner,manual_only=manual,**admission)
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
        ready=ready_lanes(manual) if len(self.running)<total else {}
        for slot in range(max(limits.values())):
            for key in order[offset:]+order[:offset]:
                if len(self.running)>=total:break
                name=key,slot
                count=sum(kind==key for kind,_ in self.running)
                if not ready[key] or slot>=limits[key] or count>=limits[key] or name in self.running:continue
                future=self.running[name]=self.pool.submit(actions[key])
                future.add_done_callback(self.completed)
                ready[key]-=1
        return {key:sum(1 for (kind,_),f in self.running.items() if kind==key and not f.done()) for key in actions}

def start(owner):
    stop=threading.Event()
    def run():
        lanes=Lanes();last=0
        try:
            while not stop.is_set():
                lanes.wake.clear()
                try:
                    active=lanes.tick(owner)
                    if time.monotonic()-last>=10:
                        db.save_setting('queue_activity',{'at':int(time.time()),'running':business_activity(),'threads':active,**lanes.capacity});last=time.monotonic()
                except Exception as error:
                    report('queue-lanes',error)
                lanes.wake.wait(2)
        finally:lanes.pool.shutdown(wait=True)
    thread=threading.Thread(target=run,name='queue-dispatch',daemon=True);thread.start()
    return stop,thread
