"""Persistent task retry scheduling without holding an idle worker."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import db
from .adapters import Deferred

DEFAULT_MINUTES = 10
MAX_MINUTES = 10080
DAILY_LIMIT = 3
BEIJING = ZoneInfo('Asia/Shanghai')


def interval(job):
    value = job['policy'].get('retry_minutes') or db.setting('automation', {}).get('task_retry_minutes', DEFAULT_MINUTES)
    return max(1, min(MAX_MINUTES, int(value)))


def schedule(job, error, attempt, *, now=None):
    from .dianying import DailyUnlockBudgetExceeded,BrowserWaiting
    from .workflow import WAITING_SOURCE, WAITING_VERIFIED_SHARE

    current = now or datetime.now(BEIJING)
    local = current.astimezone(BEIJING)
    today = local.date().isoformat()
    ctx = job['context']
    seconds = interval(job) * 60
    floor = max(1, int(getattr(error, 'retry_after', 0)))
    kind = 'standard'
    if isinstance(error, DailyUnlockBudgetExceeded):
        previous = ctx.get('daily_unlock_retry') or {}
        count = int(previous.get('count', 0)) + 1 if previous.get('day') == today else 1
        ctx['daily_unlock_retry'] = {'day': today, 'count': count}
        if count >= DAILY_LIMIT:
            tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            delay = max(floor, int((tomorrow - local).total_seconds()) + 15)
            kind = 'daily_rollover'
        else:
            delay = max(seconds, floor)
            kind = 'daily_budget'
    elif isinstance(error,BrowserWaiting) or (isinstance(error, Deferred) and floor < 300 and error.safe_message not in (WAITING_SOURCE,WAITING_VERIFIED_SHARE)):
        # Playback activity, throttling and current transfer/probe readiness
        # have their own short provider/worker intervals.
        delay = floor
        kind = 'temporary'
    else:
        if not isinstance(error, Deferred):
            cap, base = (600, 10) if job.get('foreground') else (21600, 30)
            floor = max(floor, min(cap, base * 2 ** min(attempt, 9)))
        delay = max(seconds, floor)
    ctx['retry_schedule'] = {'kind': kind, 'at': int(current.timestamp()),
                             'minimum_seconds': floor, 'interval_minutes': seconds // 60}
    return delay


def reschedule(c, minutes, job_id=None):
    """Apply an interval edit to ordinary waits without bypassing provider floors."""
    c.execute("""UPDATE jobs SET next_run=greatest(now(),to_timestamp((context->'retry_schedule'->>'at')::bigint)
           + greatest(%s*60,(context->'retry_schedule'->>'minimum_seconds')::integer)*interval '1 second'),
           context=jsonb_set(context,'{retry_schedule,interval_minutes}',to_jsonb(%s::integer))
           WHERE state NOT IN ('completed','failed','blocked','cancelled') AND NOT cancel_requested
           AND archived_at IS NULL AND (lease_until IS NULL OR lease_until<now())
           AND context->'retry_schedule'->>'kind' IN ('standard','daily_budget')
           AND ((%s::uuid IS NULL AND policy->>'retry_minutes' IS NULL) OR id=%s::uuid)""",
              (minutes, minutes, job_id, job_id))
