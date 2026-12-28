"""Hot-reloadable task lanes; provider and ffprobe limits stay independent."""
import os
from pathlib import Path
from . import db,background_budget,resource_budget

PRESETS={'quiet':{'label':'节制','background_concurrency':1,'workflow_concurrency':1,'recognition_concurrency':1,'transfer_concurrency':1},
         'balanced':{'label':'均衡 · 推荐','background_concurrency':2,'workflow_concurrency':2,'recognition_concurrency':2,'transfer_concurrency':1},
         'fast':{'label':'批量整理','background_concurrency':4,'workflow_concurrency':4,'recognition_concurrency':2,'transfer_concurrency':2}}
CGROUP=Path('/sys/fs/cgroup')
MIB=1024**2
MAX_TOTAL=8
LANE_LIMITS={'workflow_concurrency':8,'recognition_concurrency':6,'transfer_concurrency':4}
STAGES={'search_concurrency':('searching',),'verify_concurrency':('verifying',),
        'import_concurrency':('importing','scraping')}

def host():
    try:
        values={line.split(':',1)[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:','MemAvailable:'))}
        return {'cpu_threads':os.cpu_count() or 1,'memory_total_mib':values['MemTotal']//1048576,'memory_available_mib':values['MemAvailable']//1048576}
    except (OSError,ValueError,KeyError):return {'cpu_threads':1,'memory_total_mib':0,'memory_available_mib':0}

def configured(cfg):
    return {k:max(1,min(cap,int(cfg.get(k,1)))) for k,cap in LANE_LIMITS.items()}


def stage_limits(cfg,workflow_limit):
    return {key:min(workflow_limit,int(cfg[key])) if cfg.get(key) is not None else workflow_limit for key in STAGES}

def worker_memory():
    result={}
    try:
        ceiling=(CGROUP/'memory.max').read_text().strip()
        current=int((CGROUP/'memory.current').read_text())
        stats={k:int(v) for k,v in (line.split() for line in (CGROUP/'memory.stat').read_text().splitlines())}
        # Linux charges page cache to the reader's cgroup. Inactive pages and
        # reclaimable inode/dentry slabs are not an exhausted Python heap.
        reclaimable=min(current,max(0,stats.get('inactive_file',0))+max(0,stats.get('slab_reclaimable',0)))
        result={'current_bytes':current,'limit_bytes':int(ceiling) if ceiling!='max' else None,
                'reclaimable_bytes':reclaimable,'working_set_bytes':current-reclaimable,'anonymous_bytes':stats.get('anon',0)}
    except (OSError,ValueError):pass
    try:
        full=next(line for line in (CGROUP/'memory.pressure').read_text().splitlines() if line.startswith('full '))
        result['stall_avg10']=float(dict(x.split('=',1) for x in full.split()[1:])['avg10'])
    except (OSError,ValueError,KeyError,StopIteration):pass
    return result

def codec_limit(cfg,import_limit,shared,host_free,worker_free,accounts=None):
    """A probe holds both an import slot and native memory outside the Python worker."""
    requested=max(1,min(3,int(cfg.get('codec_concurrency',1))))
    cap=min(requested,import_limit)
    reasons=[]
    if cap<requested:reasons.append('当前业务或入库准入为 '+str(cap))
    if accounts is not None:
        from .play_capacity import probe_limit
        disks=[r['config'] for r in accounts if r['kind']=='openlist' and not r['config'].get('playback_helper_for')]
        servers=[int(r['config'].get('concurrency',1)) for r in accounts if r['kind']=='emby']
        if disks:
            capacity=sum(min(2,probe_limit(c)) for c in disks)
            if capacity<requested:reasons.append('网盘探测与后台额度合计 '+str(capacity)+'，单盘双路还需至少 3 个有效同播名额，留 1 个给播放')
            cap=min(cap,capacity)
        if servers:
            if min(servers)<requested:reasons.append('Emby 连接并发上限 '+str(min(servers)))
            cap=min(cap,min(servers))
    if cap>1:
        if not shared.get('shared_ready') or any(shared.get(k) is None for k in
                ('emby_available_bytes','shared_available_bytes')) or not host_free:
            reasons.append('等待主机和 Emby 容器余量采样，暂按单路核验')
            cap=1
        else:
            # Additional native ffprobe processes share Emby's separate
            # cgroup and PID ceiling. Never use the host estimate alone.
            thresholds=[('主机可用内存',host_free,416,704),
                        ('服务组可用内存',shared['shared_available_bytes']//MIB,224,384),
                        ('Emby 可用内存',shared['emby_available_bytes']//MIB,192,320),
                        ('工作容器可用内存',worker_free,96,144)]
            for name,free,two,three in thresholds:
                if free is None:continue
                safe=3 if free>=three else 2 if free>=two else 1
                if safe<cap:
                    reasons.append(f'{name}约 {free} MiB，暂限 {safe} 路')
                    cap=safe
            room=shared.get('emby_pid_room')
            if room is not None and room<12*cap:
                cap=max(1,room//12)
                reasons.append('Emby 进程和线程余量不足，暂限 '+str(cap)+' 路')
    return cap,reasons


def probe_accounts(c):
    return c.execute("""SELECT kind,config FROM connectors WHERE enabled
        AND kind IN ('openlist','emby') AND config->>'deleted' IS DISTINCT FROM 'true'
        AND config->>'deleting' IS DISTINCT FROM 'true'""").fetchall()


def decision(cfg,*,drive_limits=False,conn=None):
    values=configured(cfg);info=host();memory=worker_memory();reasons=[]
    requested=max(1,min(MAX_TOTAL,int(cfg.get('background_concurrency',1))))
    shared=resource_budget.snapshot()
    available=info.get('memory_available_mib',0)
    # Keep headroom for the host and other services. Budget extra admissions
    # independently in the effective shared slice and the worker container.
    worker_free=(memory['limit_bytes']-memory['working_set_bytes'])//MIB if memory.get('limit_bytes') else None
    shared_free=shared['shared_available_bytes']//MIB if shared.get('shared_available_bytes') is not None else None
    limits=[]
    if available or info.get('memory_total_mib'):
        limits.append((max(1,1+(available-256)//96),'宿主机可用内存约 '+str(available)+' MiB'))
    if shared_free is not None:
        limits.append((max(1,shared_free//64),'Lite 共享内存余量约 '+str(shared_free)+' MiB'))
    if worker_free is not None:
        limits.append((max(1,worker_free//48),'Lite 工作容器内存余量约 '+str(worker_free)+' MiB'))
    total=min([requested,*[limit for limit,_ in limits]])
    reasons.extend(reason for limit,reason in limits if limit<requested)
    if background_budget.busy(memory_floor_mib=0):
        total=1;reasons.append('主机 CPU 或磁盘 I/O 处于高压')
    if memory.get('limit_bytes') and memory['working_set_bytes']>memory['limit_bytes']*.85:
        total=1;reasons.append('Lite 工作容器工作集超过内存上限 85%')
    if memory.get('stall_avg10',0)>=2:
        total=1;reasons.append('Lite 工作容器出现持续内存回收等待')
    budget={'host_available_mib':available,'shared_available_mib':shared_free,'worker_available_mib':worker_free,
            'shared_limit_mib':round(shared['memory_limit_bytes']/MIB) if shared.get('memory_limit_bytes') else None}
    effective={k:min(value,total) for k,value in values.items()}
    stages=stage_limits(cfg,effective['workflow_concurrency'])
    accounts=None
    if conn is not None:accounts=probe_accounts(conn)
    elif drive_limits:
        with db.tx() as c:accounts=probe_accounts(c)
    stages['codec_concurrency'],notes=codec_limit(cfg,stages['import_concurrency'],shared,available,worker_free,accounts)
    if shared.get('emby_available_bytes') is not None:
        budget['emby_available_mib']=shared['emby_available_bytes']//MIB
    return {'configured':values,'effective':effective,'stage_limits':stages,'codec_reasons':notes,
            'configured_total':requested,'effective_total':total,'reasons':reasons,'worker_memory':memory,'memory_budget':budget}

def limits(cfg):return decision(cfg)['effective']

def snapshot(cfg):
    info=host()
    recommendation='balanced' if info['cpu_threads']>=4 and info['memory_available_mib']>=2048 else 'quiet'
    from . import lite_worker
    activity=db.setting('queue_activity',{}) or lite_worker.activity() or {}
    import time
    age=max(0,int(time.time()-activity.get('at',0)))
    # The API is a different cgroup. Never present its memory decision as the
    # worker's live admission setting when the worker heartbeat is missing.
    with db.tx() as c:
        from .lite_storage import BUDGET_WAIT
        waiting=c.execute("""SELECT count(*) FILTER(WHERE state='searching' AND next_run<=now() AND NOT held
            AND (lease_until IS NULL OR lease_until<now())) AS ready,
            count(*) FILTER(WHERE state IN ('verifying','importing') AND next_run<=now() AND (lease_until IS NULL OR lease_until<now())) AS intake_ready,
            count(*) FILTER(WHERE state='verifying' AND next_run<=now() AND (lease_until IS NULL OR lease_until<now())) AS verify_ready,
            count(*) FILTER(WHERE state IN ('importing','scraping') AND next_run<=now() AND (lease_until IS NULL OR lease_until<now())) AS import_ready,
            count(*) FILTER(WHERE state='importing' AND progress IN (96,97) AND next_run<=now()
                AND (lease_until IS NULL OR lease_until<now())) AS codec_ready,
            count(*) FILTER(WHERE state='importing' AND next_run>now() AND last_error LIKE 'Emby 正在识别%%') AS emby_wait,
            count(*) FILTER(WHERE next_run>now() AND (last_error LIKE '账号限速%%' OR last_error LIKE '账号并发%%' OR last_error LIKE '账号正在熔断%%')) AS account_wait,
            count(*) FILTER(WHERE state NOT IN ('completed','failed','cancelled') AND next_run>now()) AS deferred,
            count(*) FILTER(WHERE state='blocked' AND held) AS held,
            count(*) FILTER(WHERE state='verifying') AS file_pending,
            count(*) FILTER(WHERE state IN ('importing','scraping') AND progress<90) AS organize_pending,
            count(*) FILTER(WHERE state IN ('importing','scraping') AND progress BETWEEN 90 AND 94) AS mapping_pending,
            count(*) FILTER(WHERE state IN ('importing','scraping') AND progress=95) AS artwork_pending,
            count(*) FILTER(WHERE state IN ('importing','scraping') AND progress>=96) AS codec_pending,
            count(*) FILTER(WHERE state IN ('verifying','importing') AND last_error=%s) AS metadata_wait
            FROM job_workset WHERE NOT cancel_requested AND NOT omitted""",(BUDGET_WAIT,)).fetchone()
        batches=c.execute("""SELECT coalesce(sum(greatest(0,jsonb_array_length(ids)-cursor)),0) AS queued,
             coalesce(sum(greatest(0,jsonb_array_length(ids)-cursor)) FILTER(WHERE last_error=%s),0) AS metadata_wait,
             coalesce(sum(greatest(0,jsonb_array_length(ids)-cursor)) FILTER(WHERE next_run>now() AND
             (last_error LIKE '账号限速%%' OR last_error LIKE '账号并发%%' OR last_error LIKE '账号正在熔断%%')),0) AS account_wait
             FROM resource_automation WHERE state IN ('queued','running')""",(BUDGET_WAIT,)).fetchone()
        waiting['recognition_queued']=batches['queued'];waiting['recognition_metadata_wait']=batches['metadata_wait']
        waiting['recognition_provider_wait']=batches['account_wait']
    from .queue_service import stage_activity
    return {'host':info,'recommended':recommendation,'presets':PRESETS,'configured':configured(cfg),'waiting':waiting,
            'effective':activity.get('effective',{}),'activity':activity,'heartbeat_age_seconds':age,'stale':age>=30,
            'configured_total':int(cfg.get('background_concurrency',1)),'effective_total':activity.get('effective_total'),
            'stages':stage_activity(),'stage_limits':activity.get('stage_limits',{}),
            'codec_configured':cfg.get('codec_concurrency',1),'codec_reasons':activity.get('codec_reasons',[]),
            'reasons':activity.get('reasons',[]),'worker_memory':activity.get('worker_memory',{}),'memory_budget':activity.get('memory_budget',{}),
            'note':'宿主机余量、Lite 共享预算和工作容器余量共同决定可接任务数。限额变化只影响后续准入，网盘限流和播放优先独立生效。'}
