"""Bounded subtitle sidecars on SSD; never download video to discover subtitles."""
import hashlib,json,posixpath,re,time,uuid
from pathlib import Path
from urllib.parse import urljoin,urlsplit
import httpx
from psycopg.types.json import Jsonb
from . import db,config,media
from .adapters import OpenList,UpstreamError,Deferred
from .security import cloud_path,digest,endpoint,local_path,redacted_error

EXT={'.srt','.ass','.ssa','.vtt','.sub','.idx'}
MAX_BYTES=8*1024*1024
FOLDERS={'subs','sub','subtitles','subtitle','字幕','外挂字幕','外掛字幕'}

# Import queues work before Emby supplies its ID. Keep already queued jobs
# dormant during a path check so they can resume when the mapping returns.
SOURCE_READY="""r.available AND r.retired_at IS NULL AND r.missing_since IS NULL
    AND (r.expires_at IS NULL OR r.expires_at>now()) AND NOT r.labels?'owned_replica'
    AND NOT r.labels?'primary_deleted' AND NOT r.labels?'mapping_quarantine'"""
CHECKABLE=SOURCE_READY+" AND r.emby_item_id<>'' AND r.labels?'library_path'"


def observe(c,account,path,entry):
    size=int(entry.get('size') or 0)
    if Path(path).suffix.lower() not in EXT or not 0<size<=MAX_BYTES:return
    stamp=digest(json.dumps([size,entry.get('modified'),entry.get('hash_info',{})],sort_keys=True))
    changed=c.execute("""INSERT INTO subtitle_files(connector_id,path,size,fingerprint) VALUES(%s,%s,%s,%s)
        ON CONFLICT(connector_id,path) DO UPDATE SET size=excluded.size,fingerprint=excluded.fingerprint,seen_at=now()
        WHERE subtitle_files.fingerprint<>excluded.fingerprint""",(account['id'],path,size,stamp)).rowcount
    if not changed:return
    parent=Path(path).parent
    if parent.name.casefold() in FOLDERS:parent=parent.parent
    resources=c.execute(f"""SELECT id,path,identity,labels FROM resources r WHERE connector_id=%s
        AND {SOURCE_READY} AND (emby_item_id<>'' OR labels?'library_path')
        AND regexp_replace(path,'/[^/]+$','')=%s
        ORDER BY id LIMIT 1000""",(account['id'],parent.as_posix().rstrip('/'))).fetchall()
    matched=[r['id'] for r in resources if matches(r,path)]
    if matched:
        c.execute("""INSERT INTO subtitle_jobs(resource_id,priority) SELECT unnest(%s::uuid[]),1
            ON CONFLICT(resource_id) DO UPDATE SET state='queued',next_run=now(),error='',attempts=0,
            priority=greatest(subtitle_jobs.priority,1),revision=subtitle_jobs.revision+1""",(matched,))



def indexed(c,r):
    parent=posixpath.dirname(r['path']).rstrip('/')
    dirs=[parent.lower(),*(parent.lower()+'/'+d for d in sorted(FOLDERS))]
    files=c.execute("""SELECT path,size,fingerprint FROM subtitle_files WHERE connector_id=%s
        AND lower(regexp_replace(path,'/[^/]+$',''))=ANY(%s)
        ORDER BY path LIMIT 1001""",(r['connector_id'],dirs)).fetchall()
    if len(files)>1000:
        # Large seasons must not lose episodes after the first thousand files.
        from .joined_episode import span
        identity=r.get('identity') or {}
        episode=identity.get('episode')
        if episode and not span(identity):
            files=c.execute("""SELECT path,size,fingerprint FROM subtitle_files WHERE connector_id=%s
                AND lower(regexp_replace(path,'/[^/]+$',''))=ANY(%s)
                AND regexp_replace(path,'^.*/','') ~ %s ORDER BY path LIMIT 1000""",
                (r['connector_id'],dirs,r'(^|[^0-9])0*'+str(int(episode))+r'([^0-9]|$)')).fetchall()
    return [f for f in files if matches(r,f['path'])][:24]


def restored(c,rid):
    """Revisit tracks seen before the video reached this path or its STRM returned."""
    # The caller owns the resource lock. Read the final mapping, since a
    # failed Emby restoration may require a new import before it is usable.
    r=c.execute(f"""SELECT r.id,r.connector_id,r.path,r.identity,r.labels FROM resources r
        WHERE r.id=%s AND r.connector_id IS NOT NULL AND {CHECKABLE}
        AND NOT r.labels ?| array['invalid_media','library_detached','content_changed']""",(rid,)).fetchone()
    if not r:return
    saved=r['labels'].get('subtitles') or {}
    if not any(saved.get(digest(f['path']),{}).get('fingerprint')!=f['fingerprint'] for f in indexed(c,r)):
        return
    # No directory request. A queued job will run on its own after recovery.
    c.execute("""INSERT INTO subtitle_jobs(resource_id,priority) VALUES(%s,1)
        ON CONFLICT(resource_id) DO UPDATE SET state='queued',priority=1,attempts=0,error='',
            next_run=now(),updated_at=now(),revision=subtitle_jobs.revision+1
        WHERE subtitle_jobs.state='completed' AND subtitle_jobs.priority<2
          AND subtitle_jobs.lease_until IS NULL""",(rid,))


def classify(c,r):
    if not r['connector_id']:return 0
    if indexed(c,r):return 1
    # The page scanner has already observed every supported file. It will
    # enqueue newly added sidecars, including those in subtitle subfolders.
    # A long revisit interval does not invalidate a complete directory scan.
    # For older snapshots require proof this exact video was seen in the pass.
    if not r['labels'].get('subtitles') and c.execute("""SELECT 1 FROM index_cursors i
        JOIN resources v ON v.id=%s AND v.connector_id=i.connector_id AND v.path=%s
        WHERE i.connector_id=%s AND i.path=%s AND i.page=1 AND i.failures=0 AND i.last_error=''
        AND i.scan_state?'last_page' AND NOT i.capacity_blocked AND i.refresh_requested_at IS NULL
        AND (i.last_success>now()-interval '24 hours'
             OR v.last_seen_at BETWEEN i.scan_started_at AND i.last_success)""",
        (r['id'],r['path'],r['connector_id'],posixpath.dirname(r['path']))).fetchone():return None
    return 0


def scanned(c,cid,folder,started):
    """Close ordinary negative checks in the scanner's own complete snapshot.

    Changed subtitle files are already queued by observe(). Where a directory
    has indexed tracks, match in the local classifier outside the scan lock.
    Never supersede explicit checks, retries of real tracks or in-flight reads.
    """
    base=folder.rstrip('/')
    dirs=[base.lower(),*(base.lower()+'/'+d for d in sorted(FOLDERS))]
    tracks=c.execute("""SELECT 1 FROM subtitle_files WHERE connector_id=%s
        AND lower(regexp_replace(path,'/[^/]+$',''))=ANY(%s) LIMIT 1""",(cid,dirs)).fetchone()
    c.execute(f"""WITH pending AS (
        SELECT s.resource_id FROM resources r JOIN subtitle_jobs s ON s.resource_id=r.id
        WHERE r.connector_id=%s AND regexp_replace(r.path,'/[^/]+$','')=%s
        AND r.last_seen_at>=%s AND {CHECKABLE} AND NOT r.labels?'subtitles'
        AND s.state='queued' AND s.priority<=0 AND s.lease_until IS NULL
        LIMIT 1024 FOR UPDATE OF s SKIP LOCKED)
        UPDATE subtitle_jobs s SET state=%s,priority=%s,error='',updated_at=now(),next_run=now()
        FROM pending p WHERE s.resource_id=p.resource_id""",
        (cid,base,started,'queued' if tracks else 'completed',-1 if tracks else 0))


def enqueue(rid,*,manual=False):
    with db.tx() as c:
        r=c.execute(f"SELECT id,connector_id,path,labels,identity FROM resources r WHERE id=%s AND {SOURCE_READY} FOR UPDATE",(rid,)).fetchone()
        if not r:return
        level=2 if manual else classify(c,r)
        if level is None:
            c.execute("""INSERT INTO subtitle_jobs(resource_id,state) VALUES(%s,'completed')
                ON CONFLICT(resource_id) DO UPDATE SET state='completed',priority=0,error='',updated_at=now()
                WHERE subtitle_jobs.priority<=0 AND subtitle_jobs.lease_until IS NULL""",(rid,))
            return
        c.execute("""INSERT INTO subtitle_jobs(resource_id,priority) VALUES(%s,%s)
            ON CONFLICT(resource_id) DO UPDATE SET state='queued',next_run=now(),error='',attempts=0,
            revision=subtitle_jobs.revision+1,priority=greatest(subtitle_jobs.priority,excluded.priority)
            WHERE subtitle_jobs.state IN ('completed','failed') OR subtitle_jobs.priority<excluded.priority""",(rid,level))


def classify_pending(c):
    # A bounded, local-only migration. No drive calls and no bulk UPDATE of
    # video rows. A concurrent observe() always wins via its newer revision.
    rows=c.execute(f"""SELECT r.id,r.connector_id,r.path,r.labels,r.identity,s.revision
        FROM subtitle_jobs s JOIN resources r ON r.id=s.resource_id
        WHERE s.state='queued' AND s.priority=-1 AND (s.lease_until IS NULL OR s.lease_until<now())
        AND {CHECKABLE} ORDER BY s.next_run LIMIT 48 FOR UPDATE OF s SKIP LOCKED""").fetchall()
    for row in rows:
        level=classify(c,row)
        c.execute("""UPDATE subtitle_jobs SET priority=%s,state=%s,
            error=CASE WHEN %s THEN '' ELSE error END,updated_at=now()
            WHERE resource_id=%s AND revision=%s""",
            (level or 0,'completed' if level is None else 'queued',level is None,row['id'],row['revision']))
    return len(rows)


def _page_budget(account,rule):
    """Share directory page quota with indexer, then use the normal API slot."""
    from . import scan_schedule,background_budget
    now=int(time.time());cid=str(account['id'])
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922156)')
        if background_budget.playback_active(c):raise Deferred('播放优先，稍后检查字幕目录',retry_after=60)
        row=c.execute("SELECT value FROM settings WHERE key='scan_account_budget'").fetchone()
        gates=row['value'] if row else {}
        gate=gates.get(cid,{})
        turns=scan_schedule.recent(gate,now)
        due=max(gate.get('next',0),turns[-1]+rule['spacing_seconds'] if turns else 0)
        if len(turns)>=rule['pages_per_hour']:due=max(due,turns[0]+3600)
        if due>now:raise Deferred('等待网盘目录扫描额度',retry_after=due-now+1)
        gates[cid]=gate|{'turns':[*turns,now],'next':now+rule['spacing_seconds']}
        c.execute("""INSERT INTO settings(key,value) VALUES('scan_account_budget',%s)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()""",(Jsonb(gates),))


def discover(account,folder,*,requested=False):
    """Read one bounded page, sharing the pass across videos in this folder."""
    from . import scan_schedule,automation
    key='subtitle-dir:'+digest(str(account['id'])+'\0'+folder)
    gate=db.setting(key,{})
    if not gate.get('todo') and time.time()-gate.get('seen',0)<(60 if requested else 21600):
        if not requested or gate.get('requested'):return
    rule=scan_schedule.limits(account,automation.settings())
    # A manual request must not adopt a stale cached automatic listing.
    if requested and not gate.get('requested'):gate={}
    requested=bool(requested or gate.get('todo') and gate.get('requested'))
    todo=gate.get('todo') or [folder]
    current=todo[0];page=gate.get('page',1)
    width=gate.get('width',rule['page_size'])
    _page_budget(account,rule)
    with scan_schedule.page_turn(account):
        data=OpenList(account).list(current,page,refresh=requested and page==1,per_page=width)
    total=data.get('total');content=data.get('content')
    if content is None and total==0:content=[]
    if (not isinstance(content,list) or type(total)!=int or total<0
            or len(content)!=min(width,total-(page-1)*width)
            or gate.get('total',total)!=total):
        db.save_setting(key,{})
        raise Deferred('字幕目录分页变化或未读全，等待重新扫描',retry_after=120)
    with db.tx() as c:
        for entry in content:
            name=entry.get('name','')
            if not name or '/' in name or '\\' in name or name in ('.','..'):continue
            path=posixpath.join(current,name)
            if entry.get('is_dir'):
                if current==folder and name.casefold() in FOLDERS and path not in todo and len(todo)<=len(FOLDERS):
                    todo.append(path)
            else:observe(c,account,path,entry)
    if total<=page*width:
        todo.pop(0);page=0
    if todo:
        pending=dict(todo=todo,page=page+1,width=width,requested=requested)
        if page:pending['total']=total
        db.save_setting(key,pending)
        raise Deferred('按网盘限流继续核对字幕目录下一页',retry_after=rule['spacing_seconds'])
    db.save_setting(key,{'seen':int(time.time()),'requested':requested})


def language(name):
    low=name.casefold();tags=[]
    # Prefer explicit script markers, then ISO and ordinary language labels.
    if re.search(r'zh[-_. ]?hant|cht|繁体|繁體',low):tags.append('chi')
    elif re.search(r'zh[-_. ]?hans|chs|简体|簡體|中字|中文|\b(?:zh|zho|chi)\b',low):tags.append('chi')
    elif re.search(r'\b(?:en|eng|english)\b',low):tags.append('eng')
    elif re.search(r'\b(?:ja|jpn|japanese)\b',low):tags.append('jpn')
    elif re.search(r'\b(?:ko|kor|korean)\b',low):tags.append('kor')
    elif re.search(r'\b(?:ru|rus|russian)\b',low):tags.append('rus')
    for flag in ('forced','default','sdh'):
        if re.search(r'(?i)(?:^|[ ._-])'+flag+r'(?:$|[ ._-])',name):tags.append(flag)
    return tags


def matches(resource,path):
    original=Path(resource['path']);sub=Path(path)
    if sub.parent!=original.parent and not(sub.parent.parent==original.parent and sub.parent.name.casefold() in FOLDERS):return False
    from .release_names import normalize,scope,titles,title_matches
    from . import joined_episode
    def norm(s):return re.sub(r'[\W_]+','',normalize(s).casefold())
    identity=resource.get('identity') or {}
    pair=joined_episode.span(identity)
    if pair and not joined_episode.matches(identity,sub.name):return False
    if sub.stem.casefold()==original.stem.casefold() or sub.stem.casefold().startswith(original.stem.casefold()+'.'):return True
    if pair:
        return joined_episode.matches(identity,original.name) and any(
            name and title_matches(sub.stem,name) for name in titles(original.stem))
    expected=(identity.get('season'),identity.get('episode')) if identity.get('episode') else media.episode_number(original.name)
    hint=scope(sub.stem)
    if hint.get('pack') or hint.get('conflict'):return False
    if expected:
        bare=re.fullmatch(r'(?i)(?:\[(\d{1,4})\]|(\d{1,4}))(?:v\d+)?(?:[ ._-].*)?',sub.stem)
        number=hint.get('start') or (int(bare[1] or bare[2]) if bare else None)
        if number!=expected[1] or hint.get('season') not in (None,expected[0]):return False
        if bare or re.match(r'(?i)^(?:S\d+[ ._-]*E\d+|E(?:P)?[ ._-]*\d+|第\s*\d+\s*[集話话])(?:\W|$)',sub.stem):return True
        names=titles(original.stem)+titles(original.parent.name)+[resource.get('labels',{}).get('title','')]
        return any(name and title_matches(sub.stem,name) for name in names)
    if hint.get('start'):return False
    # A single-film sidecar must actually share the title; no arbitrary srt.
    stripped=re.sub(r'(?i)[ ._-]+(?:chs|cht|zh|zh-hans|zh-hant|chi|eng|en|forced|default|sdh)(?:[ ._-].*)?$','',sub.stem)
    return norm(stripped)==norm(original.stem)


def read(account,path,size):
    # The OpenList authenticated /p reference is only used server-side for a
    # tiny known subtitle. Neither management credentials nor URL reach users.
    from .adapters import NeedsProxy,CloudObjectMissing
    drive=OpenList(account)
    try:value={'url':drive.link(path,'JianweiSubtitle/1'),'headers':{},'host':'','allow_private':False}
    except (NeedsProxy,CloudObjectMissing):value=drive.proxy_link(path,'JianweiSubtitle/1')
    target=value['url'];raw=bytearray();headers={'User-Agent':'JianweiSubtitle/1',**value['headers']}
    with httpx.Client(timeout=20,trust_env=False,follow_redirects=False) as client:
        for _ in range(4):
            endpoint(target,allow_private=bool(value.get('allow_private')) and urlsplit(target).hostname==value['host'])
            with client.stream('GET',target,headers=headers) as response:
                if response.status_code in (301,302,303,307,308):target=urljoin(target,response.headers['location']);headers={'User-Agent':'JianweiSubtitle/1'};continue
                if response.status_code!=200:raise UpstreamError('字幕文件读取暂未完成',response.status_code)
                if 'text/html' in response.headers.get('content-type',''):raise UpstreamError('字幕来源返回网页，未保存')
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw)>MAX_BYTES or len(raw)>size:raise UpstreamError('字幕超出大小预算，未保存',permanent=True)
                if len(raw)!=size:raise UpstreamError('字幕文件大小未通过校验')
                return bytes(raw)
    raise UpstreamError('字幕重定向过多',permanent=True)


def check_mapping(c,resource):
    # Never hold this row lock over cloud/Emby I/O. A network read may have
    # raced a move or quarantine since the worker leased the subtitle job.
    if not c.execute(f"""SELECT 1 FROM resources r WHERE r.id=%s AND {CHECKABLE}
        AND r.mapping_version=%s AND r.labels->>'library_path'=%s FOR UPDATE""",
        (resource['id'],resource['mapping_version'],resource['labels']['library_path'])).fetchone():
        raise Deferred('源文件或映射已变化，暂停外挂字幕检查',retry_after=60)


def process(resource,discover_missing=True):
    if resource['labels'].get('owned_replica'):return 0
    mapping=resource['labels'].get('library_path')
    if not mapping:return 0
    with db.tx() as c:check_mapping(c,resource)
    target=local_path(mapping,[config.ROOT/'library']);cid=resource['connector_id'];folder=posixpath.dirname(resource['path'])
    account=next((a for a in db.connectors('openlist') if a['id']==cid),None) if cid else None
    if cid and not account:raise Deferred('字幕来源账号已停用，保留待处理记录',retry_after=600)
    if account:
        if discover_missing and resource.get('priority')==2:discover(account,folder,requested=True)
        elif discover_missing and resource.get('priority')!=1:discover(account,folder)
        with db.tx() as c:
            if 'revision' in resource:
                stamp=c.execute('SELECT revision FROM subtitle_jobs WHERE resource_id=%s',(resource['id'],)).fetchone()
                if stamp and resource.get('priority')!=1:resource['_checked_revision']=stamp['revision']
            files=indexed(c,resource)
    else:
        original=local_path(resource['path'],[config.ROOT/'downloads',config.ROOT/'staging',config.ROOT/'library'])
        folders=[original.parent,*[p for p in original.parent.iterdir() if p.is_dir() and not p.is_symlink() and p.name.casefold() in FOLDERS][:3]]
        files=[{'path':str(p),'size':p.stat().st_size,'fingerprint':digest(str(p.stat().st_mtime_ns))}
            for folder in folders for p in folder.iterdir() if p.is_file() and not p.is_symlink() and p.suffix.lower() in EXT
            and 0<p.stat().st_size<=MAX_BYTES and matches(resource,str(p))][:24]
    saved=dict(resource['labels'].get('subtitles',{}));changed=0
    pairs={Path(f['path']).with_suffix('') for f in files if Path(f['path']).suffix.lower()=='.idx'}
    bitmaps={Path(f['path']).with_suffix('') for f in files if Path(f['path']).suffix.lower()=='.sub'}
    for f in files:
        key=digest(f['path']);track=digest(str(Path(f['path']).with_suffix('')))[:8];prior=saved.get(key,{});suffix=Path(f['path']).suffix.lower()
        sub_stem=Path(f['path']).stem;original_stem=Path(resource['path']).stem
        suffix_text=sub_stem[len(original_stem):] if sub_stem.casefold().startswith(original_stem.casefold()) else sub_stem
        stem=Path(f['path']).with_suffix('')
        if suffix=='.idx' and stem not in bitmaps:continue
        tags=language(suffix_text);name=target.stem+'.'+'.'.join([track,*tags])+suffix;dest=target.with_name(name)
        old=Path(prior.get('local_path') or '.')
        if (prior.get('fingerprint')==f['fingerprint'] and old.parent==target.parent
                and old.name.startswith(target.stem+'.'+track+'.') and old.is_file() and not old.is_symlink()):continue
        raw=read(account,f['path'],f['size']) if account else local_path(f['path'],[original.parent]).read_bytes()
        if suffix=='.sub' and stem not in pairs and raw.startswith(b'\x00\x00\x01'):continue
        if suffix in {'.srt','.ass','.ssa','.vtt'} or suffix=='.sub' and stem not in pairs:
            text=None
            encodings=('utf-16',) if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else ('utf-8-sig','gb18030','big5')
            for encoding in encodings:
                try:text=raw.decode(encoding);break
                except (UnicodeError,LookupError):continue
            if text is None or '\x00' in text:raise UpstreamError('字幕文本编码未识别，请手动核对',permanent=True)
            raw=text.encode('utf-8')
            dialogue=' '.join(line.split(',',9)[-1] for line in text.splitlines() if line.casefold().startswith('dialogue:')) if suffix in ('.ass','.ssa') else text
            if not any(t in tags for t in ('chi','eng','jpn','kor','rus')) and re.search(r'[\u3400-\u9fff]',dialogue):
                tags=['chi',*tags];dest=target.with_name(target.stem+'.'+'.'.join([track,*tags])+suffix)
        with db.tx() as c:
            check_mapping(c,resource)
            media.atomic_write(dest,raw)
            saved[key]={'fingerprint':f['fingerprint'],'local_path':str(dest),'source_path':f['path'],'bytes':len(raw)}
            # Save a verified track before the next cloud request can defer.
            c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',
                      (Jsonb({'subtitles':saved,'subtitles_notified_at':0}),resource['id']))
        changed+=1
    patch={'subtitles_checked_at':int(time.time())}
    with db.tx() as c:
        check_mapping(c,resource)
        c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb(patch),resource['id']))
    if (changed or saved and not resource['labels'].get('subtitles_notified_at')) and resource['emby_item_id']:
        rows=db.connectors('emby')
        if rows:
            media_refresh(rows[0],resource['emby_item_id'],target)
            with db.tx() as c:
                check_mapping(c,resource)
                c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb({'subtitles_notified_at':int(time.time())}),resource['id']))
    return changed


def media_refresh(row,item,target):
    from .adapters import Emby
    from .workflow import emby_paths
    emby=Emby(row);emby.changed(emby_paths([target]))
    emby.api('POST','/Items/'+item+'/Refresh',params={'Recursive':'false','MetadataRefreshMode':'ValidationOnly','ImageRefreshMode':'ValidationOnly','ReplaceAllMetadata':'false','ReplaceAllImages':'false'})


def one():
    from .background_budget import busy,playback_active
    if busy():return False
    with db.tx() as c:
        if playback_active(c):return False
        classify_pending(c)
        row=c.execute(f"""SELECT s.*,r.id,r.path,r.identity,r.connector_id,r.emby_item_id,r.labels,r.mapping_version
            FROM subtitle_jobs s JOIN resources r ON r.id=s.resource_id
            WHERE s.state='queued' AND s.next_run<=now() AND (s.lease_until IS NULL OR s.lease_until<now())
            AND s.priority>=0 AND {CHECKABLE} ORDER BY s.priority DESC,s.next_run FOR UPDATE OF s SKIP LOCKED LIMIT 1""").fetchone()
        if not row:return False
        c.execute("UPDATE subtitle_jobs SET lease_until=now()+interval '3 minutes' WHERE resource_id=%s",(row['resource_id'],))
    try:
        if row['priority']==0 and row['connector_id']:
            with db.tx() as c:row['priority']=classify(c,row)
        n=0 if row['priority'] is None else process(row)
        with db.tx() as c:
            c.execute("""UPDATE subtitle_jobs SET state=CASE WHEN revision=%s THEN 'completed' ELSE 'queued' END,
                priority=CASE WHEN revision=%s THEN 0 ELSE priority END,
                error='',lease_until=NULL,updated_at=now() WHERE resource_id=%s""",
                (row.get('_checked_revision',row['revision']),row.get('_checked_revision',row['revision']),row['resource_id']))
            if n:db.audit('subtitles_imported','外挂字幕已按STRM标准名保存SSD并定向刷新Emby',row['resource_id'],{'count':n},conn=c)
    except Exception as error:
        waiting=isinstance(error,Deferred);attempt=row['attempts']+(not waiting)
        if attempt>=5 or getattr(error,'permanent',False):db.audit('subtitles_error',redacted_error(error),row['resource_id'])
        with db.tx() as c:
            c.execute("UPDATE subtitle_jobs SET lease_until=NULL WHERE resource_id=%s",(row['resource_id'],))
            c.execute("""UPDATE subtitle_jobs SET state=%s,attempts=%s,error=%s,
                next_run=now()+%s*interval '1 second',updated_at=now() WHERE resource_id=%s AND revision=%s""",
                ('failed' if attempt>=5 or getattr(error,'permanent',False) else 'queued',attempt,redacted_error(error),max(30,getattr(error,'retry_after',60)),row['resource_id'],row['revision']))
    return True



def install(app,admin):
    from fastapi import Depends
    from pydantic import BaseModel,Field
    class Batch(BaseModel):ids:list[uuid.UUID]=Field(min_length=1,max_length=100)
    @app.post('/api/resources/subtitles',dependencies=[Depends(admin)])
    def repair(body:Batch):
        with db.tx() as c:
            rows=c.execute(f"SELECT id FROM resources r WHERE id=ANY(%s) AND {CHECKABLE}",(body.ids,)).fetchall()
        if not rows:return {'ok':True,'skipped':True,'message':'没有可检查的映射，请先核对源文件和入库状态'}
        for row in rows:enqueue(row['id'],manual=True)
        return {'ok':True,'count':len(rows),'message':'已排队检查 '+str(len(rows))+' 个资源的外挂字幕。同目录合并刷新，按网盘限流执行，不下载视频。'}
