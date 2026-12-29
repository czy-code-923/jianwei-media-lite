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


# A workflow reserves a slot before opening the actual probe. API probes and
# probes left behind by an expired worker still occupy their own slots.
_CODEC_LOAD="""WITH running AS (
    SELECT id,state,progress FROM job_workset WHERE lease_until>now()
  ), checking AS (
    SELECT id FROM running WHERE state='importing' AND progress IN (96,97)
  ), slots AS (
    SELECT key,owner FROM operation_leases WHERE key=ANY(%s::text[]) AND expires_at>now()
  ), load AS (
    SELECT (SELECT count(*) FROM checking) AS codec, count(*) AS probes,
      count(*)+(SELECT count(*) FROM checking w WHERE NOT EXISTS (
        SELECT 1 FROM slots s WHERE starts_with(s.owner,'job:'||w.id::text||':'))) AS codec_occupied
    FROM slots
  ) """

# The parent ID of a TV job is the series, not the episode. Resolve the
# mapped file(s) first, without casting malformed IDs or scanning resources.
CODEC_ITEMS="""coalesce((SELECT array_agg(r.emby_item_id)
    FROM jsonb_array_elements(CASE WHEN jsonb_typeof(jobs.context->'files')='array'
         THEN jobs.context->'files' ELSE '[]'::jsonb END) f
    JOIN resources r ON r.id=CASE WHEN f->>'id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
         THEN (f->>'id')::uuid END
    WHERE r.emby_item_id<>'' AND NOT coalesce(jobs.context->'native_probed','[]'::jsonb) ? (f->>'id')),
    ARRAY[nullif(jobs.context->>'emby_id','')])"""


def stage_admission(c,stage_limits):
    """Shared eligibility snapshot. Only claim() reserves work under the admission lock."""
    from .probe_guard import PROBE_KEYS
    limits=stage_limits or {}
    row=c.execute(_CODEC_LOAD+"""SELECT codec_occupied,
        (SELECT jsonb_object_agg(state,n) FROM (SELECT state,count(*) n FROM running GROUP BY state) a) AS counts,
        EXISTS(SELECT 1 FROM operation_leases WHERE starts_with(key,'codec-backoff:') AND expires_at>now())
          AND NOT EXISTS(SELECT 1 FROM connectors s WHERE s.kind='openlist' AND s.enabled
            AND NOT s.config?'playback_helper_for' AND NOT EXISTS(SELECT 1 FROM operation_leases o
              WHERE o.key='codec-backoff:'||s.id::text AND o.expires_at>now())) AS cooling,
        ARRAY(SELECT id FROM checking) AS checking,
        ARRAY(SELECT substr(key,7) FROM operation_leases WHERE starts_with(key,'probe:')
            AND expires_at>now() AND key NOT IN (SELECT key FROM slots)) AS items FROM load""",
        (list(PROBE_KEYS),)).fetchone()
    active=row['counts'] or {}
    full=[]
    for field,states in queue_capacity.STAGES.items():
        if field!='codec_concurrency' and field in limits and sum(active.get(s,0) for s in states)>=limits[field]:
            full.extend(states)
    imports=limits.get('import_concurrency',queue_capacity.MAX_TOTAL)-active.get('importing',0)-active.get('scraping',0)
    free=max(0,min(imports,min(len(PROBE_KEYS),limits.get('codec_concurrency',1))-row['codec_occupied']))
    if row['cooling']:free=0
    items=set(row['items'])
    if free and row['checking']:
        for job in c.execute(f"SELECT {CODEC_ITEMS} AS items FROM jobs WHERE id=ANY(%s::uuid[])",(row['checking'],)):
            items.update(item for item in job['items'] if item)
    return full,free,list(items) if free else []


def stage_activity():
    from .probe_guard import PROBE_KEYS
    with db.tx() as c:
        return c.execute(_CODEC_LOAD+"""SELECT load.*, stages.* FROM load CROSS JOIN (
            SELECT count(*) FILTER (WHERE state='searching') AS searching,
            count(*) FILTER (WHERE state='verifying')+(SELECT count(*) FROM resource_automation
                WHERE state='running' AND lease_until>now()) AS recognition,
            (SELECT count(*) FROM resource_automation WHERE state='running' AND lease_until>now()) AS identifying,
            count(*) FILTER (WHERE state='verifying') AS verifying,
            count(*) FILTER (WHERE state IN ('importing','scraping')) AS importing,
            count(*) FILTER (WHERE state='downloading') AS downloading,
            count(*) FILTER (WHERE state='uploading')+(SELECT count(*) FROM feed_entries WHERE lease_until>now()) AS transfer,
            (SELECT count(*) FROM index_cursors WHERE lease_until>now()) AS scanning,
            count(*) FILTER (WHERE state NOT IN ('searching','verifying','importing','scraping','downloading','uploading')) AS other
            FROM running) stages""",(list(PROBE_KEYS),)).fetchone()


def ready_lanes(manual_only,stage_limits=None):
    """Avoid assigning an execution slot to a queue with no due work."""
    from .task_priority import follow_active
    from . import playback_intake
    with db.tx() as c:
        playback=playback_intake.decision(c)
        if playback['mode']!='idle':
            # Submit at most one step. A fresh claim under the shared DB
            # admission lock rechecks playback, limits and the actual job.
            job,can_run=playback_intake.pick(c,playback,manual_only,stage_limits)
            if not job and not can_run:
                share=playback_intake.share_step(c,playback,manual_only)
                if share:
                    return dict(workflow_concurrency=0,recognition_concurrency=0,
                                transfer_concurrency=int(bool(share['entry_id'])))
            batch=can_run and (not job or not job['cancel_requested'] and
                playback_intake.STEPS[playback_intake.turn(c)]=='recognize') and playback_intake.batch(c)
            if batch:job=None
            return dict(workflow_concurrency=int(bool(job)),recognition_concurrency=int(bool(batch)),
                        transfer_concurrency=0)
        defer_auto=not manual_only and follow_active(c)
        full,free,items=stage_admission(c,stage_limits)
        # Limit the projection by free slots, even for thousands of due probes.
        return c.execute(f"""WITH due AS NOT MATERIALIZED (
            SELECT id,state='importing' AND progress IN (96,97) AND NOT cancel_requested AS codec
            FROM job_workset WHERE next_run<=now()
              AND (lease_until IS NULL OR lease_until<now()) AND (state NOT IN ('completed','failed','cancelled','blocked')
                OR state='blocked' AND cancel_requested)
              AND (cancel_requested OR state<>ALL(%s::text[]))
              AND (NOT %s OR NOT automatic OR foreground OR immediate OR cancel_requested OR
                id IN (SELECT job_id FROM requests WHERE status IN ('accepted','downloading')))
              AND (NOT %s OR manual OR cancel_requested))
            SELECT (SELECT count(*) FROM (SELECT 1 FROM due WHERE NOT codec LIMIT %s) AS ordinary)
              + (SELECT count(*) FROM (SELECT 1 FROM due WHERE codec AND (NOT %s OR NOT EXISTS(
                    SELECT 1 FROM jobs WHERE jobs.id=due.id AND {CODEC_ITEMS} && %s::text[]))
                    LIMIT %s) AS available) AS workflow_concurrency,
            (SELECT count(*) FROM resource_automation WHERE state IN ('queued','running') AND next_run<=now()
              AND (lease_until IS NULL OR lease_until<now()) AND (NOT %s OR coalesce(options->>'automatic','false')<>'true')) AS recognition_concurrency,
            (SELECT count(*) FROM feed_entries e JOIN feeds f ON f.id=e.feed_id WHERE f.config->>'deleted' IS DISTINCT FROM 'true'
              AND e.state IN ('pending','transferring') AND e.next_run<=now() AND (e.lease_until IS NULL OR e.lease_until<now())
              AND (NOT %s OR e.manual_run OR f.config ? 'intake_job_id')
              AND (e.manual_run OR (NOT %s AND (f.enabled OR f.config->>'automatic_intake'='true') AND f.config->>'auto_transfer'='true')))
              AS transfer_concurrency""",(full,defer_auto,manual_only,queue_capacity.MAX_TOTAL,
                 bool(items),items,free,manual_only or defer_auto,defer_auto,manual_only)).fetchone()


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
        cfg=automation.settings();self.capacity=queue_capacity.decision(cfg,drive_limits=True);limits=self.capacity['effective']
        self.effective=limits
        manual=db.system()['paused'] or not automation.in_window(cfg)
        stages={key:value for key,value in self.capacity.get('stage_limits',{}).items()
                if key=='codec_concurrency' or cfg.get(key) is not None}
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
        ready=ready_lanes(manual,**admission) if len(self.running)<total else {}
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
                        from . import playback_intake
                        with db.tx() as c:playback=playback_intake.decision(c)
                        db.save_setting('queue_activity',{'at':int(time.time()),'running':business_activity(),'threads':active,
                                        'playback':playback,**lanes.capacity});last=time.monotonic()
                except Exception as error:
                    report('queue-lanes',error)
                lanes.wake.wait(2)
        finally:lanes.pool.shutdown(wait=True)
    thread=threading.Thread(target=run,name='queue-dispatch',daemon=True);thread.start()
    return stop,thread
