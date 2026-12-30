"""One bounded pass over unchanged reviews that gained new evidence.

Run inside the automatic intake lock. Never invalidate a snapshot just to get
an item into the queue. A crash must commit both the cursor and the durable
recognition batches, or neither. All provider access belongs to the workers.
"""
import json
import time
import uuid

from psycopg.types.json import Jsonb

from . import db, recognition
from .security import digest

KEY = 'review_recovery_119'
MISSING_SIBLING = '同名作品缺少同目录的完整季集证据，保留待确认'
PAGE = 160
BATCH = 40


def enqueue(conn, lanes, *, paced=False):
    from . import nfo_evidence,release_proof,pokemon_release
    saved = conn.execute('SELECT value FROM settings WHERE key=%s', (KEY,)).fetchone()
    state = saved['value'] if saved else {
        'examined': 0, 'submitted': 0, 'nfo_submitted': 0, 'trials': {}, 'done': False,
    }
    if state['done']:
        return False
    # During stable playback only consider the new, indexed release evidence.
    # No NFO lookups, directory scans or provider requests in the submitter.
    page, limit = (24, 4) if paced else (PAGE, BATCH)

    prior=conn.execute("SELECT value->>'done'='true' AS done FROM settings WHERE key='review_recovery_105'").fetchone()
    previous_done=bool(prior and prior['done'])
    done_110 = conn.execute("SELECT value->>'done'='true' AS done FROM settings WHERE key='review_recovery_110'").fetchone()
    only_new = bool(done_110 and done_110['done'])
    if paced and not only_new:
        return False
    # Continue from the last committed page. Reopen only the older, rejected
    # sibling checks, never the other completed reviews or their NFO trials.
    old = conn.execute("SELECT value FROM settings WHERE key='review_recovery_112'").fetchone()
    previous = old['value'] if old else {}
    resume = uuid.UUID(previous['cursor']) if previous.get('cursor') else uuid.UUID(int=0)
    last = conn.execute("SELECT value FROM settings WHERE key='review_recovery_113'").fetchone()
    prior_pass = last['value'] if last else {}
    prior_cursor = uuid.UUID(prior_pass['cursor']) if prior_pass.get('cursor') else uuid.UUID(int=0)
    if not saved:
        state['trials'] = prior_pass.get('trials',previous.get('trials',{}))
    rows = conn.execute("""SELECT r.* FROM intake_readiness i JOIN resources r USING(id)
        JOIN connectors c ON c.id=r.connector_id
        WHERE i.id>%s AND i.recognition='manual' AND i.snapshot_version=to_jsonb(%s::int)
          AND NOT i.disc AND i.linked_job='' AND coalesce(i.retry_at,0)<extract(epoch FROM now())
          AND c.enabled AND c.kind='openlist' AND c.config->>'deleted' IS DISTINCT FROM 'true'
          AND r.available AND r.retired_at IS NULL AND r.emby_item_id='' AND r.missing_since IS NULL
          AND (r.expires_at IS NULL OR r.expires_at>now()) AND NOT r.identity?'media_id'
          AND NOT r.labels ?| array['content_changed','library_detached','invalid_media','owned_replica','mapping_quarantine','primary_deleted']
          AND ((NOT %s AND i.id>%s AND ((NOT %s AND i.id>%s AND r.labels->'recognition'->>'reason'=ANY(%s))
                OR (r.labels->'recognition'->>'reason'=%s AND r.path LIKE '%%Pokemon.%%OurTV%%')))
            OR r.labels->'recognition'->>'reason'=%s AND r.path ~* 'S[0-9]+E[0-9]+E[0-9]+[^/]*$'
            OR r.labels->'recognition'->>'reason'=ANY(%s) AND r.path ~ '((US|UK|AU|NZ|CA)[ ._()-]|下载请访问)[^/]*$')
        ORDER BY i.id LIMIT %s""", (
            uuid.UUID(state['cursor']) if state.get('cursor') else uuid.UUID(int=0),
            recognition.RECOGNITION_VERSION, bool(prior_pass.get('done')), prior_cursor,
            bool(previous.get('done')), resume, list(recognition.EVIDENCE_REASONS|recognition.ORDER_REASONS),
            MISSING_SIBLING, recognition.PACK_REVIEW, list(recognition.EVIDENCE_REASONS), page,
        )).fetchall()
    selected = []
    confirmed = {}
    nfo_count = 0
    for row in rows:
        state['cursor'] = str(row['id'])
        state['examined'] += 1
        notice=row['labels']['recognition']
        if recognition.new_filename_evidence(row):
            selected.append(str(row['id']))
            if len(selected)>=limit:break
            continue
        if (prior_pass.get('done') or row['id']<=prior_cursor or notice['reason']==recognition.PACK_REVIEW
                or notice['reason']!=MISSING_SIBLING and (previous.get('done') or row['id']<=resume)):
            continue
        if notice['reason'] == MISSING_SIBLING:
            order = pokemon_release.candidate(row['path'], notice.get('parsed') or {})
            if not order or not order.corroborated(row, connection=conn):
                continue
            selected.append(str(row['id']))
            if len(selected) >= limit:
                break
            continue
        check = release_proof.new_evidence if only_new else release_proof.candidate
        order=check(row['path'],notice.get('parsed') or {})
        if only_new and not order:continue
        if not order and (previous_done or notice['reason'] in recognition.ORDER_REASONS):continue
        path = None if order else nfo_evidence.candidate(row)
        if path:
            # Let the first lookup finish before admitting the rest of a
            # masked directory. One further sample tolerates one bad file.
            key = digest(str(row['connector_id']) + '\n' + path)
            if key not in confirmed:
                confirmed[key] = nfo_evidence.confirmed(conn, row)
            if not confirmed[key]:
                trials = state['trials'].get(key, 0)
                if trials >= 2 or (not trials and len(state['trials']) >= 128):
                    continue
                state['trials'][key] = trials + 1
                nfo_count += 1
                selected.append(str(row['id']))
                break
            nfo_count += 1
        elif not order and not recognition.retry_evidence(row):
            continue
        selected.append(str(row['id']))
        if len(selected) >= limit:
            break
    else:
        if len(rows) < page:
            state['done'] = True
            state['trials'] = {}

    if selected:
        options = {'source': '', 'identity': {}, 'automatic': True}
        batches = {}
        for slot in range(min(len(selected), lanes)):
            ids = selected[slot::lanes]
            # Same identity and lock as recognition.submit, with one transaction
            # for all lanes so a partial page can never skip the next item.
            fingerprint = digest(json.dumps([sorted(ids), True, options], sort_keys=True))
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,42))', (fingerprint,))
            batches[fingerprint] = ids
        # A manual batch may have arrived while we were parsing filenames.
        if conn.execute("SELECT 1 FROM resource_automation WHERE state IN ('queued','running') LIMIT 1").fetchone():
            return False
        for fingerprint, ids in batches.items():
            conn.execute("""INSERT INTO resource_automation(id,fingerprint,ids,organize,options)
                VALUES(%s,%s,%s,true,%s)""", (uuid.uuid4(), fingerprint, Jsonb(ids), Jsonb(options)))
        state['submitted'] += len(selected)
        state['nfo_submitted'] += nfo_count
        conn.execute("""INSERT INTO settings(key,value) VALUES('automation_last_submit',%s)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""", (Jsonb(int(time.time())),))
        db.audit('auto_import', '待确认资源有新的命名或目录资料线索，分批重新核实，未直接认定入库',
                 details={'count': len(selected), 'nfo': nfo_count, 'submitted_total': state['submitted']},
                 conn=conn)
    db.update_settings_object(KEY, state, conn=conn)
    return bool(selected)
