CREATE TABLE IF NOT EXISTS schema_version(version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS lite_disk_reservations(key text PRIMARY KEY,bytes bigint NOT NULL CHECK(bytes>=0),expires_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key text PRIMARY KEY, value jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS administrators(username text PRIMARY KEY,password_hash text NOT NULL,totp text NOT NULL DEFAULT '',enabled boolean NOT NULL DEFAULT true,created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS account_recovery_keys(
 kind text NOT NULL, owner_key text NOT NULL, code_hash text NOT NULL UNIQUE, encrypted text NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(kind,owner_key));
CREATE TABLE IF NOT EXISTS lite_member_saved_passwords(username text PRIMARY KEY,encrypted text NOT NULL);
CREATE TABLE IF NOT EXISTS connectors(
 id uuid PRIMARY KEY, kind text NOT NULL, name text NOT NULL, enabled boolean NOT NULL DEFAULT false,
 config jsonb NOT NULL DEFAULT '{}', secret text NOT NULL DEFAULT '',
 health jsonb NOT NULL DEFAULT '{}', next_allowed timestamptz NOT NULL DEFAULT now(),
 failures integer NOT NULL DEFAULT 0, circuit_until timestamptz, last_test timestamptz,
 created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS jobs(
 id uuid PRIMARY KEY, asset_key text NOT NULL, generation integer NOT NULL DEFAULT 1,
 title text NOT NULL, identity jsonb NOT NULL, policy jsonb NOT NULL,
 state text NOT NULL DEFAULT 'searching', progress integer NOT NULL DEFAULT 0 CHECK(progress BETWEEN 0 AND 100),
 context jsonb NOT NULL DEFAULT '{}', attempt integer NOT NULL DEFAULT 0, max_attempts integer NOT NULL DEFAULT 8,
 next_run timestamptz NOT NULL DEFAULT now(), lease_owner text, lease_until timestamptz,
 cancel_requested boolean NOT NULL DEFAULT false, last_error text NOT NULL DEFAULT '',
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(asset_key, generation));
CREATE INDEX IF NOT EXISTS jobs_claim ON jobs(next_run, lease_until) WHERE state NOT IN ('completed','failed','cancelled','blocked');
CREATE TABLE IF NOT EXISTS requests(
 require_key text PRIMARY KEY, job_id uuid REFERENCES jobs(id), revision bigint NOT NULL DEFAULT 0,
 sequence bigint NOT NULL DEFAULT 0, remote_job text NOT NULL DEFAULT '', requester text NOT NULL DEFAULT '',
 status text NOT NULL, payload jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),completed_at timestamptz);
ALTER TABLE requests ADD COLUMN IF NOT EXISTS completed_at timestamptz;
UPDATE requests SET completed_at=updated_at WHERE status='completed' AND completed_at IS NULL;
CREATE TABLE IF NOT EXISTS outbox(
 id uuid PRIMARY KEY, require_key text NOT NULL REFERENCES requests(require_key), job_id uuid NOT NULL,
 sequence bigint NOT NULL, payload jsonb NOT NULL, sent_at timestamptz,
 next_run timestamptz NOT NULL DEFAULT now(), created_at timestamptz NOT NULL DEFAULT now(),attempts integer NOT NULL DEFAULT 0,
 last_error text NOT NULL DEFAULT '', UNIQUE(require_key, sequence));
ALTER TABLE outbox ADD COLUMN IF NOT EXISTS created_at timestamptz;
ALTER TABLE outbox ALTER COLUMN created_at SET DEFAULT now();
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(next_run) WHERE sent_at IS NULL;
ALTER TABLE outbox DROP CONSTRAINT IF EXISTS outbox_require_key_sequence_key;
CREATE UNIQUE INDEX IF NOT EXISTS outbox_job_sequence ON outbox(require_key,job_id,sequence);
CREATE TABLE IF NOT EXISTS resources(
 id uuid PRIMARY KEY, asset_key text NOT NULL, connector_id uuid REFERENCES connectors(id),
 path text NOT NULL, size bigint NOT NULL CHECK(size>=0), identity jsonb NOT NULL DEFAULT '{}',
 labels jsonb NOT NULL DEFAULT '{}', emby_item_id text NOT NULL DEFAULT '',
 available boolean NOT NULL DEFAULT true, missing_since timestamptz, verified_at timestamptz,
 mapping_version bigint NOT NULL DEFAULT 1, updated_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX IF NOT EXISTS resource_location ON resources(COALESCE(connector_id,'00000000-0000-0000-0000-000000000000'::uuid), path);
CREATE INDEX IF NOT EXISTS resource_asset ON resources(asset_key);
CREATE INDEX IF NOT EXISTS resource_emby ON resources(emby_item_id) WHERE available;
CREATE TABLE IF NOT EXISTS index_cursors(
 connector_id uuid NOT NULL REFERENCES connectors(id), path text NOT NULL, page integer NOT NULL DEFAULT 1,
 fingerprint text NOT NULL DEFAULT '', last_success timestamptz, next_run timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(connector_id,path));
CREATE TABLE IF NOT EXISTS subscriptions(
 id uuid PRIMARY KEY, title text NOT NULL, identity jsonb NOT NULL, policy jsonb NOT NULL,
 enabled boolean NOT NULL DEFAULT false, interval_seconds integer NOT NULL DEFAULT 21600 CHECK(interval_seconds>=3600),
 next_run timestamptz NOT NULL DEFAULT now(), last_error text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now());
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS failures integer NOT NULL DEFAULT 0;
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS last_error text NOT NULL DEFAULT '';
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS scan_state jsonb NOT NULL DEFAULT '{}';
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS manual_until timestamptz;
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS refresh_requested_at timestamptz;
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS provider_modified timestamptz;
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS capacity_blocked boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS index_cursors_due ON index_cursors(connector_id,next_run);
CREATE INDEX IF NOT EXISTS index_cursors_manual_due ON index_cursors(connector_id,next_run) WHERE manual_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS index_cursors_continuing_due ON index_cursors(connector_id,next_run) WHERE page>1;
CREATE INDEX IF NOT EXISTS index_cursors_fresh_due ON index_cursors(connector_id,next_run) WHERE last_success IS NULL AND failures=0 AND last_error='' AND page=1;
CREATE INDEX IF NOT EXISTS index_cursors_success ON index_cursors(connector_id,last_success) WHERE last_success IS NOT NULL;
CREATE INDEX IF NOT EXISTS index_cursors_capacity_blocked ON index_cursors(connector_id) WHERE capacity_blocked;
CREATE TABLE IF NOT EXISTS library_cover_tasks(
 library_id text PRIMARY KEY, template text NOT NULL, title text NOT NULL,
 force boolean NOT NULL DEFAULT false, done boolean NOT NULL DEFAULT false,
 attempts integer NOT NULL DEFAULT 0, error text NOT NULL DEFAULT '', next_run timestamptz NOT NULL DEFAULT now());
ALTER TABLE library_cover_tasks ADD COLUMN IF NOT EXISTS variant text NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS library_root_refresh(
 library_id text NOT NULL, root text NOT NULL, descendant text NOT NULL,
 revision bigint NOT NULL DEFAULT 1, next_run timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(library_id,root));
CREATE TABLE IF NOT EXISTS cleanup_receipts(
 job_id uuid NOT NULL REFERENCES jobs(id), path text NOT NULL, proof jsonb NOT NULL,
 state text NOT NULL DEFAULT 'prepared', created_at timestamptz NOT NULL DEFAULT now(),
 completed_at timestamptz, PRIMARY KEY(job_id,path));
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS manual_requested boolean NOT NULL DEFAULT false;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS last_checked timestamptz;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS last_count integer NOT NULL DEFAULT 0;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS archived_at timestamptz;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 0;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS window_state jsonb NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS resource_automation(
 id uuid PRIMARY KEY,fingerprint text NOT NULL,ids jsonb NOT NULL,organize boolean NOT NULL DEFAULT true,
 state text NOT NULL DEFAULT 'queued',cursor integer NOT NULL DEFAULT 0,results jsonb NOT NULL DEFAULT '[]',
 last_error text NOT NULL DEFAULT '',next_run timestamptz NOT NULL DEFAULT now(),lease_until timestamptz,
 created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now());
ALTER TABLE resource_automation ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0;
ALTER TABLE resource_automation ADD COLUMN IF NOT EXISTS options jsonb NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS account_leases(
 id uuid PRIMARY KEY, connector_id uuid NOT NULL REFERENCES connectors(id), scope text NOT NULL,
 expires_at timestamptz NOT NULL DEFAULT now()+interval '90 seconds');
CREATE INDEX IF NOT EXISTS lease_account ON account_leases(connector_id,expires_at);
CREATE TABLE IF NOT EXISTS link_cache(
 cache_key text PRIMARY KEY, connector_id uuid NOT NULL REFERENCES connectors(id), ciphertext text NOT NULL,
 expires_at timestamptz NOT NULL, mapping_version bigint NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
 id bigserial PRIMARY KEY, category text NOT NULL, entity text NOT NULL DEFAULT '',
 message text NOT NULL, details jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS audit_time ON audit(created_at DESC);
CREATE TABLE IF NOT EXISTS sessions(token_hash text PRIMARY KEY, expires_at timestamptz NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS rate_limits(key text PRIMARY KEY, count integer NOT NULL, reset_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS operation_leases(key text PRIMARY KEY, owner text NOT NULL, expires_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS playback_demands(id uuid PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS playback_demand_account ON playback_demands(connector_id,expires_at);
CREATE TABLE IF NOT EXISTS download_deletions(id uuid PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id),torrent_hash text NOT NULL,owner text NOT NULL DEFAULT '',job_id uuid NOT NULL,mode text NOT NULL,name text NOT NULL,state text NOT NULL DEFAULT 'queued',proof jsonb NOT NULL DEFAULT '{}',error text NOT NULL DEFAULT '',lease_until timestamptz,created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),UNIQUE(connector_id,torrent_hash));
INSERT INTO schema_version(version) VALUES(1) ON CONFLICT DO NOTHING;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS archived_at timestamptz;
CREATE TABLE IF NOT EXISTS playback_leases(
 viewer text NOT NULL,item_id text NOT NULL,connector_id uuid NOT NULL REFERENCES connectors(id),
 state text NOT NULL DEFAULT 'reserved',created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),expires_at timestamptz NOT NULL,
 PRIMARY KEY(viewer,item_id));
CREATE INDEX IF NOT EXISTS playback_account ON playback_leases(connector_id,expires_at);
ALTER TABLE playback_leases ADD COLUMN IF NOT EXISTS media_source_id text NOT NULL DEFAULT '';
ALTER TABLE playback_leases ADD COLUMN IF NOT EXISTS delivery text NOT NULL DEFAULT '';
ALTER TABLE playback_leases ADD COLUMN IF NOT EXISTS intake_hold_until timestamptz;
ALTER TABLE playback_leases ADD COLUMN IF NOT EXISTS last_position_ticks bigint;
ALTER TABLE playback_leases ADD COLUMN IF NOT EXISTS last_position_at timestamptz;
CREATE TABLE IF NOT EXISTS playback_starts(
 id bigserial PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id),item_id text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS playback_start_window ON playback_starts(connector_id,created_at);
CREATE TABLE IF NOT EXISTS media_operations(
 id uuid PRIMARY KEY,kind text NOT NULL,title text NOT NULL DEFAULT '',job_id uuid,
 state text NOT NULL DEFAULT 'queued',details jsonb NOT NULL DEFAULT '{}',error text NOT NULL DEFAULT '',
 created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),archived_at timestamptz);
CREATE TABLE IF NOT EXISTS feeds(
 id uuid PRIMARY KEY,name text NOT NULL,kind text NOT NULL,provider text NOT NULL DEFAULT '',
 secret text NOT NULL,config jsonb NOT NULL DEFAULT '{}',enabled boolean NOT NULL DEFAULT false,
 next_run timestamptz NOT NULL DEFAULT now(),lease_until timestamptz,failures integer NOT NULL DEFAULT 0,
 last_success timestamptz,last_error text NOT NULL DEFAULT '',created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS feed_entries(
 id uuid PRIMARY KEY,feed_id uuid NOT NULL REFERENCES feeds(id),fingerprint text NOT NULL,
 title text NOT NULL,secret text NOT NULL DEFAULT '',size bigint NOT NULL DEFAULT 0,
 identity jsonb NOT NULL DEFAULT '{}',job_id uuid REFERENCES jobs(id),state text NOT NULL DEFAULT 'pending',
 created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(feed_id,fingerprint));
CREATE TABLE IF NOT EXISTS search_results(id uuid PRIMARY KEY,secret text NOT NULL,expires_at timestamptz NOT NULL);
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS next_run timestamptz NOT NULL DEFAULT now();
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0;
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS error text NOT NULL DEFAULT '';
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS transferred_at timestamptz;
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS manual_run boolean NOT NULL DEFAULT false;
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS display_title text NOT NULL DEFAULT '';
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS transfer_started_at timestamptz;
ALTER TABLE feeds ADD COLUMN IF NOT EXISTS manual_requested boolean NOT NULL DEFAULT false;
ALTER TABLE resources ADD COLUMN IF NOT EXISTS emby_source_id text NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS replica_tasks(
 id uuid PRIMARY KEY,source_id uuid NOT NULL REFERENCES resources(id),target_id uuid NOT NULL REFERENCES connectors(id),
 state text NOT NULL DEFAULT 'queued',context jsonb NOT NULL DEFAULT '{}',attempts integer NOT NULL DEFAULT 0,
 error text NOT NULL DEFAULT '',lease_until timestamptz,next_run timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),UNIQUE(source_id,target_id));
ALTER TABLE resources ADD COLUMN IF NOT EXISTS expires_at timestamptz;
ALTER TABLE resources ADD COLUMN IF NOT EXISTS retired_at timestamptz;
ALTER TABLE resources ADD COLUMN IF NOT EXISTS provider_file_id text NOT NULL DEFAULT '';
ALTER TABLE resources ADD COLUMN IF NOT EXISTS provider_hash text NOT NULL DEFAULT '';
ALTER TABLE resources ADD COLUMN IF NOT EXISTS last_seen_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS resource_cloud_path ON resources(connector_id,(path COLLATE "C")) WHERE connector_id IS NOT NULL AND retired_at IS NULL;
CREATE INDEX IF NOT EXISTS resource_cloud_relocation ON resources(connector_id,((labels->'relocation')->>'target')) WHERE retired_at IS NULL AND labels?'relocation';
CREATE INDEX IF NOT EXISTS resource_cloud_missing ON resources(connector_id,missing_since) WHERE available AND missing_since IS NOT NULL;
ALTER TABLE index_cursors ADD COLUMN IF NOT EXISTS scan_started_at timestamptz NOT NULL DEFAULT now();
CREATE TABLE IF NOT EXISTS remote_delete_receipts(
 resource_id uuid PRIMARY KEY REFERENCES resources(id),state text NOT NULL DEFAULT 'prepared',
 proof jsonb NOT NULL,attempts integer NOT NULL DEFAULT 0,error text NOT NULL DEFAULT '',
 created_at timestamptz NOT NULL DEFAULT now(),completed_at timestamptz);
CREATE TABLE IF NOT EXISTS disk_reservations(job_id uuid PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,bytes bigint NOT NULL,updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS source_search_cache(key text PRIMARY KEY,value text NOT NULL,expires_at timestamptz NOT NULL);
ALTER TABLE source_search_cache ADD COLUMN IF NOT EXISTS fetched_at timestamptz NOT NULL DEFAULT now();
CREATE TABLE IF NOT EXISTS resource_deletions(id uuid PRIMARY KEY,resource_id uuid NOT NULL,secret text NOT NULL,state text NOT NULL DEFAULT 'pending',attempts integer NOT NULL DEFAULT 0,error text NOT NULL DEFAULT '',next_run timestamptz NOT NULL DEFAULT now(),lease_until timestamptz,updated_at timestamptz NOT NULL DEFAULT now());
ALTER TABLE resource_deletions ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'manual';
ALTER TABLE resource_deletions ADD COLUMN IF NOT EXISTS emby_item_id text NOT NULL DEFAULT '';
ALTER TABLE resource_deletions ADD COLUMN IF NOT EXISTS emby_source_id text NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS resource_deletions_iso ON resource_deletions(resource_id,state) WHERE origin='iso';
CREATE INDEX IF NOT EXISTS resource_deletions_native ON resource_deletions(emby_item_id) WHERE state='completed' AND emby_item_id<>'';
CREATE TABLE IF NOT EXISTS resource_suppressions(key text PRIMARY KEY,created_at timestamptz NOT NULL DEFAULT now());
ALTER TABLE resource_suppressions ADD COLUMN IF NOT EXISTS removed_at timestamptz;
-- Only a finished, transactional deletion can release a legacy path guard.
UPDATE resource_suppressions s SET removed_at=created_at WHERE s.removed_at IS NULL AND EXISTS
  (SELECT 1 FROM resource_deletions d WHERE d.state='completed' AND d.updated_at=s.created_at);
CREATE INDEX IF NOT EXISTS resource_reserved_strm ON resources ((labels->>'library_path'));
ALTER TABLE requests ADD COLUMN IF NOT EXISTS archived_at timestamptz;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS job_record_state text NOT NULL DEFAULT '';
ALTER TABLE requests ADD COLUMN IF NOT EXISTS job_record_id uuid;
CREATE TABLE IF NOT EXISTS account_waiters(id uuid PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS account_waiters_live ON account_waiters(connector_id,expires_at);

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS username text;
ALTER TABLE subscriptions DROP CONSTRAINT IF EXISTS subscriptions_interval_seconds_check;
ALTER TABLE subscriptions ADD CONSTRAINT subscriptions_interval_seconds_check CHECK(interval_seconds BETWEEN 600 AND 604800);
CREATE TABLE IF NOT EXISTS proxy_transfers(id uuid PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,viewer text NOT NULL,bytes bigint NOT NULL DEFAULT 0,expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS proxy_transfers_live ON proxy_transfers(expires_at);
ALTER TABLE proxy_transfers ADD COLUMN IF NOT EXISTS system_probe boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS pt_download_reservations(job_key text PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,bytes bigint NOT NULL CHECK(bytes>=0),proof jsonb NOT NULL DEFAULT '{}',created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS pt_download_reservations_day ON pt_download_reservations(connector_id,created_at);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS inventory_next_run timestamptz NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS jobs_request_inventory ON jobs(inventory_next_run) WHERE state='blocked' AND context->>'dispatch_hold'='true' AND archived_at IS NULL;
CREATE INDEX IF NOT EXISTS resources_request_inventory ON resources((identity->>'source'),(identity->>'media_id'),(identity->>'media_type')) WHERE available AND verified_at IS NOT NULL AND emby_item_id<>'' AND retired_at IS NULL;
CREATE INDEX IF NOT EXISTS jobs_pending_files ON jobs USING gin((context->'files') jsonb_path_ops) WHERE state NOT IN ('completed','cancelled');
CREATE INDEX IF NOT EXISTS jobs_inventory_files ON jobs USING gin((context->'files') jsonb_path_ops) WHERE state='completed';
CREATE TABLE IF NOT EXISTS resource_repairs(
 resource_id uuid PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,
 state text NOT NULL DEFAULT 'queued',context jsonb NOT NULL DEFAULT '{}',attempts integer NOT NULL DEFAULT 0,
 error text NOT NULL DEFAULT '',next_run timestamptz NOT NULL DEFAULT now(),lease_until timestamptz,
 updated_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS resource_repairs_due ON resource_repairs(next_run) WHERE state='queued';
CREATE TABLE IF NOT EXISTS account_task_waiters(
 id uuid PRIMARY KEY,connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS account_task_waiters_live ON account_task_waiters(connector_id,expires_at);

CREATE TABLE IF NOT EXISTS recovery_codes(key text PRIMARY KEY,username text NOT NULL,purpose text NOT NULL,code_hash text NOT NULL,address_hash text NOT NULL,attempts integer NOT NULL DEFAULT 0,expires_at timestamptz NOT NULL,created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS subtitle_files(connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,path text NOT NULL,size bigint NOT NULL,fingerprint text NOT NULL,seen_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(connector_id,path));
CREATE TABLE IF NOT EXISTS subtitle_jobs(resource_id uuid PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,state text NOT NULL DEFAULT 'queued',error text NOT NULL DEFAULT '',attempts integer NOT NULL DEFAULT 0,next_run timestamptz NOT NULL DEFAULT now(),lease_until timestamptz,updated_at timestamptz NOT NULL DEFAULT now());
ALTER TABLE subtitle_jobs ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS subtitle_jobs_due ON subtitle_jobs(next_run) WHERE state='queued';
-- -1 = existing queue not yet classified, 0 = discovery, 1 = known sidecar, 2 = requested
ALTER TABLE subtitle_jobs ADD COLUMN IF NOT EXISTS priority smallint NOT NULL DEFAULT -1;
ALTER TABLE subtitle_jobs ALTER COLUMN priority SET DEFAULT 0;
CREATE INDEX IF NOT EXISTS subtitle_priority_due ON subtitle_jobs(priority DESC,next_run) WHERE state='queued';
CREATE INDEX IF NOT EXISTS subtitle_directory ON subtitle_files(connector_id,lower(regexp_replace(path,'/[^/]+$','')));
CREATE INDEX IF NOT EXISTS subtitle_siblings ON resources(connector_id,regexp_replace(path,'/[^/]+$','')) WHERE available AND retired_at IS NULL;
CREATE TABLE IF NOT EXISTS mirror_demands(source_id uuid PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,reason text NOT NULL,expires_at timestamptz NOT NULL,created_at timestamptz NOT NULL DEFAULT now());

ALTER TABLE mirror_demands ADD COLUMN IF NOT EXISTS next_run timestamptz NOT NULL DEFAULT now();
CREATE TABLE IF NOT EXISTS cloud_share_receipts(id uuid PRIMARY KEY,owner_key text UNIQUE NOT NULL,connector_id uuid REFERENCES connectors(id) ON DELETE SET NULL,task_id uuid REFERENCES replica_tasks(id) ON DELETE SET NULL,source_id uuid REFERENCES resources(id) ON DELETE SET NULL,secret text NOT NULL DEFAULT '',file_id text NOT NULL DEFAULT '',state text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),expires_at timestamptz NOT NULL DEFAULT now()+interval '1 day',next_run timestamptz NOT NULL DEFAULT now(),lease_until timestamptz,attempts integer NOT NULL DEFAULT 0,error text NOT NULL DEFAULT '');

CREATE TABLE IF NOT EXISTS dian_unlocks(connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,candidate text NOT NULL,day date NOT NULL,cost integer NOT NULL CHECK(cost>=0),state text NOT NULL,secret text NOT NULL DEFAULT '',PRIMARY KEY(connector_id,candidate));
CREATE TABLE IF NOT EXISTS mirror_heat(viewer text NOT NULL,item_id text NOT NULL,media_source_id text NOT NULL,last_seen timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(viewer,item_id,media_source_id));
CREATE INDEX IF NOT EXISTS mirror_heat_recent ON mirror_heat(last_seen);

-- Host-proven container incarnation ownership; never applied to playback leases.
CREATE OR REPLACE FUNCTION jw_lease_owner() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.lease_until IS NOT NULL AND (TG_OP='INSERT' OR NEW.lease_until IS DISTINCT FROM OLD.lease_until) THEN
  NEW.owner_instance:=nullif(current_setting('jianwei.owner',true),'');
 END IF;
 RETURN NEW;
END $$;
ALTER TABLE account_leases ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE account_leases ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
ALTER TABLE account_waiters ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE account_waiters ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
ALTER TABLE account_task_waiters ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE account_task_waiters ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE jobs ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
DROP TRIGGER IF EXISTS jw_owner ON jobs;
CREATE TRIGGER jw_owner BEFORE INSERT OR UPDATE OF lease_until ON jobs FOR EACH ROW EXECUTE FUNCTION jw_lease_owner();
ALTER TABLE replica_tasks ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE replica_tasks ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
DROP TRIGGER IF EXISTS jw_owner ON replica_tasks;
CREATE TRIGGER jw_owner BEFORE INSERT OR UPDATE OF lease_until ON replica_tasks FOR EACH ROW EXECUTE FUNCTION jw_lease_owner();
ALTER TABLE resource_automation ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE resource_automation ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
DROP TRIGGER IF EXISTS jw_owner ON resource_automation;
CREATE TRIGGER jw_owner BEFORE INSERT OR UPDATE OF lease_until ON resource_automation FOR EACH ROW EXECUTE FUNCTION jw_lease_owner();
ALTER TABLE feed_entries ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE feed_entries ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
DROP TRIGGER IF EXISTS jw_owner ON feed_entries;
CREATE TRIGGER jw_owner BEFORE INSERT OR UPDATE OF lease_until ON feed_entries FOR EACH ROW EXECUTE FUNCTION jw_lease_owner();
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE subscriptions ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
DROP TRIGGER IF EXISTS jw_owner ON subscriptions;
CREATE TRIGGER jw_owner BEFORE INSERT OR UPDATE OF lease_until ON subscriptions FOR EACH ROW EXECUTE FUNCTION jw_lease_owner();

ALTER TABLE mirror_demands ADD COLUMN IF NOT EXISTS client_secret text NOT NULL DEFAULT '';

ALTER TABLE feeds ADD COLUMN IF NOT EXISTS owner_instance text;
ALTER TABLE feeds ALTER COLUMN owner_instance SET DEFAULT nullif(current_setting('jianwei.owner',true),'');
DROP TRIGGER IF EXISTS jw_owner ON feeds;
CREATE TRIGGER jw_owner BEFORE INSERT OR UPDATE OF lease_until ON feeds FOR EACH ROW EXECUTE FUNCTION jw_lease_owner();

CREATE TABLE IF NOT EXISTS emby_playback_sessions(
 connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,
 token_hash text NOT NULL, user_id text NOT NULL, expires_at timestamptz NOT NULL,
 PRIMARY KEY(connector_id,token_hash));
ALTER TABLE emby_playback_sessions ADD COLUMN IF NOT EXISTS device_key text NOT NULL DEFAULT '';
ALTER TABLE emby_playback_sessions ADD COLUMN IF NOT EXISTS device_name text NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS emby_active_devices(
 connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,
 user_id text NOT NULL, device_key text NOT NULL, device_name text NOT NULL,
 item_id text NOT NULL, expires_at timestamptz NOT NULL,
 PRIMARY KEY(connector_id,user_id,device_key));

CREATE TABLE IF NOT EXISTS lite_emby_members(
 owner_key text PRIMARY KEY, connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE,
 user_id text NOT NULL, username text NOT NULL, UNIQUE(connector_id,user_id));
CREATE TABLE IF NOT EXISTS lite_emby_member_sessions(
 token_hash text PRIMARY KEY, owner_key text NOT NULL REFERENCES lite_emby_members(owner_key) ON DELETE CASCADE,
 expires_at timestamptz NOT NULL, checked_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS lite_emby_saved_passwords(
 connector_id uuid NOT NULL REFERENCES connectors(id) ON DELETE CASCADE, user_id text NOT NULL,
 encrypted text NOT NULL, PRIMARY KEY(connector_id,user_id));

-- Recover legacy jobs blocked after a conclusively empty selected share.
-- The worker reuses the original job and safely chooses a replacement.
WITH recovered AS (
UPDATE jobs j SET state='searching',next_run=now(),attempt=0,updated_at=now()
WHERE j.state IN ('blocked','failed') AND j.archived_at IS NULL AND NOT j.cancel_requested
 AND (j.lease_until IS NULL OR j.lease_until<now())
 AND j.last_error IN ('确认所选合集中没有目标集数，请重新选择来源','所选分享已取消或过期，请重新选择来源')
 AND EXISTS (SELECT 1 FROM feeds f WHERE f.id::text=j.context->>'dian_feed_id'
  AND f.config->>'intake_scan_complete'='true' AND f.config->>'intake_scan_failure' IS DISTINCT FROM 'review'
  AND NOT EXISTS (SELECT 1 FROM feed_entries e WHERE e.feed_id=f.id AND e.state<>'filtered'))
RETURNING j.id),
retired_failure AS (
 UPDATE outbox SET sent_at=now() WHERE job_id IN (SELECT id FROM recovered)
  AND sent_at IS NULL AND payload->>'stage'='failed')
UPDATE requests SET status='accepted',updated_at=now()
WHERE job_id IN (SELECT id FROM recovered) AND status='failed' AND archived_at IS NULL;

-- Keep dashboard and worker lookups bounded on a shared, low-memory host.
CREATE INDEX IF NOT EXISTS jobs_page ON jobs ((archived_at IS NOT NULL),created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS jobs_recent ON jobs ((state IN ('cancelled','failed')),updated_at DESC)
  WHERE archived_at IS NULL AND context->>'subscription_scope_excluded' IS DISTINCT FROM 'true';
CREATE INDEX IF NOT EXISTS jobs_lease ON jobs (lease_until) WHERE lease_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_active ON jobs (state,next_run) WHERE archived_at IS NULL
  AND NOT cancel_requested AND state NOT IN ('completed','failed','cancelled');
CREATE INDEX IF NOT EXISTS requests_job ON requests (job_id);
CREATE INDEX IF NOT EXISTS resources_page ON resources (updated_at DESC,id DESC) WHERE retired_at IS NULL;
CREATE INDEX IF NOT EXISTS resources_verified_copy ON resources (provider_hash,size)
  WHERE available AND retired_at IS NULL AND verified_at IS NOT NULL AND emby_item_id<>'';
CREATE INDEX IF NOT EXISTS resources_native_series ON resources ((identity->>'source'),(identity->>'media_id'))
  WHERE available AND retired_at IS NULL AND emby_item_id<>'';
CREATE INDEX IF NOT EXISTS resources_thumbnail ON resources ((identity->>'source'),(identity->>'media_id'),verified_at DESC)
  WHERE available AND retired_at IS NULL AND verified_at IS NOT NULL AND identity->>'media_type'='tv';
CREATE INDEX IF NOT EXISTS resources_strm_anchor ON resources ((labels->>'strm_anchor'))
  WHERE available AND retired_at IS NULL AND labels->>'strm_anchor' IS NOT NULL;
CREATE INDEX IF NOT EXISTS resources_replica_of ON resources ((labels->>'replica_of'))
  WHERE available AND retired_at IS NULL AND labels->>'replica_of' IS NOT NULL;
CREATE INDEX IF NOT EXISTS resources_disc ON resources (updated_at) WHERE retired_at IS NULL AND lower(path) LIKE '%.iso';
CREATE INDEX IF NOT EXISTS resources_versions ON resources (emby_item_id,emby_source_id,expires_at)
  WHERE available AND retired_at IS NULL AND verified_at IS NOT NULL AND emby_item_id<>'' AND NOT labels?'invalid_media';
CREATE INDEX IF NOT EXISTS automation_recent ON resource_automation (created_at DESC);
CREATE INDEX IF NOT EXISTS automation_running ON resource_automation (state,next_run) WHERE state IN ('queued','running');
CREATE INDEX IF NOT EXISTS audit_errors ON audit (created_at) WHERE category LIKE '%error%';
-- The codec counter reads progress. Without it, a large queue can force a
-- heap scan and detoast job contexts even when the dashboard only needs counts.
CREATE INDEX IF NOT EXISTS jobs_dashboard_stages ON jobs (state,updated_at) INCLUDE (archived_at,lease_until,next_run,progress)
  WHERE NOT cancel_requested AND NOT context?'duplicate_of'
    AND context->>'subscription_scope_excluded' IS DISTINCT FROM 'true';
DROP INDEX IF EXISTS jobs_dashboard_pipeline;

-- Substring search must also work for one/two-character names and arbitrary
-- paths. Keep the three searchable values together, away from large labels.
CREATE TABLE IF NOT EXISTS resource_search_names (
  id uuid PRIMARY KEY REFERENCES resources(id) ON UPDATE CASCADE ON DELETE CASCADE,
  path text NOT NULL, identity_text text NOT NULL, title text
);

-- Keep status predicates in the same transaction as source changes. Expiry is
-- evaluated by readers, so an expiring copy does not require a timer or write.
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS updated_at timestamptz;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS category text;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS pending boolean;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS unmatched boolean;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS mapped boolean;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS expires_at timestamptz;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS item text;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS source text;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS media_type text;
-- A missing timestamp alone can be a grace-period observation. A disabled
-- account alone is also not proof of a missing file.
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS source_missing boolean NOT NULL DEFAULT false;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS damaged boolean NOT NULL DEFAULT false;
ALTER TABLE resource_search_names ADD COLUMN IF NOT EXISTS cloud_iso boolean NOT NULL DEFAULT false;

-- Keep the matching and import queues disjoint even for legacy or incomplete
-- identities. An old identity is not evidence for a replacement file.
CREATE OR REPLACE FUNCTION jw_resource_stage(v_available boolean,v_missing timestamptz,
 v_item text,v_identity jsonb,v_labels jsonb) RETURNS text LANGUAGE SQL IMMUTABLE AS $$
 SELECT CASE
   WHEN v_labels ?| array['invalid_media','stream_mismatch'] THEN 'damaged'
   WHEN NOT v_available OR v_missing IS NOT NULL OR v_item<>''
     OR v_labels ?| array['primary_deleted','mapping_quarantine'] THEN ''
   WHEN v_labels?'content_changed' THEN 'unmatched'
   -- Keep auxiliary links consistent with media.valid_identity before reuse.
   WHEN v_identity?'metadata_links' AND jsonb_typeof(v_identity->'metadata_links')<>'object' THEN 'unmatched'
   WHEN v_identity?'metadata_links' AND EXISTS (
     SELECT 1 FROM jsonb_each_text(v_identity->'metadata_links') AS l
     WHERE l.value IS NULL OR CASE l.key
       WHEN 'bangumi' THEN l.value !~ '^[1-9][0-9]{0,9}$'
       WHEN 'tvmaze' THEN coalesce(v_identity->>'media_type','') NOT IN ('tv','series') OR l.value !~ '^[1-9][0-9]{0,9}$'
       WHEN 'openlibrary' THEN l.value !~ '^OL[0-9]{1,12}W$'
       ELSE true END) THEN 'unmatched'
   WHEN (v_identity->>'source' IN ('tmdb','tvdb') AND btrim(v_identity->>'media_id') ~ '^0*[1-9][0-9]*$')
     OR (v_identity->>'source' IN ('local_music','musicbrainz') AND v_identity->>'media_type'='music'
         AND v_identity->>'media_id' ~* '^([a-f0-9]{32}|[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12})$')
     THEN 'pending'
   ELSE 'unmatched' END
$$;
CREATE OR REPLACE FUNCTION jw_resource_search_name() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE stage text;
BEGIN
  IF NEW.retired_at IS NOT NULL THEN
    IF TG_OP='UPDATE' AND OLD.retired_at IS NULL THEN
      DELETE FROM resource_search_names WHERE id=NEW.id;
    END IF;
    RETURN NULL;
  END IF;
  stage:=jw_resource_stage(NEW.available,NEW.missing_since,NEW.emby_item_id,NEW.identity,NEW.labels);
  INSERT INTO resource_search_names (id,path,identity_text,title,updated_at,category,pending,unmatched,mapped,expires_at,item,source,media_type,source_missing,damaged,cloud_iso)
    VALUES(NEW.id,NEW.path,NEW.identity::text,NEW.labels->>'title',NEW.updated_at,coalesce(NEW.identity->>'category',NEW.labels->>'category'),
      stage='pending',stage='unmatched',
      NEW.available AND NEW.verified_at IS NOT NULL AND NEW.emby_item_id<>'' AND stage<>'damaged',
      NEW.expires_at,NEW.emby_item_id,NEW.emby_source_id,NEW.identity->>'media_type',NOT NEW.available AND NEW.missing_since IS NOT NULL,
      stage='damaged',NEW.connector_id IS NOT NULL AND lower(NEW.path) LIKE '%.iso')
    ON CONFLICT(id) DO UPDATE SET path=excluded.path,identity_text=excluded.identity_text,title=excluded.title,
      updated_at=excluded.updated_at,category=excluded.category,pending=excluded.pending,unmatched=excluded.unmatched,
      mapped=excluded.mapped,expires_at=excluded.expires_at,item=excluded.item,source=excluded.source,media_type=excluded.media_type,
      source_missing=excluded.source_missing,damaged=excluded.damaged,cloud_iso=excluded.cloud_iso;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS jw_search_name ON resources;
CREATE TRIGGER jw_search_name AFTER INSERT OR UPDATE OF path,identity,labels,retired_at,updated_at,available,missing_since,verified_at,
  emby_item_id,emby_source_id,expires_at,connector_id ON resources FOR EACH ROW EXECUTE FUNCTION jw_resource_search_name();
-- On upgrade only rewrite absent or stale projection rows, not the entire catalog.
INSERT INTO resource_search_names (id,path,identity_text,title,updated_at,category,pending,unmatched,mapped,expires_at,item,source,media_type,source_missing,damaged,cloud_iso)
  SELECT id,path,identity::text,labels->>'title',updated_at,coalesce(identity->>'category',labels->>'category'),
    stage='pending',stage='unmatched',
    available AND verified_at IS NOT NULL AND emby_item_id<>'' AND stage<>'damaged',
    expires_at,emby_item_id,emby_source_id,identity->>'media_type',NOT available AND missing_since IS NOT NULL,
    stage='damaged',is_iso FROM resources r CROSS JOIN LATERAL (
      SELECT jw_resource_stage(r.available,r.missing_since,r.emby_item_id,r.identity,r.labels) AS stage,
        r.connector_id IS NOT NULL AND lower(r.path) LIKE '%.iso' AS is_iso OFFSET 0) s
  WHERE retired_at IS NULL AND NOT EXISTS (SELECT 1 FROM resource_search_names n WHERE n.id=r.id AND n.updated_at IS NOT NULL
    AND n.source_missing=(NOT r.available AND r.missing_since IS NOT NULL)
    AND n.pending=(s.stage='pending') AND n.unmatched=(s.stage='unmatched')
    AND n.damaged=(s.stage='damaged') AND n.cloud_iso=s.is_iso)
  ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at,category=excluded.category,pending=excluded.pending,
    unmatched=excluded.unmatched,mapped=excluded.mapped,expires_at=excluded.expires_at,item=excluded.item,
    source=excluded.source,media_type=excluded.media_type,path=excluded.path,title=excluded.title,identity_text=excluded.identity_text,
    source_missing=excluded.source_missing,damaged=excluded.damaged,cloud_iso=excluded.cloud_iso;
CREATE INDEX IF NOT EXISTS search_names_by_presence ON resource_search_names(source_missing,updated_at DESC,id DESC);
DROP INDEX IF EXISTS search_names_page;
CREATE INDEX IF NOT EXISTS search_versions ON resource_search_names(item,source,expires_at) INCLUDE (media_type) WHERE mapped;
CREATE INDEX IF NOT EXISTS download_history ON jobs(updated_at DESC)
  WHERE context?'downloader_seen' OR context?'accounting' OR (policy->>'mode' IN ('local','upload_then_delete') AND state='downloading');

-- The ordinary queue tests archived_at IS NULL. PostgreSQL does not match
-- that predicate to the archived_at IS NOT NULL expression in jobs_page.
CREATE INDEX IF NOT EXISTS jobs_live_page ON jobs (created_at DESC,id DESC)
  WHERE archived_at IS NULL;
CREATE INDEX IF NOT EXISTS jobs_active_ids ON jobs (id)
  WHERE NOT cancel_requested AND state NOT IN ('completed','failed','cancelled');
CREATE INDEX IF NOT EXISTS jobs_intake_counts ON jobs (state)
  WHERE archived_at IS NULL AND NOT cancel_requested AND context->>'automatic_origin'='true'
    AND state IN ('blocked','verifying','scraping','importing');

-- Current attention items are sparse in a long audit history. Match attention.CATEGORIES.
CREATE INDEX IF NOT EXISTS audit_attention_recent ON audit (id DESC)
  WHERE category IN ('replica_error','subtitles_error','task_error','channel_notification_error','recognition_manual','recognition_error','worker_error','index_error','source_error','sync_error','gateway_failover','subscription_error');

-- Derived tables use only scalar arguments and trigger cleanup so restoring
-- a backup from before this migration can still drop the source tables.
-- Narrow, transactional projections. Only active rows carry derived flags;
-- worker decisions are validated and locked against the original jobs.
CREATE TABLE IF NOT EXISTS job_workset (
 id uuid PRIMARY KEY, state text, progress integer,
 next_run timestamptz, lease_until timestamptz, created_at timestamptz, cancel_requested boolean,
 automatic boolean, manual boolean, immediate boolean, foreground boolean,
 held boolean, omitted boolean, last_error text
) WITH (fillfactor=78);
CREATE OR REPLACE FUNCTION jw_work_entry(v_id uuid,
 v_state text,
 v_progress integer,
 v_next_run timestamptz,
 v_lease_until timestamptz,
 v_created_at timestamptz,
 v_cancel_requested boolean,
 v_context jsonb,
 v_policy jsonb,
 v_last_error text) RETURNS job_workset LANGUAGE SQL IMMUTABLE AS $$
 SELECT v_id,v_state,v_progress,v_next_run,v_lease_until,v_created_at,v_cancel_requested,
   coalesce(v_context->>'automatic_origin','')='true',coalesce(v_context->>'manual_run','')='true',
   coalesce(v_context->>'run_now','')='true',
   (coalesce(v_policy->>'_request_origin','')='true' OR v_policy ? '_subscription_id'
     OR v_context ? 'search_result_id' OR coalesce(v_context->>'manual_run','')='true'
     OR coalesce(v_context->>'dedup_dependency','')='true'),
   coalesce(v_context->>'dispatch_hold','')='true',
   coalesce(v_context->>'subscription_scope_excluded','')='true',left(v_last_error,160)
$$;
CREATE OR REPLACE FUNCTION jw_work_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP='TRUNCATE' THEN TRUNCATE job_workset; RETURN NULL; END IF;
  IF TG_OP='DELETE' THEN DELETE FROM job_workset WHERE id=OLD.id; RETURN NULL; END IF;
  IF NEW.archived_at IS NOT NULL OR NEW.state IN ('completed','failed','cancelled') THEN
    DELETE FROM job_workset WHERE id=NEW.id;
  ELSE
    INSERT INTO job_workset SELECT * FROM jw_work_entry(NEW.id,NEW.state,NEW.progress,NEW.next_run,NEW.lease_until,NEW.created_at,NEW.cancel_requested,NEW.context,NEW.policy,NEW.last_error)
      ON CONFLICT(id) DO UPDATE SET state=excluded.state,progress=excluded.progress,next_run=excluded.next_run,
        lease_until=excluded.lease_until,created_at=excluded.created_at,cancel_requested=excluded.cancel_requested,
        automatic=excluded.automatic,manual=excluded.manual,immediate=excluded.immediate,
        foreground=excluded.foreground,held=excluded.held,omitted=excluded.omitted,last_error=excluded.last_error;
  END IF;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS jw_work_update ON jobs;
DROP TRIGGER IF EXISTS jw_work_reset ON jobs;
CREATE TRIGGER jw_work_reset AFTER TRUNCATE ON jobs EXECUTE FUNCTION jw_work_update();
CREATE TRIGGER jw_work_update AFTER DELETE OR INSERT OR UPDATE OF archived_at,state,progress,next_run,lease_until,created_at,
 cancel_requested,context,policy,last_error ON jobs FOR EACH ROW EXECUTE FUNCTION jw_work_update();
TRUNCATE job_workset;
INSERT INTO job_workset SELECT w.* FROM jobs j CROSS JOIN LATERAL jw_work_entry(j.id,j.state,j.progress,j.next_run,j.lease_until,j.created_at,j.cancel_requested,j.context,j.policy,j.last_error) w
 WHERE j.archived_at IS NULL AND j.state NOT IN ('completed','failed','cancelled');
CREATE INDEX IF NOT EXISTS jw_active_leases ON job_workset(lease_until) WHERE lease_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS jw_scan_leases ON index_cursors(lease_until) WHERE lease_until IS NOT NULL;

-- Re-evaluate linked job liveness and the recognition version on every read.
-- File identity and the last snapshot are compared once per changed resource.
CREATE TABLE IF NOT EXISTS intake_readiness (
 id uuid PRIMARY KEY, snapshot_version jsonb,
 linked_job text, retry_at bigint, disc boolean, recognition text
);
CREATE OR REPLACE FUNCTION jw_intake_entry(v_id uuid,
 v_labels jsonb,
 v_path text,
 v_size bigint,
 v_provider_hash text,
 v_identity jsonb) RETURNS intake_readiness LANGUAGE SQL STABLE AS $$
 SELECT v_id, CASE WHEN v_labels->'automation_snapshot'=jsonb_build_array(
   v_path,v_size,v_provider_hash,v_identity,v_labels->'automation_snapshot'->4)
   THEN v_labels->'automation_snapshot'->4 END,
   coalesce(v_labels->>'intake_job_id',''),
   CASE WHEN v_labels->>'automation_retry_at' ~ '^[0-9]{1,18}$' THEN (v_labels->>'automation_retry_at')::bigint END,
   v_labels?'disc_image',v_labels->'recognition'->>'state'
$$;
CREATE OR REPLACE FUNCTION jw_intake_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP='TRUNCATE' THEN TRUNCATE intake_readiness; RETURN NULL; END IF;
  IF TG_OP='DELETE' THEN DELETE FROM intake_readiness WHERE id=OLD.id; RETURN NULL; END IF;
  IF NEW.available AND NEW.retired_at IS NULL AND NEW.emby_item_id='' AND NEW.connector_id IS NOT NULL THEN
    INSERT INTO intake_readiness SELECT * FROM jw_intake_entry(NEW.id,NEW.labels,NEW.path,NEW.size,NEW.provider_hash,NEW.identity)
      ON CONFLICT(id) DO UPDATE SET snapshot_version=excluded.snapshot_version,linked_job=excluded.linked_job,
      retry_at=excluded.retry_at,disc=excluded.disc,recognition=excluded.recognition;
  ELSE
    DELETE FROM intake_readiness WHERE id=NEW.id;
  END IF;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS jw_intake_update ON resources;
DROP TRIGGER IF EXISTS jw_intake_reset ON resources;
CREATE TRIGGER jw_intake_reset AFTER TRUNCATE ON resources EXECUTE FUNCTION jw_intake_update();
CREATE TRIGGER jw_intake_update AFTER DELETE OR INSERT OR UPDATE OF available,retired_at,emby_item_id,connector_id,
 path,size,provider_hash,identity,labels ON resources FOR EACH ROW EXECUTE FUNCTION jw_intake_update();
TRUNCATE intake_readiness;
INSERT INTO intake_readiness SELECT w.* FROM resources r CROSS JOIN LATERAL jw_intake_entry(r.id,r.labels,r.path,r.size,r.provider_hash,r.identity) w
 WHERE r.available AND r.retired_at IS NULL AND r.emby_item_id='' AND r.connector_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS directory_checks(
 connector_id uuid NOT NULL, path text NOT NULL, not_found_at timestamptz, parent_at timestamptz,
 next_run timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(connector_id,path),
 FOREIGN KEY(connector_id,path) REFERENCES index_cursors(connector_id,path) ON DELETE CASCADE ON UPDATE CASCADE);
CREATE INDEX IF NOT EXISTS cursor_children ON index_cursors(connector_id,path COLLATE "C");
CREATE INDEX IF NOT EXISTS cursor_refresh ON index_cursors(connector_id,refresh_requested_at) WHERE refresh_requested_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS season_rechecks(
 season text PRIMARY KEY, next_run timestamptz NOT NULL, revision bigint NOT NULL DEFAULT 1);
