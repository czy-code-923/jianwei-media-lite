"""Persistent worker with independent scan and bounded intake dispatch."""
import threading
import time
import uuid
from . import db

_activity=None
LANES={'workflow_concurrency':1,'recognition_concurrency':1,'transfer_concurrency':1}
FOREGROUND_INTAKE={'foreground-feed','subscription'}
BACKGROUND_INTAKE={'feed','auto-import','subtitles'}


def activity():
    if _activity is None:return None
    return {'at':int(time.time()),'running':{_activity:1} if _activity else {},'effective':LANES,'serial':True}


def start():
    stop = threading.Event()
    from . import storage_meter
    storage_meter.start(stop)
    thread = threading.Thread(target=run, args=(stop,), name='lite-worker', daemon=True)
    thread.start()
    return stop, thread


def run(stop):
    global _activity
    from . import workflow, feeds, indexer, automation, tracking, resource_delete
    from . import seed_sources, mappings, subtitles, request_inventory, replicas, records, cloud
    from . import dianying, libraries, share_intake, share_mirrors, people
    from . import lite_storage, mirror_service, primary_lifecycle, path_repair, library_art
    from . import region_update, cloud_links, connector_health,queue_service
    from . import artwork_refresh,disc_policy,poster_repair,directory_checks
    owner = 'lite-' + uuid.uuid4().hex
    due = {}
    next_heartbeat=0
    _activity=''
    def manual_only():return db.system()['paused'] or not automation.in_window()

    def scan():
        while not stop.is_set():
            try:indexer.one(manual_only=db.system()['paused'])
            except Exception as error:record_error('index',error)
            stop.wait(5)

    cloud.begin_restore()
    queue_stop,queue_thread=queue_service.start(owner)
    scanner=threading.Thread(target=scan,name='lite-scan',daemon=True)
    scanner.start()
    def refresh_art():
        delay=7
        while not stop.is_set():
            artwork_refresh.wake.wait(delay)
            artwork_refresh.wake.clear()
            if stop.is_set():break
            try:
                from .task_priority import follow_active
                restricted=manual_only()
                with db.tx() as c:
                    yield_art=follow_active(c,restricted)
                if yield_art:
                    delay=5
                    continue
                if artwork_refresh.one():delay=1
                else:
                    state=db.setting('artwork_refresh',{})
                    remaining=int(state.get('retry_at',0)-time.time())
                    delay=max(3,min(60,remaining)) if state.get('status')=='running' else 60
            except Exception as error:
                record_error('artwork-refresh',error)
                delay=30
    art_thread=threading.Thread(target=refresh_art,name='lite-artwork',daemon=True)
    art_thread.start()
    def auto_import():
        expedited=automation.intake_wake.is_set()
        if expedited:automation.intake_wake.clear()
        return automation.one(expedite=expedited)
    actions = [
        ('cloud', 60, cloud.reconcile, True),
        ('outbox', 3, tracking.dispatch_one, True),
        ('foreground-feed', 5, lambda: feeds.one(manual_only=manual_only(),foreground_only=True), True),
        ('subscription', 15, lambda: indexer.subscriptions(manual_only=manual_only()), True),
        ('native-playback-hint', 90, cloud_links.prepare_one, True),
        ('feed', 30, lambda: feeds.one(manual_only=manual_only()), True),
        ('auto-import', 60, auto_import, False),
        ('iso-policy', 15, disc_policy.one, False),
        ('request-inventory', 30, request_inventory.one, True),
        ('resource-delete', 15, resource_delete.one, True),
        ('deleted-library-folders', 30, libraries.refresh_deleted_directories, True),
        ('source-cleanup', 30, seed_sources.one, True),
        ('mapping', 60, mappings.one, True),
        ('subtitles', 15, subtitles.one, True),
        ('mirrors', 30, mirror_service.tick, False),
        ('primary-lifecycle', 120, primary_lifecycle.watch, False),
        ('directory-checks', 6, directory_checks.one, False),
        ('mapping-withdrawal', 3, lambda: path_repair.one(directory_only=True), False),
        ('season-recheck', 20, path_repair.recheck_season, False),
        ('path-repair', 30, path_repair.one, True),
        ('copy-expiry', 60, replicas.expire_one, False),
        ('seeding-policy', 60, workflow.stop_seeding_if_disabled, True),
        ('dian-budget', 600, dianying.reconcile_one, False),
        ('library', 300, libraries.sync_one, False),
        ('chapter-policy', 3600, libraries.disable_chapter_task, False),
        ('library-covers', 12, library_art.one, True),
        ('poster-repair', 60, poster_repair.one, False),
        ('region-data', 240, region_update.one, False),
        ('connection-latency', 20, connector_health.one, True),
        ('share-probe', 60, share_mirrors.probe_one, False),
        ('share-revoke', 60, share_mirrors.cleanup_one, True),
        ('people-policy', 20, people.policy_one, True),
        ('people', 60, people.one, False),
        ('records', 3600, records.maintain, True),
        ('cache-retention', 3600, lite_storage.maintain, True),
    ]
    try:
        share_intake.recover_manual_handoffs()
        path_repair.seed_missing()
    except Exception as error:
        record_error('startup-recovery', error)
    while not stop.is_set():
        try:
            if time.monotonic()>=next_heartbeat:
                db.save_setting('worker_seen',int(time.time()))
                next_heartbeat=time.monotonic()+12
            ran_foreground=False
            for name, interval, action, manual in actions:
                if stop.is_set():
                    break
                if ran_foreground and name in BACKGROUND_INTAKE:
                    continue
                if due.get(name, 0) > time.monotonic() and not (name=='auto-import' and automation.intake_wake.is_set()):
                    continue
                if name in ('poster-repair','library-covers','auto-import','subtitles'):
                    from .task_priority import follow_active
                    restricted=manual_only()
                    with db.tx() as c:
                        if follow_active(c,restricted):continue
                due[name] = time.monotonic() + interval
                if not manual and (db.system()['paused'] or not automation.in_window()):
                    if name=='auto-import':automation.intake_wake.clear()
                    continue
                # All browser/download/index operations share this one lane.
                _activity=name.removeprefix('foreground-')
                try:
                    handled=action()
                    if handled and name in FOREGROUND_INTAKE:ran_foreground=True
                except Exception as error:
                    record_error(name, error)
                finally:_activity=''
        except Exception as error:
            record_error('worker', error)
        stop.wait(3)
    queue_stop.set()
    artwork_refresh.wake.set()
    queue_thread.join(timeout=3)
    scanner.join(timeout=3)
    art_thread.join(timeout=3)
    _activity=None


def record_error(name, error):
    try:
        from .observability import error as record
        record(name, error)
    except Exception:
        print('lite_worker_error', name, type(error).__name__, flush=True)
