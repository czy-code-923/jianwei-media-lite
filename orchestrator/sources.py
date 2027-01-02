"""Download eligibility is separate from search credentials and cloud storage."""
import math,time,uuid
from fastapi import HTTPException
from . import db,media
from .adapters import adapter,UpstreamError,Deferred
from .security import digest,redacted_error

KINDS={'mteam','torznab','rss','dianying'}

def normalize(policy):
    p=dict(policy)
    p['source_mode']=p.get('source_mode') or ('only' if p.get('site_ids') else 'auto')
    if p['source_mode'] not in ('auto','prefer','only'):raise HTTPException(400,'下载来源模式无效')
    try:p['site_ids']=list(dict.fromkeys(str(uuid.UUID(str(x))) for x in p.get('site_ids',[])))
    except (ValueError,TypeError):raise HTTPException(400,'请选择有效的下载来源')
    if len(p['site_ids'])>100 or p['source_mode']!='auto' and not p['site_ids']:raise HTTPException(400,'指定或优先来源时请选择至少一个站点 / RSS')
    return p

def reason(row):
    cfg=row['config']
    if not row.get('enabled') or cfg.get('deleted') or cfg.get('deleting'):return '连接已停用'
    if row['kind']=='mteam' and cfg.get('search_only'):return '此馒头连接仅用于检索，请在下载来源开启自动获取'
    if not cfg.get('download_enabled',True):return cfg.get('download_reason') or '管理员已暂停下载，检索可继续'
    if float(cfg.get('download_paused_until',0) or 0)>time.time():return '下载暂停期限尚未结束'
    floor=float(cfg.get('ratio_floor',0) or 0)
    if floor and not (row['kind']=='mteam' and cfg.get('ratio_auto')):
        if cfg.get('ratio_current') is None:return '尚未登记分享率，暂缓本站下载'
        if floor>float(cfg['ratio_current']):return '手工登记的分享率低于本站下载下限'
    if row.get('circuit_until') and row['circuit_until'].timestamp()>time.time():return '站点正在退避 / 熔断'
    return ''

def catalog():
    return {str(x['id']):x for x in db.connectors(enabled=False) if x['kind'] in KINDS}

def searchable(row,policy):
    if not row or not row['enabled'] or row['config'].get('deleted') or row['config'].get('deleting'):return False
    if row.get('circuit_until') and row['circuit_until'].timestamp()>time.time():return False
    allowed=policy.get('site_ids',[])
    parent=row['config'].get('download_site_id')
    return policy.get('source_mode','only' if allowed else 'auto')!='only' or str(row['id']) in allowed or parent in allowed

def eligible(row,policy,rows):
    if not searchable(row,policy) or reason(row):return False
    parent=row['config'].get('download_site_id')
    if parent and (parent not in rows or reason(rows[parent])):return False
    return True


def delivery_mode(row,candidate,policy):
    mode=policy.get('mode')
    if not mode:return None
    if candidate.get('kind')=='cloud_share':return mode if mode=='cloud_direct' else None
    if mode!='cloud_direct':return mode
    if policy.get('_request_pt_upload') and (policy.get('primary_account') or policy.get('account_ids')):
        return 'upload_then_delete'
    fallback=(row or {}).get('config',{}).get('torrent_storage_fallback')
    if (row or {}).get('kind')=='mteam' and policy.get('_storage_inherited') and fallback in ('local','upload_then_delete'):
        return fallback
    return None

def fingerprint(candidate):return digest(str(candidate['source'])+'\0'+str(candidate['id']))


def with_lookup(policy,identity,meta):
    # Keep the task identity/asset key and PT titles unchanged. Only the
    # interactive page search needs the canonical TMDB title and date.
    result={k:v for k,v in policy.items() if k!='_dian_lookup'}
    if identity.get('source','tmdb')!='tmdb' or str(meta.get('id'))!=str(identity.get('media_id')):return result
    date=str(meta.get('first_air_date' if identity.get('media_type')=='tv' else 'release_date') or '')
    fields={'title':meta.get('name') or meta.get('title') or meta.get('_title') or ''}
    if date[:4].isdecimal():fields['year']=int(date[:4])
    imdb=(meta.get('external_ids') or {}).get('imdb_id') or meta.get('imdb_id')
    if imdb:fields['imdb_id']=imdb
    return result|{'_dian_lookup':fields}


def search_key(row,identity,title):
    if row['kind']=='dianying':
        scope=':'.join(str(identity.get(k,'')) for k in ('source','media_type','media_id','season'))
        credential=digest((row.get('secret') or '')+str(bool(row['config'].get('allow_unlock'))))
        return digest('dian-search-v3:'+str(row['id'])+':'+credential+':'+scope)
    return digest('source-poll:'+str(row['id'])+':'+('rss' if row['kind']=='rss' else title))


def next_search_delay(identity,title,policy,selected=None):
    rows=catalog()
    keys={search_key(row,identity,title) for row in rows.values() if eligible(row,policy,rows)
          and not row['config'].get('subscription_only') and (not policy.get('_dian_existing_only') or row['kind']=='dianying')}
    if not keys or selected:return 300
    with db.tx() as c:
        result=c.execute("""SELECT count(*) AS cached,min(extract(epoch FROM expires_at-now())) AS seconds
            FROM source_search_cache WHERE key=ANY(%s) AND expires_at>now()""",(list(keys),)).fetchone()
    wait=math.ceil(result['seconds']) if result['seconds'] is not None else 300
    if policy.get('_subscription_id') and policy.get('_follow_poll_seconds'):
        wait=min(wait,max(600,int(policy['_follow_poll_seconds'])))
    return max(30,wait if result['cached']==len(keys) else min(300,wait))


def acquired_collections(identity):
    """Reuse a successfully acquired pack across episodes, without a site visit."""
    with db.tx() as c:
        rows=c.execute("""SELECT coalesce(f.config->'dian_candidate',j.context->'candidate') AS candidate
          FROM feeds f JOIN jobs j ON j.id::text=f.config->>'intake_job_id'
            OR (NOT (f.config ? 'intake_job_id') AND j.context->>'dian_feed_id'=f.id::text)
          WHERE j.identity->>'source'=%s AND j.identity->>'media_id'=%s
          AND j.identity->>'media_type'=%s AND j.identity->>'season'=%s
          AND f.config->>'deleted' IS DISTINCT FROM 'true'
          AND NOT (f.config ? 'intake_scan_failure')
          AND coalesce(f.config->'dian_candidate',j.context->'candidate')->>'kind'='cloud_share'
          ORDER BY j.updated_at DESC LIMIT 100""",(identity.get('source'),str(identity.get('media_id')),identity.get('media_type'),str(identity.get('season',0)))).fetchall()
    return [r['candidate']|{'dian_unlocked':True} for r in rows if media.candidate_scope(r['candidate']).get('pack')]


def known_empty_candidates(identity):
    if not identity.get('episode'):return []
    from .workflow import SHARE_RETRY_SECONDS
    with db.tx() as c:
        rows=c.execute("""SELECT f.config->'dian_candidate' AS candidate FROM feeds f
          WHERE f.config->>'intake_superseded'='true'
          AND f.config->>'intake_scan_complete'='true'
          AND f.config->>'deleted' IS DISTINCT FROM 'true'
          AND coalesce((f.config->>'intake_superseded_at')::bigint,0)>%s
          AND f.config->'identity'->>'source'=%s AND f.config->'identity'->>'media_id'=%s
          AND f.config->'identity'->>'media_type'='tv'
          AND f.config->'identity'->>'season'=%s
          AND f.config->'identity'->>'episode_start'=%s AND f.config->'identity'->>'episode_end'=%s
          AND NOT EXISTS(SELECT 1 FROM feed_entries e WHERE e.feed_id=f.id AND e.state<>'filtered')
          LIMIT 100""",(int(time.time())-SHARE_RETRY_SECONDS,identity.get('source'),str(identity['media_id']),
                         str(identity['season']),str(identity['episode']),str(identity['episode']))).fetchall()
    return [fingerprint(row['candidate']) for row in rows if row['candidate']]


def comparable_size(candidate):
    size=int(candidate.get('size') or 0)
    scope=media.candidate_scope(candidate)
    if not scope.get('pack'):return size
    count=len(set(scope.get('episodes') or []))
    if not count and scope.get('start') and scope.get('end'):
        count=max(0,scope['end']-scope['start']+1)
    return size//count if count else 0


def rank(candidates,policy,rows,rejected=(), *, browse_only=False):
    selected={};preferred=policy.get('site_ids',[]);desired=policy.get('quality','2160p')
    for x in candidates:
        row=rows.get(str(x.get('source')));key=fingerprint(x)
        if key in rejected or not (searchable(row,policy) if browse_only else eligible(row,policy,rows)):continue
        if policy.get('_dian_existing_only') and (x.get('kind')!='cloud_share' or not x.get('dian_unlocked')):continue
        if not browse_only and policy.get('mode') and not delivery_mode(row,x,policy):continue
        from . import pt_accounting
        billing=pt_accounting.billing_source(row,rows)
        if not browse_only and pt_accounting.blocked_reason(billing,x):continue
        size=int(x.get('size',0));seeders=int(x.get('seeders',0))
        cloud_slice=bool(policy.get('_cloud_episode') and x.get('kind')=='cloud_share' and media.candidate_scope(x).get('pack'))
        if size<0 or not size and not x.get('rss') or (size>float(policy.get('max_size_gb',1000))*1024**3 and not cloud_slice) or seeders<=0:continue
        if policy.get('upgrade') and policy.get('upgrade_quality') and media.resolution_rank(media.quality(x['title'])['resolution'])<media.resolution_rank(desired):continue
        previous=selected.get(key)
        if previous is None or x.get('dian_unlocked') and not previous.get('dian_unlocked'):
            selected[key]=dict(x)
    def key(x):
        row=rows[x['source']];cfg=row['config'];source=cfg.get('download_site_id') or x['source']
        prefer=int(source in preferred or x['source'] in preferred)
        quality=media.quality(x['title'])['resolution']
        scope=media.candidate_scope(x)
        preferred_source=prefer if policy.get('source_mode')=='prefer' else 0
        unlocked_pack=bool(x.get('kind')=='cloud_share' and x.get('dian_unlocked') and scope.get('pack'))
        unlocked=bool(x.get('kind')=='cloud_share' and x.get('dian_unlocked'))
        group=policy.get('_range_targets') or ()
        reusable=int(bool(group and x.get('kind')=='cloud_share' and scope.get('start') and scope.get('pack')
                 and not policy.get('_prefer_single_episode') and
                 (set(group).issubset(scope['episodes']) if scope.get('episodes')
                  else scope['start']<=min(group) and scope['end']>=max(group))))
        free=x.get('kind')=='cloud_share' and x.get('dian_cost')==0
        single=int(bool(policy.get('_prefer_single_episode') and not scope.get('pack')))
        # A bare season may be inspected without spending points, but a
        # confirmed episode or range takes precedence over that guess.
        explicit=int(not (policy.get('_cloud_episode') and unlocked_pack and not scope.get('start')))
        exact=int(bool(policy.get('_subscription_id') and policy.get('_cloud_episode') and scope.get('start') and not scope.get('pack')))
        if policy.get('_prefer_large_release'):
            return (preferred_source,explicit,quality==desired,media.resolution_rank(quality),unlocked,free,reusable,single,unlocked_pack,
                    exact,comparable_size(x),int(cfg.get('download_priority',50)),int(x['seeders']),fingerprint(x))
        return (preferred_source,explicit,quality==desired,unlocked,free,reusable,single,unlocked_pack,media.resolution_rank(quality),
                int(cfg.get('download_priority',50)),int(x['seeders']),-int(x['size']),fingerprint(x))
    return sorted(selected.values(),key=key,reverse=True)

def resume_dian(pending,identity,titles,policy,rejected):
    rows=catalog()
    row=rows.get(str(pending.get('source')))
    if not row or row['kind']!='dianying' or row['config'].get('subscription_only'):return []
    if not media.matches(pending,identity,titles):return []
    if not pending.get('dian_unlocked') and not row['config'].get('allow_unlock'):return []
    excluded=set(rejected)|set(known_empty_candidates(identity))
    return rank([pending],dict(policy,_cloud_episode=bool(identity.get('episode'))),rows,excluded)


def query(row,identity,title,policy,force=False):
    from .security import seal,unseal
    from .automation import settings
    cfg=settings();rss=row['kind']=='rss'
    interval=int(policy.get('rss_interval_seconds',cfg['rss_seconds']) if rss else policy.get('api_interval_seconds',cfg['api_seconds']))
    interval=max(600 if rss else 3600,min(604800,interval))
    key=search_key(row,identity,title)
    if row['kind']=='dianying':
        interval=max(900,min(86400,int(row['config'].get('poll_seconds',1800))))
        # Share one season response across jobs, including previously cached
        # results with a longer TTL than the current subscription window.
        if policy.get('_subscription_id') and policy.get('_follow_poll_seconds'):
            interval=min(interval,max(600,int(policy['_follow_poll_seconds'])))
        owner=str(uuid.uuid4())
        with db.tx() as c:
            cached=c.execute("SELECT value FROM source_search_cache WHERE key=%s AND expires_at>now() AND fetched_at>now()-%s*interval '1 second'",(key,interval)).fetchone()
            if cached and not force:return unseal(cached['value'])
            wait=c.execute("""SELECT owner,ceil(extract(epoch FROM expires_at-now())) AS seconds
              FROM operation_leases WHERE key=%s AND expires_at>now()""",('dian-wait:'+key,)).fetchone()
            if wait and (not force or wait['owner']=='login'):
                reason='癫影需要站点验证或登录已失效' if wait['owner']=='login' else '癫影页面响应超时，同季检索合并等待'
                from .dianying import BrowserWaiting
                raise BrowserWaiting(reason,retry_after=max(30,int(wait['seconds'])))
            won=c.execute("""INSERT INTO operation_leases(key,owner,expires_at) VALUES(%s,%s,now()+interval '3 minutes')
                ON CONFLICT(key) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at
                WHERE operation_leases.expires_at<now() RETURNING owner""",(key,owner)).fetchone()
        if not won:
            if cached:return unseal(cached['value'])
            raise Deferred('同一剧季的癫影检索已在进行',retry_after=30)
        try:
            lookup=policy.get('_dian_lookup') or {}
            scoped=identity|{k:lookup[k] for k in ('year','imdb_id') if lookup.get(k)}
            try:items=adapter(row).search(scoped,lookup.get('title') or title)
            except UpstreamError as error:
                # A failed page read is not an empty season. Suppress a fan-out
                # of browsers for all the other episodes waiting on the same page.
                if error.status in (401,403,502,504):
                    with db.tx() as c:
                        c.execute("""INSERT INTO operation_leases VALUES(%s,%s,now()+%s*interval '1 second')
                            ON CONFLICT(key) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at""",
                            ('dian-wait:'+key,'login' if error.status in (401,403) else 'page',min(3600,error.retry_after)))
                raise
            with db.tx() as c:
                c.execute("DELETE FROM operation_leases WHERE key=%s",('dian-wait:'+key,))
                c.execute("""INSERT INTO source_search_cache(key,value,expires_at) VALUES(%s,%s,now()+%s*interval '1 second')
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at,fetched_at=now()""",(key,seal(items),interval))
            return items
        finally:
            with db.tx() as c:c.execute('DELETE FROM operation_leases WHERE key=%s AND owner=%s',(key,owner))
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,52))',(key,))
        cached=c.execute('SELECT value FROM source_search_cache WHERE key=%s AND expires_at>now()',(key,)).fetchone()
        if cached and (not force or rss):return unseal(cached['value'])
        items=adapter(row).search(identity,title)
        c.execute("INSERT INTO source_search_cache(key,value,expires_at) VALUES(%s,%s,now()+%s*interval '1 second') ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at",(key,seal(items),interval))
        return items

def collect(identity,title,titles,policy,selected=None,rejected=(),force_api=False, *, browse_only=False, season_numbers=(), refresh_dian=False):
    from . import rss_rules
    # A cloud collection's advertised total is not the size of the one episode
    # we transfer. The per-file limit is still enforced by the share worker.
    policy=dict(policy,_cloud_episode=bool(identity.get('episode')))
    rows=catalog()
    if selected:
        # Explicit candidate pins a release; account bans and pause rules still apply.
        scoped=dict(policy,source_mode='only',site_ids=[selected['source']])
        return rank([selected] if media.matches(selected,identity,titles) else [],scoped,rows,rejected)
    rejected=set(rejected)|set(known_empty_candidates(identity))
    scoped_identities=[media.season_identity(identity,n) for n in season_numbers] or [identity]
    matches=media.browse_targets if browse_only else media.matches
    cached=[x for x in [*(x for scoped in scoped_identities for x in acquired_collections(scoped)),*rss_rules.candidates(identity)]
            if matches(x,identity,titles)]
    single_auto=bool(identity.get('episode') and not force_api)
    candidates=rank([x for x in cached if not single_auto or x.get('kind')=='cloud_share' or not media.candidate_scope(x).get('pack')],policy,rows,rejected,browse_only=browse_only)
    # A suitable already-fetched release avoids extra PT search requests. If it
    # fails or misses requested quality, search all allowed APIs with rate limits.
    if (not force_api and not refresh_dian and not season_numbers and not policy.get('_prefer_large_release') and candidates
            and (not single_auto or media.candidate_scope(candidates[0]).get('start'))
            and (not policy.get('_prefer_single_episode') or not media.candidate_scope(candidates[0]).get('pack'))
            and media.quality(candidates[0]['title'])['resolution']==policy.get('quality','2160p')):
        preferred=policy.get('site_ids',[])
        winner=rows[candidates[0]['source']]
        if policy.get('source_mode')!='prefer' or candidates[0]['source'] in preferred or winner['config'].get('download_site_id') in preferred:return candidates
    unavailable=[]
    for row in rows.values():
        if not (searchable(row,policy) if browse_only else eligible(row,policy,rows)) or row['config'].get('subscription_only'):continue
        if policy.get('_dian_existing_only') and row['kind']!='dianying':continue
        # Only Dianying needs one upstream query per season. PT/RSS searches
        # are title-based, and their results are constrained locally.
        for scoped in scoped_identities if row['kind']=='dianying' else (identity,):
            try:
                candidates.extend(x for x in query(row,scoped,title,policy,force_api or (refresh_dian and row['kind']=='dianying'))
                                  if matches(x,scoped,titles))
            except UpstreamError as e:
                if not isinstance(e,Deferred):db.audit('source_error',redacted_error(e),row['id'])
                unavailable.append(e)
    ranked=rank([x for x in candidates if not single_auto or x.get('kind')=='cloud_share' or not media.candidate_scope(x).get('pack')],policy,rows,rejected,browse_only=browse_only)
    if not ranked and unavailable:
        # Throttled or busy sources did not give an empty search result.
        error=min(unavailable,key=lambda e:e.retry_after)
        message='来源检索未完成，'+redacted_error(error)
        delay=max(30,int(error.retry_after))
        if browse_only:raise HTTPException(503,message,headers={'Retry-After':str(delay)})
        from .dianying import BrowserWaiting
        if isinstance(error,BrowserWaiting):raise BrowserWaiting(message,status=error.status,retry_after=delay)
        raise Deferred(message,retry_after=delay)
    return ranked
