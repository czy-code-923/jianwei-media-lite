"""Local request policy and transactional status delivery. No external control plane."""
from . import db, workflow


def dispatch_policy():
    from .sources import normalize
    default = normalize(db.setting('policy', {}))
    return {'mode': 'auto', 'reconcile_enabled': True, 'reconcile_seconds': 120,'quality':'highest','storage_mode':None,'storage_accounts':[],
            **{k: default[k] for k in ('source_mode', 'site_ids')}} | db.setting('request_dispatch', {})


def request_storage(policy):
    mode=policy.get('storage_mode')
    accounts=policy.get('storage_accounts') or []
    result={'_request_pt_upload':True}
    if mode:result['mode']=mode
    if accounts and mode!='local':result.update(primary_account=None,account_ids=accounts,secondary_accounts=[])
    return result

def dispatch_one():
    with db.tx() as c:
        event = c.execute("SELECT * FROM outbox WHERE sent_at IS NULL AND next_run<=now() ORDER BY next_run,require_key,sequence FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not event:
            return False
        request = c.execute('SELECT * FROM requests WHERE require_key=%s FOR UPDATE', (event['require_key'],)).fetchone()
        if request and request['job_id']==event['job_id'] and request['status'] in ('accepted','downloading') and event['sequence']>int((request['payload'].get('tracking') or {}).get('sequence') or 0):
            stage = event['payload']['stage']
            status = stage if stage in ('completed', 'failed', 'cancelled') else 'downloading' if stage in ('downloading', 'importing') else 'accepted'
            from psycopg.types.json import Jsonb
            c.execute("UPDATE requests SET status=%s,payload=payload||%s,revision=revision+1,updated_at=now(),completed_at=CASE WHEN %s='completed' THEN coalesce(%s,now()) ELSE completed_at END WHERE require_key=%s",
                      (status, Jsonb({'tracking': event['payload']}), status, event['created_at'], request['require_key']))
        c.execute('UPDATE outbox SET sent_at=now() WHERE id=%s', (event['id'],))
    return True
