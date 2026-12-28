"""Short-lived manual API waiters; playback still has higher priority."""
from contextlib import contextmanager
from contextvars import ContextVar

manual = ContextVar('manual_media_operation', default=False)


@contextmanager
def operation(enabled=True):
    token = manual.set(bool(enabled))
    try:
        yield
    finally:
        manual.reset(token)


def follow_active(conn,manual_only=False):
    """A due or leased follow step takes priority, never an entire open window."""
    return conn.execute("""SELECT
        EXISTS(SELECT 1 FROM subscriptions WHERE lease_until>now() AND archived_at IS NULL)
        OR EXISTS(
          SELECT 1 FROM job_workset AS w JOIN jobs j ON j.id=w.id
          WHERE w.foreground AND NOT w.held AND NOT w.omitted AND NOT w.cancel_requested
          AND w.state<>'blocked' AND j.policy ? '_subscription_id'
          AND (w.lease_until>now() OR (
            (NOT %s OR w.manual)
            AND (w.state<>'importing' OR w.progress NOT IN (96,97) OR NOT EXISTS (
              SELECT 1 FROM connectors c WHERE c.kind='openlist' AND c.enabled
                AND c.config->>'probe_limit'='0'
                AND NOT EXISTS(SELECT 1 FROM connectors d WHERE d.kind='openlist' AND d.enabled
                  AND coalesce(d.config->>'probe_limit','1')<>'0'
                  AND d.config->>'playback_helper_for' IS NULL)))
            AND (w.next_run<=now() OR
              (w.state='importing' AND w.progress IN (96,97) AND w.last_error=''
               AND w.next_run<=now()+interval '2 seconds'))
            AND (w.state<>'searching' OR j.context ? 'dian_feed_id' OR w.immediate
              OR j.context->>'execution_confirmed'='true' OR NOT (j.policy ? '_follow_window_until')
              OR ((j.policy->>'_follow_window_until' IS NULL OR
                   (j.policy->>'_follow_window_until')::double precision>extract(epoch FROM now()))
                  AND EXISTS(SELECT 1 FROM subscriptions s WHERE s.id::text=j.policy->>'_subscription_id'
                      AND s.enabled AND s.archived_at IS NULL))))
            OR (j.context ? 'dian_feed_id' AND EXISTS(SELECT 1 FROM feeds f WHERE f.id::text=j.context->>'dian_feed_id'
              AND f.config->>'intake_job_id'=j.id::text AND f.config->>'deleted' IS DISTINCT FROM 'true'
              AND (f.lease_until>now() OR (NOT %s AND f.next_run<=now()
                    AND f.config->>'intake_scan_complete' IS DISTINCT FROM 'true'
                    AND f.config->>'automatic_intake'='true')
                OR EXISTS(SELECT 1 FROM feed_entries e WHERE e.feed_id=f.id
                  AND e.state IN ('pending','transferring') AND (e.lease_until>now()
                    OR (e.next_run<=now() AND (e.manual_run OR (NOT %s AND f.config->>'automatic_intake'='true'
                        AND f.config->>'auto_transfer'='true'))))))))))
        AS active""",(manual_only,manual_only,manual_only)).fetchone()['active']
