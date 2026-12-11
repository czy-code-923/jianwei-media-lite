"""One persistent worker, one operation at a time; restart recovery uses DB leases."""
import threading
import time
import uuid
from . import db


def start():
    stop = threading.Event()
    thread = threading.Thread(target=run, args=(stop,), name='lite-worker', daemon=True)
    thread.start()
    return stop, thread


def run(stop):
    from . import workflow, recognition, feeds, indexer, automation, tracking, resource_delete
    from . import seed_sources, mappings, subtitles, request_inventory, replicas, records, cloud
    from . import dianying, libraries, share_intake, share_mirrors, people
    from . import lite_storage, mirror_service, primary_lifecycle, path_repair
    owner = 'lite-' + uuid.uuid4().hex
    due = {}
    actions = [
        ('outbox', 3, tracking.dispatch_one, True),
        ('workflow', 3, lambda: workflow.work_once(owner, manual_only=db.system()['paused'] or not automation.in_window()), True),
        ('recognition', 5, lambda: recognition.one(manual_only=db.system()['paused'] or not automation.in_window()), True),
        ('transfer', 5, lambda: feeds.transfer_one(manual_only=db.system()['paused'] or not automation.in_window()), True),
        ('feed', 30, lambda: feeds.one(manual_only=db.system()['paused'] or not automation.in_window()), True),
        ('subscription', 30, lambda: indexer.subscriptions(manual_only=db.system()['paused'] or not automation.in_window()), True),
        ('index', 30, indexer.one, False),
        ('auto-import', 60, automation.one, False),
        ('request-inventory', 30, request_inventory.one, True),
        ('resource-delete', 15, resource_delete.one, True),
        ('source-cleanup', 30, seed_sources.one, True),
        ('mapping', 60, mappings.one, True),
        ('subtitles', 60, subtitles.one, True),
        ('mirrors', 30, mirror_service.tick, False),
        ('primary-lifecycle', 120, primary_lifecycle.watch, False),
        ('path-repair', 30, path_repair.one, True),
        ('copy-expiry', 60, replicas.expire_one, False),
        ('cloud', 60, cloud.reconcile, True),
        ('seeding-policy', 60, workflow.stop_seeding_if_disabled, True),
        ('dian-budget', 600, dianying.reconcile_one, False),
        ('library', 300, libraries.sync_one, False),
        ('share-probe', 60, share_mirrors.probe_one, False),
        ('share-revoke', 60, share_mirrors.cleanup_one, True),
        ('people', 300, people.one, False),
        ('records', 3600, records.maintain, True),
        ('cache-retention', 3600, lite_storage.maintain, True),
    ]
    try:
        share_intake.recover_manual_handoffs()
    except Exception as error:
        record_error('startup-recovery', error)
    while not stop.is_set():
        try:
            db.save_setting('worker_seen', int(time.time()))
            for name, interval, action, manual in actions:
                if stop.is_set():
                    break
                if due.get(name, 0) > time.monotonic():
                    continue
                due[name] = time.monotonic() + interval
                if not manual and (db.system()['paused'] or not automation.in_window()):
                    continue
                # All browser/download/index operations share this one lane.
                db.save_setting('queue_activity', {'at': int(time.time()), 'running': {name: 1},
                    'effective': {'workflow_concurrency': 1, 'recognition_concurrency': 1, 'transfer_concurrency': 1},
                    'serial': True})
                try:
                    action()
                except Exception as error:
                    record_error(name, error)
        except Exception as error:
            record_error('worker', error)
        stop.wait(3)


def record_error(name, error):
    try:
        from .observability import error as record
        record(name, error)
    except Exception:
        print('lite_worker_error', name, type(error).__name__, flush=True)
