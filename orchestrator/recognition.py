"""Persistent, bounded cloud recognition; uncertain filenames remain manual."""
import json,re,time,uuid
from pathlib import Path
from typing import Literal
from fastapi import Depends,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from . import db,media,workflow,naming,catalog,libraries
from .adapters import OpenList,Deferred,UpstreamError,MetadataIdentityMissing
from .security import digest,redacted_error

RECOGNITION_VERSION=15
PACK_REVIEW='单文件标注合集或多集范围，需人工确认实际季集，不按第一集入库'
REGION_REVIEW='文件名标注的发行地区与资料源片名、产地或季集不符，请核对版本'


def regional_release(primary):
    from .series_release import regional_title
    if (not primary or primary.get('media_type')!='tv' or not primary.get('season')
            or not primary.get('episode') or primary.get('media_id')):return None
    return regional_title(primary.get('file_evidence'))


def download_ad(resource):
    # A download-site bumper can be a valid video. Only skip the small, explicit
    # advertising filenames. Do not delete or discard normal titles with URLs.
    stem=Path(resource['path']).stem
    return bool(0<resource.get('size',0)<=8*1024*1024 and re.fullmatch(
        r'(?i)(?:【更多(?:高清)?(?:电视剧集|剧集打包|剧集)下载请访问\s+www\.[a-z0-9.-]+\.[a-z]{2,12}】)+',stem))

# Re-evaluate only the specific kinds of uncertainty a stronger path now
# resolves. Missing provider episodes, tied results, specials and replaced
# content must not be retried merely because the parser changed.
ORDER_REASONS=frozenset({
    '文件夹与文件名的季数冲突，需手动指定',
    '资料源没有该季集，保留原名并等待人工核实',
    '资料源未收录命名中指定的季，请核实季数',
    '资料源 tmdb 返回同名多部，请手动指定，未使用后续资料源猜测',
})
EVIDENCE_REASONS=frozenset({
    '已按资料源优先级检索，未唯一确认片名；请手动指定资料',
    '文件夹与文件名片名不一致，需人工选择，不自动格式化',
    '剧名、年份、发布别名或季数未能交叉核实，保留原文件待确认',
    '已识别剧名，但单个文件缺少明确集数；请手动指定季集',
})


def new_filename_evidence(row):
    """Admit just the unreviewed filename formats, without provider I/O."""
    notice=row['labels']['recognition']
    parsed=notice.get('parsed') or {}
    if not isinstance(parsed,dict) or parsed.get('media_id') or parsed.get('release_region'):return False
    if notice['reason']==PACK_REVIEW:
        from . import joined_episode
        return bool(joined_episode.parse(row['path']))
    if notice['reason'] not in EVIDENCE_REASONS:return False
    if download_ad(row):return True
    from .series_release import regional_title
    if not regional_title(parsed.get('file_evidence')):return False
    leaf=naming.file_evidence(row['path'])
    return bool(regional_release(leaf) and leaf['season']==parsed.get('season') and leaf['episode']==parsed.get('episode'))


def retry_evidence(resource:dict)->str:
    """Compare stored manual evidence to the new parse, without DB or network."""
    from . import series_release,title_identity
    labels=resource.get('labels') or {}
    notice=labels.get('recognition') or {}
    if (not resource.get('available') or resource.get('retired_at') or resource.get('emby_item_id')
            or (resource.get('identity') or {}).get('media_id')
            or any(k in labels for k in ('content_changed','library_detached','invalid_media','disc_image'))
            or not isinstance(notice,dict) or notice.get('state')!='manual'
            or notice.get('reason') not in EVIDENCE_REASONS):return ''
    old=notice.get('parsed')
    path=resource.get('path') or ''
    if (not isinstance(old,dict) or old.get('media_type')!='tv' or old.get('media_id') or not old.get('season')
            or Path(path).suffix.lower() not in media.VIDEO-media.AUDIO or title_identity.sample(path)):return ''
    current=naming.parse(path)
    if (not current.get('episode') or current.get('season')!=old['season'] or current.get('media_id')
            or current.get('season_evidence') or '*' in current['title']
            or old.get('episode') and old['episode']!=current['episode']):return ''
    if not old.get('episode'):
        stem=Path(path).stem
        if series_release.EP_VARIANT.search(stem) or series_release.REPEATED_NUMBER.search(stem):
            return '补全明确的季集编号'
        return ''
    anchor=current.get('series_anchor')
    if anchor and anchor!=old.get('series_anchor'):
        return '补充首播目录和实际播出年份交叉核验' if anchor.get('broadcast_year') else '补充剧名、年份与单集别名交叉核验'
    if anchor and old.get('file_evidence')!=current.get('file_evidence'):
        return '校正字幕组、版本标记或完整外文片名'
    if (current.get('year') and not current.get('file_evidence') and not old.get('file_evidence')
            and series_release.SEASON_VARIANT.fullmatch(Path(path).parent.name)
            and current['title']!=old.get('title')):
        return '从带年份的剧名目录识别季文件夹'
    return ''


def mark(resource,state,reason,**details):
    result={'state':state,'reason':reason,**details}
    with db.tx() as c:
        c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s AND path=%s AND size=%s AND identity=%s AND retired_at IS NULL',(Jsonb({'recognition':result}),resource['id'],resource['path'],resource['size'],Jsonb(resource['identity'])))
    return result

def identify(resource,options=None):
    options=options or {}
    from .disc_policy import holds
    if holds(resource):return {'state':'skipped','reason':'按网盘 ISO 策略暂停识别及入库'}
    from .library_routes import require_active
    require_active(resource)
    from . import title_identity
    if resource['labels'].get('content_changed'):return mark(resource,'manual','此路径的文件内容已替换，请先手动确认资料身份；未复用旧封面或映射')
    if resource['emby_item_id'] and resource['verified_at']:return {'state':'skipped','reason':'已入库，未重复匹配或刮削'}
    if download_ad(resource):return mark(resource,'skipped','下载站广告短片，不作为正片入库')
    if title_identity.sample(resource['path']):return mark(resource,'skipped','样片或预告文件不作为正片自动入库')
    if media.valid_identity(resource['identity']) and not options.get('identity'):return {'state':'matched','identity':media.normalize_identity(resource['identity']),'reason':'沿用已确认资料'}
    if Path(resource['path']).suffix.lower() in media.AUDIO:
        from . import music
        identity=music.identify_local(resource);meta=media.metadata(identity,Path(resource['path']).stem)
        proposed=naming.standard_name(meta,identity,Path(resource['path']).name)
        with db.tx() as c:
            changed=c.execute("UPDATE resources SET identity=%s,asset_key=%s,labels=labels||%s WHERE id=%s AND identity=%s AND path=%s AND size=%s AND emby_item_id='' RETURNING id",(Jsonb(identity),media.asset_key(identity),Jsonb({'title':meta['_title'],'recognition':{'state':'matched','reason':'音乐文件采用独立本地资料身份；不冒充MusicBrainz专辑','proposed_name':proposed}}),resource['id'],Jsonb(resource['identity']),resource['path'],resource['size'])).fetchone()
        return {'state':'matched','identity':identity,'proposed_name':proposed,'reason':'音乐文件与专属目录已确认'} if changed else {'state':'skipped','reason':'资源已变化'}
    if (not options.get('identity') and not options.get('source') and resource.get('connector_id')
            and re.fullmatch(r'(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})',resource.get('provider_hash',''))):
        from . import library_routes
        known=verified_copy(resource)
        if known:
            identity=library_routes.identity(resource,known['identity'])
            reason='网盘内容校验值与文件大小均相同，已关联唯一核验的媒体版本'
            with db.tx() as c:
                changed=c.execute("""UPDATE resources SET identity=%s,asset_key=%s,labels=(labels-'recognition_notice')||%s,updated_at=now()
                  WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s AND identity=%s AND available AND retired_at IS NULL AND emby_item_id='' RETURNING id""",
                  (Jsonb(identity),known['asset_key'],Jsonb({'recognition':{'state':'matched','reason':reason,'merge_only':True}}),resource['id'],resource['path'],resource['size'],resource['provider_hash'],Jsonb(resource['identity']))).fetchone()
            return {'state':'matched','identity':identity,'reason':reason} if changed else {'state':'skipped','reason':'识别期间资源已变化'}
    parsed=naming.parse(resource['path'])
    primary=naming.file_evidence(resource['path'])
    if parsed.get('season')==0 and not options.get('identity'):
        return mark(resource,'manual','特别篇 S00 的编号需单独核对，不映射到正片季',parsed=parsed)
    from . import metadata_policy,nfo_evidence
    from . import release_proof, pokemon_release
    proof=None
    if not options.get('identity') and not (primary or {}).get('media_id'):
        # Edition-specific renumbering describes one episode, never a pair.
        if not parsed.get('joined_through'):proof=release_proof.candidate(resource['path'],parsed)
        if proof and (options.get('source') not in (None,'',proof.source)
                      or not options.get('source') and metadata_policy.order()[0] not in ('tmdb',proof.source)
                      or not db.connectors(proof.source)):
            proof=None
        if pokemon_release.edition(resource['path']) and not proof:
            # Never fall back to a literal SxxExx for a different broadcast edit.
            return mark(resource,'manual',pokemon_release.AMBIGUOUS,parsed=parsed)
        if proof and not proof.corroborated(resource):
            return mark(resource,'manual','同名作品缺少同目录的完整季集证据，保留待确认',parsed=parsed)
        if proof:
            parsed=parsed|proof.identity()|{'episode':proof.episode,'title':proof.canonical,'series_anchor':None,'manual_reason':''}
            primary=None
    hint={}
    if (not options.get('identity') and not options.get('source') and not parsed.get('media_id')
            and not parsed.get('manual_reason') and parsed.get('season') and parsed.get('episode')
            and nfo_evidence.candidate(resource)):
        hint=nfo_evidence.read(resource)
        if not hint:return mark(resource,'manual','剧名目录已遮挡，未找到可核验的双编号剧集资料',parsed=parsed)
        parsed=parsed|{'source':'tmdb','media_type':'tv','media_id':hint['tmdb'],'title':hint['title'],
                       'year':hint['year'],'series_anchor':None}
        primary=None
    def match_evidence(evidence):
        source=options.get('source')
        return metadata_policy.match(evidence,source) if source else metadata_policy.match(evidence)
    matched=None;filename_match=False;file_reason=''
    regional=regional_release(primary) if not options.get('identity') else None
    anchor=None if options.get('identity') or (primary or {}).get('media_id') or regional else parsed.get('series_anchor')
    # For an ordinary dated directory try a self-contained, dated episode
    # release first. Retain the stricter broadcast-order and fansub checks.
    standalone=primary and primary.get('season') and primary.get('episode') and primary.get('year')
    if (primary and not options.get('identity') and
            (not anchor or standalone and not (anchor.get('broadcast_year') or anchor.get('season_year')))):
        if primary.get('media_id'):
            parsed=primary;filename_match=True
        else:
            # Avoid a second localized query for the common identical title.
            evidence=primary|{'title':primary.get('file_evidence') or primary['title'],'file_title':''}
            if regional:
                # Search by the actual release title, not the name of a pack.
                # Keep the edition as an independent mandatory check. A dated
                # directory may break a tie only when its entire title agrees.
                base,region=regional
                evidence.update(title=base,release_region=region)
            if (not primary.get('season') and primary.get('episode') and not parsed.get('manual_reason')
                    and title_identity.key(primary['title'])==title_identity.key(parsed['title'])):
                evidence['season']=parsed.get('season')
            matched,file_reason=match_evidence(evidence)
            if regional and not matched:
                if (not primary.get('year') and parsed.get('year') and
                        title_identity.key(parsed.get('title_evidence'))==title_identity.key(base)):
                    evidence.update(year=parsed['year'],year_candidates=[parsed['year']])
                    matched,file_reason=match_evidence(evidence)
                if not matched:return mark(resource,'manual',file_reason,parsed=evidence)
            if matched:parsed=evidence;filename_match=True;anchor=None
    if anchor:
        # A directory may still disambiguate a release if the leaf is incomplete.
        year=anchor.get('year') or anchor['season_year']
        candidate=parsed|{'title':anchor['name'],'year':year,'year_candidates':[year],'file_title':''}
        matched,reason=match_evidence(candidate)
        if not matched:return mark(resource,'manual',reason,parsed=parsed)
        parsed=candidate
    selected=options.get('identity') or {}
    if parsed.get('manual_reason') and (selected.get('season') or selected.get('media_type')=='movie'):
        parsed=naming.parse('/'+Path(resource['path']).name)
        if selected.get('media_type')=='movie' and parsed.get('episode'):
            return mark(resource,'manual','文件名含有剧集编号，不能批量绑定为电影；请单独核实')
    if parsed.get('manual_reason'):return mark(resource,'manual',parsed['manual_reason'])
    identity={k:parsed[k] for k in ('source','media_id','media_type') if parsed.get(k) is not None}
    identity.setdefault('source','tmdb')
    if parsed['season'] is not None:identity['season']=parsed['season']
    # A legacy movie folder cannot override an explicit episode in the name.
    if parsed.get('category') and (parsed['media_type']=='movie' or parsed['category'] in {k for k,_,t in libraries.CATALOG if t=='tvshows'}):identity['category']=parsed['category']
    if parsed.get('year'):identity['year']=parsed['year']
    if options.get('identity'):
        identity.update(options['identity'])
        # Episode is always per-file, never stamp an entire batch as episode 1.
        identity.pop('episode',None)
        identity.pop('joined_through',None)
    if not identity.get('media_id'):
        evidence=parsed|{'title':parsed.get('title_evidence') or parsed['title'],'file_title':parsed.get('file_evidence') or parsed.get('file_title')}
        if not matched:
            same=primary and title_identity.key(evidence['title'])==title_identity.key(primary.get('file_evidence') or primary['title'])
            if same and file_reason:reason=file_reason
            else:matched,reason=match_evidence(evidence)
        if not matched:return mark(resource,'manual',reason,parsed=parsed)
        identity.update(matched)
    # All episodes in a release share the same season evidence, translations
    # and provider artwork. Fetch episode-specific assets only after approval.
    proof_identity=identity.copy() if anchor else identity
    if anchor:proof_identity.pop('episode',None)
    try:meta=media.metadata(proof_identity,parsed['title'])
    except MetadataIdentityMissing:raise
    except UpstreamError as error:
        if error.status!=404 or identity.get('media_type')!='tv' or not identity.get('season'):raise
        supplied=options.get('identity') or {}
        if not supplied.get('media_id') or supplied.get('season'):
            return mark(resource,'manual','资料源未收录命名中指定的季，请核实季数',parsed=parsed)
        identity.pop('season')
        meta=media.metadata(identity,parsed['title'])
    if proof and not proof.confirms(meta):
        return mark(resource,'manual','发行版与资料源的作品、季名、集数或分集标题不一致，请人工核对',parsed=parsed)
    if hint and not nfo_evidence.verify(resource,parsed,hint,meta):
        return mark(resource,'manual','目录资料与线上剧名、首播年、资料编号或实际季集不符',parsed=parsed)
    leaf=parsed.get('file_evidence') or parsed.get('file_title')
    if regional:
        from . import series_release
        if (str(meta.get('id'))!=str(identity['media_id']) or not series_release.region_matches(meta,region)
                or not title_identity.compatible(base,meta,identity)):
            return mark(resource,'manual',REGION_REVIEW,parsed=parsed)
    elif anchor:
        from . import series_release
        if not series_release.confirms(anchor,leaf,meta,proof_identity):
            return mark(resource,'manual','剧名、年份、发布别名或季数未能交叉核实，保留原文件待确认',parsed=parsed)
    elif not options.get('identity') and not parsed.get('media_id') and leaf and (filename_match or leaf!=(parsed.get('title_evidence') or parsed['title'])) and not title_identity.compatible(leaf,meta,identity):
        return mark(resource,'manual','文件夹与文件名片名不一致，需人工选择，不自动格式化',parsed=parsed)
    if identity['media_type']=='tv':
        if parsed.get('episode') is None:return mark(resource,'manual','已识别剧名，但单个文件缺少明确集数；请手动指定季集',parsed=parsed)
        if not identity.get('season'):
            if meta.get('_seasons_complete') is False:return mark(resource,'manual','季数超过自动核查上限，请指定季数后重试',parsed=parsed)
            seasons=[s for s in meta.get('_seasons',[]) if int(s.get('season_number',0))>0 and any(int(e.get('episode_number',0))==int(parsed['episode']) for e in s.get('episodes',[]))]
            if len(seasons)!=1:return mark(resource,'manual','资料有多个季，原命名未标明季数，需人工指定',parsed=parsed)
            identity['season']=int(seasons[0]['season_number'])
        identity['episode']=int(parsed['episode'])
        from .artwork import season_metadata
        season=season_metadata(meta,int(identity['season']))
        from . import joined_episode
        if parsed.get('joined_through'):
            identity['joined_through']=parsed['joined_through']
            if not joined_episode.matches(identity,resource['path']):
                return mark(resource,'manual','连集文件的季集与指定资料冲突，请核对编号',parsed=parsed)
        episodes={int(e.get('episode_number',0)) for e in season.get('episodes',[])}
        if not episodes.issuperset(joined_episode.numbers(identity)):
            return mark(resource,'manual','资料源没有该季集，保留原名并等待人工核实',parsed=parsed)
    if not options.get('identity',{}).get('category') and any(meta.get(k) for k in ('genres','origin_country','production_countries','original_language')):
        identity['category']=libraries.classify({k:v for k,v in identity.items() if k!='category'},meta)
    from . import library_routes
    identity=library_routes.identity(resource,identity)
    proposed=naming.standard_name(meta,identity,Path(resource['path']).name)
    if not proposed:return mark(resource,'manual','无法生成明确季集的标准整理名，请手动指定')
    with db.tx() as c:
        changed=c.execute("UPDATE resources SET identity=%s,asset_key=%s,labels=(labels-'recognition_notice')||%s,updated_at=now() WHERE id=%s AND path=%s AND size=%s AND identity=%s AND retired_at IS NULL AND available AND missing_since IS NULL AND emby_item_id='' AND provider_hash=%s AND NOT labels ?| array['content_changed','invalid_media'] RETURNING id",
          (Jsonb(identity),media.asset_key(identity),Jsonb({'title':meta['_title'],'recognition':{'state':'matched','reason':'资料与季集已核实；标准名仅用于SSD整理和STRM','proposed_name':proposed}}),resource['id'],resource['path'],resource['size'],Jsonb(resource['identity']),resource.get('provider_hash',''))).fetchone()
    if not changed:return {'state':'skipped','reason':'匹配过程中记录被手动修改，未覆盖新设置'}
    return {'state':'matched','identity':identity,'proposed_name':proposed,'reason':'影视身份与季集已确认'}

class PendingOriginal(UpstreamError):
    pass


def equivalent(resource,*,report_pending=False):
    if not resource.get('provider_hash'):return None
    with db.tx() as c:
        rows=c.execute("""SELECT r.*,EXISTS(SELECT 1 FROM jobs j WHERE j.state NOT IN ('completed','cancelled')
            AND j.context->'files' @> jsonb_build_array(jsonb_build_object('id',r.id::text))) AS pending_original
          FROM resources r WHERE id<>%s AND provider_hash=%s AND size=%s AND asset_key=%s
          AND available AND retired_at IS NULL AND verified_at IS NOT NULL AND emby_item_id<>'' AND NOT labels ?| array['invalid_media','stream_mismatch'] AND (expires_at IS NULL OR expires_at>now())
          AND NOT labels ?| array['content_changed','library_detached']
          ORDER BY (labels ? 'owned_replica'),updated_at LIMIT 101""",(resource['id'],resource['provider_hash'],resource['size'],resource['asset_key'])).fetchall()
    if len(rows)>100:return None
    rows=[r for r in rows if r['identity'].get('library_id')==resource['identity'].get('library_id')]
    if len({(x['emby_item_id'],x['emby_source_id']) for x in rows})!=1:return None
    for row in rows:
        if not row['pending_original']:return row
    if report_pending:
        raise PendingOriginal('原件入库尚未完成核验，等待复用同一媒体和播放记录',retry_after=600)
    return None

def verified_copy(resource,conn=None):
    """Only the exact file and one existing Emby version in the same library."""
    if conn is None:
        with db.tx() as c:return verified_copy(resource,c)
    copies=conn.execute("""SELECT identity,asset_key,emby_item_id,emby_source_id FROM resources WHERE id<>%s
      AND provider_hash=%s AND size=%s AND connector_id IS NOT NULL AND available AND retired_at IS NULL AND verified_at IS NOT NULL
      AND emby_item_id<>'' AND NOT labels ?| array['invalid_media','stream_mismatch'] AND (expires_at IS NULL OR expires_at>now()) LIMIT 101""",
      (resource['id'],resource['provider_hash'],resource['size'])).fetchall()
    if len(copies)>100:return None
    from . import library_routes
    effective=library_routes.identity(resource,resource['identity'])
    copies=[x for x in copies if x['identity'].get('library_id')==effective.get('library_id')]
    if len({(x['asset_key'],x['emby_item_id'],x['emby_source_id']) for x in copies})==1:return copies[0]
    return None


def alias_one():
    """Automatically attach a later copy only when its content proves equivalence."""
    with db.tx() as c:
        row=c.execute("""SELECT r.* FROM resources r WHERE r.available AND r.retired_at IS NULL
          AND r.emby_item_id='' AND r.provider_hash<>'' AND NOT r.labels?'disc_image'
          AND coalesce((r.labels->>'alias_retry_at')::bigint,0)<extract(epoch FROM now())
          AND EXISTS (SELECT 1 FROM resources p WHERE p.id<>r.id AND p.provider_hash=r.provider_hash
            AND p.size=r.size AND p.available AND p.retired_at IS NULL AND p.verified_at IS NOT NULL AND NOT p.labels ?| array['invalid_media','stream_mismatch']
            AND p.emby_item_id<>'' AND (p.expires_at IS NULL OR p.expires_at>now()))
          ORDER BY r.updated_at LIMIT 1""").fetchone()
        if not row:return False
        c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s',(Jsonb({'alias_retry_at':int(time.time())+3600}),row['id']))
        canonical=verified_copy(row,c)
        if not canonical:return True
        if row['identity'].get('media_id') and media.asset_key(row['identity'])!=canonical['asset_key']:return True
        changed=c.execute('UPDATE resources SET identity=%s,asset_key=%s WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s AND identity=%s AND emby_item_id=\'\' RETURNING id',(Jsonb(canonical['identity']),canonical['asset_key'],row['id'],row['path'],row['size'],row['provider_hash'],Jsonb(row['identity']))).fetchone()
    if not changed:return True
    try:queue_resource(row['id'],merge_only=True)
    except PendingOriginal:
        with db.tx() as c:
            c.execute("UPDATE resources SET labels=labels||%s WHERE id=%s AND emby_item_id='' AND path=%s AND provider_hash=%s",(Jsonb({'alias_retry_at':int(time.time())+600}),row['id'],row['path'],row['provider_hash']))
    except Exception as error:
        with db.tx() as c:c.execute("UPDATE resources SET identity=%s,asset_key=%s WHERE id=%s AND emby_item_id='' AND identity=%s AND path=%s AND provider_hash=%s",(Jsonb(row['identity']),row['asset_key'],row['id'],Jsonb(canonical['identity']),row['path'],row['provider_hash']))
        db.audit('resource_alias_retry',redacted_error(error),row['id'])
    return True

def pending_intake(c,rid):
    """A foreground job and a scan have different job keys, even for one file."""
    current=c.execute("""SELECT labels->>'intake_job_id' AS linked,emby_item_id,verified_at
        FROM resources WHERE id=%s AND available AND retired_at IS NULL FOR UPDATE""",(rid,)).fetchone()
    if not current or current['emby_item_id'] and current['verified_at']:
        return {'skipped':True,'ok':True,'message':'资源已入库或已移除，未重复提交'}
    linked=current['linked']
    if linked and c.execute("""SELECT 1 FROM job_workset WHERE id::text=%s
            AND NOT cancel_requested AND state IN ('verifying','scraping','importing','uploading')""",(linked,)).fetchone():
        owner=linked
    else:
        # Match jobs_pending_files, including a non-first episode of a pack.
        job=c.execute("""SELECT j.id FROM jobs j JOIN job_workset w ON w.id=j.id
            WHERE j.state NOT IN ('completed','cancelled') AND j.context->'files' @> %s
              AND NOT w.cancel_requested AND w.state IN ('verifying','scraping','importing','uploading')
            LIMIT 1""",(Jsonb([{'id':str(rid)}]),)).fetchone()
        if not job:return None
        owner=str(job['id'])
        c.execute("UPDATE resources SET labels=labels||%s WHERE id=%s",(Jsonb({'intake_job_id':owner}),rid))
    return {'skipped':True,'ok':True,'pending_intake':True,'id':owner,'message':'该文件已有入库任务，沿用原任务'}


def queue_resource(rid,merge_only=False,automatic=False):
    with db.tx() as c:resource=c.execute('SELECT * FROM resources WHERE id=%s AND available AND retired_at IS NULL',(rid,)).fetchone()
    if not resource:raise HTTPException(404,'资源不存在、不可用或已移除')
    merge_only=merge_only or resource['labels'].get('recognition',{}).get('merge_only',False)
    from .disc_policy import holds
    if holds(resource):return {'ok':True,'skipped':True,'message':'按网盘 ISO 策略暂停识别及入库'}
    is_disc=Path(resource['path']).suffix.lower() in media.DISC_IMAGES
    from .library_routes import require_active
    require_active(resource)
    if resource['labels'].get('content_changed'):raise HTTPException(409,'文件内容已变化，请先手动重新确认资料身份')
    if resource['emby_item_id'] and resource['verified_at']:return {'ok':True,'skipped':True,'message':'资源已入库，未重复刮削或生成STRM'}
    local=not resource['connector_id']
    if local:
        from . import config
        from .security import local_path
        path=local_path(resource['path'],[config.ROOT/'downloads',config.ROOT/'library',config.ROOT/'staging'])
        if path.stat().st_size!=resource['size']:
            raise HTTPException(409,'本地文件大小已变化，请重新导入')
    if not resource['identity'].get('media_id'):raise HTTPException(409,'请先自动识别或手动指定资料')
    from . import library_routes
    identity=media.normalize_identity(library_routes.identity(resource,resource['identity']))
    if identity!=resource['identity']:
        with db.tx() as c:c.execute('UPDATE resources SET identity=%s WHERE id=%s',(Jsonb(identity),rid))
        resource['identity']=identity
    if is_disc:
        from . import disc
        try:disc_view=disc.prepare(resource)
        except disc.Review as error:
            if automatic:return {'ok':True,'review':True,'message':str(error)}
            raise HTTPException(409,str(error)) from None
        resource['labels']=resource['labels']|{'disc_image':True,'disc_stream':disc_view}
    other=None if local or is_disc else equivalent(resource,report_pending=merge_only)
    if other:
        from .reconcile import fingerprint
        account=next((x for x in db.connectors('openlist') if x['id']==resource['connector_id']),None)
        if not account:raise HTTPException(409,'网盘账号未启用')
        info=OpenList(account).stat(resource['path']);_,sha=fingerprint(info)
        if int(info.get('size',-1))!=resource['size'] or sha!=resource['provider_hash']:raise HTTPException(409,'文件大小或强散列变化，需重新扫描后核实')
        primary_account=next((a for a in db.connectors('openlist') if a['id']==other['connector_id']),None)
        if not primary_account:raise Deferred('等价主副本账号暂不可用，等待恢复后核验',retry_after=300)
        primary_info=OpenList(primary_account).stat(other['path']);_,primary_sha=fingerprint(primary_info)
        if int(primary_info.get('size',-1))!=other['size'] or primary_sha!=other['provider_hash']:raise HTTPException(409,'原等价副本已变化，未复用旧映射')
        labels={k:other['labels'][k] for k in ('library_path','metadata_path','category','resolution','codec','width','height','bitrate','runtime_ticks','primary_source') if k in other['labels']}
        labels.update(replica_of=str(other['id']),strm_anchor=other['labels'].get('strm_anchor') or str(other['id']))
        with db.tx() as c:
            c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,41))',(str(rid),))
            c.execute('SELECT id FROM resources WHERE id=ANY(%s) ORDER BY id FOR UPDATE',([rid,other['id']],))
            fresh=c.execute('SELECT * FROM resources WHERE id=%s',(rid,)).fetchone()
            primary=c.execute('SELECT * FROM resources WHERE id=%s AND available AND retired_at IS NULL',(other['id'],)).fetchone()
            fields=('connector_id','path','size','provider_hash','asset_key','identity','emby_item_id','emby_source_id','mapping_version')
            if (not fresh or not primary or not fresh['available'] or fresh['retired_at'] or not primary['verified_at']
                    or any(fresh[k]!=resource[k] or primary[k]!=other[k] for k in fields)
                    or any(set(row['labels'])&{'invalid_media','stream_mismatch','content_changed','library_detached'} for row in (primary,fresh))):
                raise HTTPException(409,'资源映射已变化，未归并')
            c.execute('UPDATE resources SET emby_item_id=%s,emby_source_id=%s,verified_at=now(),labels=labels||%s,mapping_version=mapping_version+1 WHERE id=%s',(other['emby_item_id'],other['emby_source_id'],Jsonb(labels),rid))
            # The cache key includes resource ID and mapping_version. Other streams stay warm.
            db.audit('resource_equivalent','按相同资料身份、强散列及容量归并多盘等价副本；复用原生媒体与STRM',rid,conn=c)
        return {'ok':True,'merged':True,'message':'等价副本已加入调度；复用现有STRM和观看记录'}
    if merge_only:raise HTTPException(409,'等价源已变化，等待下一次低频核对，不创建下载任务')
    title=resource['labels'].get('title') or Path(resource['path']).stem
    meta=media.metadata(identity,title)
    library=libraries.binding(identity,meta)
    entry=workflow.resource_entry(resource)
    entry['name']=naming.standard_name(meta,identity,entry['name']) or media.entry_name(entry['name'],identity,title)
    with db.tx() as c:
        if automatic and (pending:=pending_intake(c,rid)):return pending
        policy={'mode':'local' if local else 'cloud_direct','organize_cloud':False,'upgrade':bool(resource['labels'].get('library_detached') or resource['labels'].get('reindex_return'))}
        job=workflow.create_job(title,identity,policy,resource_id=rid,conn=c)
        fresh=c.execute('SELECT * FROM jobs WHERE id=%s FOR UPDATE',(job['id'],)).fetchone()
        if fresh['state'] not in ('searching','blocked','failed') or fresh.get('lease_until') and fresh['lease_until'].timestamp()>time.time():return {'ok':True,'id':str(job['id']),'skipped':True,'message':'该资源已有入库任务，未重复提交'}
        context={'files':[entry],'manual_attached':not local,'automatic_origin':True} if automatic else {'files':[entry],'manual_attached':not local,'manual_run':True}
        c.execute("UPDATE jobs SET state='verifying',context=%s,attempt=0,last_error='',cancel_requested=false,next_run=now() WHERE id=%s",(Jsonb(context),job['id']))
        from .security import unseal
        for feed in c.execute("SELECT id,secret FROM feed_entries WHERE state IN ('transferred','review') LIMIT 1000").fetchall():
            saved=unseal(feed['secret'])
            if saved.get('remote_path')==resource['path'] and saved.get('account')==str(resource['connector_id']):c.execute("UPDATE feed_entries SET job_id=%s,state='importing',identity=%s WHERE id=%s",(job['id'],Jsonb(identity),feed['id']))
    return {'ok':True,'id':str(job['id']),'message':'已提交校验、刮削与增量入库'+(' · '+library['name'] if library else '')}

# Evaluate expiry and the ISO policy at query time. Pages, totals and batch
# selection must describe the same set, including after a restart.
QUEUE_OPEN="""(n.expires_at IS NULL OR n.expires_at>now()) AND
    (NOT n.cloud_iso OR coalesce((SELECT value->>'mode' FROM settings WHERE key='disc_policy'),'process')='process')"""
QUEUE_SCOPE=f"NOT n.source_missing AND (n.pending OR n.unmatched) AND {QUEUE_OPEN}"
IMPORTED_SCOPE="NOT n.source_missing AND n.mapped AND (n.expires_at IS NULL OR n.expires_at>now())"


def resource_filter(status,category='',q=''):
    filters={'all':'NOT n.source_missing','missing':'n.source_missing',
             'pending':f'n.pending AND {QUEUE_OPEN}','unmatched':f'n.unmatched AND {QUEUE_OPEN}',
             'damaged':'NOT n.source_missing AND n.damaged','imported':IMPORTED_SCOPE}
    where=filters.get(status,'false')
    args=[]
    if category:
        where+=" AND n.category=%s"
        args.append(category)
    if q:
        term=q[:200]
        op='LIKE' if all('\u4e00'<=ch<='\u9fff' for ch in term) else 'ILIKE'
        where+=f" AND (n.path {op} %s OR n.identity_text {op} %s OR n.title {op} %s)"
        args.extend(['%'+term+'%']*3)
    return where,args


def batch_scope(options):
    if options.get('rescrape_mapped'):return IMPORTED_SCOPE
    status=options.get('status','all')
    return QUEUE_SCOPE if status=='all' else resource_filter(status)[0]


class AutoOrganize(BaseModel):
    ids:list[uuid.UUID]=Field(default_factory=list,max_length=100)
    all_pending:bool=False
    status:Literal['all','pending','unmatched']='all'
    organize:bool=True
    category:str=Field(default='',max_length=50)
    q:str=Field(default='',max_length=200)
    source:str=Field(default='',max_length=30)
    identity:dict=Field(default_factory=dict)
    rescrape_mapped:bool=False
    refresh_identity:dict=Field(default_factory=dict)

def submit(body,automatic=False):
    from . import providers
    if body.source and body.source not in providers.CATALOG:raise HTTPException(400,'不支持的资料源')
    if body.identity:
        if not media.valid_identity(body.identity) or body.identity.get('media_type') not in ('tv','movie'):raise HTTPException(400,'批量绑定需有效TMDB/TVDB作品身份')
        if any(k not in ('source','media_id','media_type','season','category','metadata_links') for k in body.identity):raise HTTPException(400,'批量仅绑定作品与季数；每个文件的集数独立识别')
    if body.rescrape_mapped and (body.status!='all' or body.all_pending or not body.ids or body.identity or body.source):raise HTTPException(400,'重刮资料仅接受明确选择的资源，不重新匹配身份')
    if body.refresh_identity and (not body.rescrape_mapped or len(body.ids)!=1 or not media.valid_identity(body.refresh_identity)):
        raise HTTPException(400,'只能为明确选择的一项已入库资源刷新资料')
    options={'source':body.source,'identity':body.identity,'automatic':automatic}
    if body.status!='all':options['status']=body.status
    if body.rescrape_mapped:
        options['rescrape_mapped']=True
        if body.refresh_identity:options['refresh_identity']=body.refresh_identity
    with db.tx() as c:
        where,args=resource_filter('all',body.category,body.q if body.all_pending else '')
        if not body.all_pending:
            where+=' AND n.id=ANY(%s)'
            args.append(body.ids)
        rows=c.execute(f"""SELECT n.id FROM resource_search_names n WHERE {where} AND {batch_scope(options)}
          ORDER BY n.updated_at,n.id LIMIT 1000""",args).fetchall()
        ids=[str(x['id']) for x in rows]
        if not ids:return {'ok':True,'skipped':True,'message':'所选资源中没有可重刮的已入库项' if body.rescrape_mapped else '没有待识别或待入库资源'}
        key=digest(json.dumps([sorted(ids),body.organize,options],sort_keys=True))
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,42))',(key,))
        existing=c.execute("SELECT id FROM resource_automation WHERE fingerprint=%s AND state IN ('queued','running')",(key,)).fetchone()
        if existing:return {'ok':True,'id':str(existing['id']),'skipped':True,'message':'相同资源批次已排队'}
        bid=uuid.uuid4();c.execute('INSERT INTO resource_automation(id,fingerprint,ids,organize,options) VALUES(%s,%s,%s,%s,%s)',(bid,key,Jsonb(ids),body.organize,Jsonb(options)))
    return {'ok':True,'id':str(bid),'count':len(ids),'message':'已排队自动识别；不确定条目保留手动确认'}

def install(app,admin):
    @app.get('/api/resources/item/{rid}',dependencies=[Depends(admin)])
    def item(rid:uuid.UUID):
        with db.tx() as c:row=c.execute('SELECT * FROM resources WHERE id=%s AND retired_at IS NULL',(rid,)).fetchone()
        if not row:raise HTTPException(404,'资源不存在或已移除')
        return row
    @app.post('/api/resources/auto-organize',dependencies=[Depends(admin)])
    def create(body:AutoOrganize):return submit(body)
    @app.get('/api/resources/automation',dependencies=[Depends(admin)])
    def batches(summary:bool=False):
        if summary:
            with db.tx() as c:
                return {'items':c.execute("""SELECT id,state,cursor,jsonb_array_length(ids) AS total,updated_at
                    FROM resource_automation ORDER BY created_at DESC LIMIT 8""").fetchall()}
        with db.tx() as c:return {'items':c.execute("SELECT id,state,cursor,jsonb_array_length(ids) AS total,jsonb_array_length(results) AS result_total,(SELECT coalesce(jsonb_agg(value),'[]'::jsonb) FROM (SELECT value FROM jsonb_array_elements(results) WITH ORDINALITY ORDER BY ordinality DESC LIMIT 50) latest) AS results,last_error,updated_at FROM resource_automation ORDER BY created_at DESC LIMIT 8").fetchall()}
    @app.get('/api/resources/automation/{bid}',dependencies=[Depends(admin)])
    def batch_results(bid:uuid.UUID,page:int=1,q:str='',state:str=''):
        page=max(1,min(page,10000));pattern='%'+q[:200]+'%'
        with db.tx() as c:
            row=c.execute('SELECT id,state,cursor,jsonb_array_length(ids) AS total FROM resource_automation WHERE id=%s',(bid,)).fetchone()
            if not row:raise HTTPException(404,'识别批次不存在')
            where="id=%s AND (%s='' OR value->>'state'=%s) AND coalesce(value->>'path','') ILIKE %s"
            args=(bid,state,state,pattern)
            rows=c.execute('SELECT value FROM resource_automation CROSS JOIN LATERAL jsonb_array_elements(results) WITH ORDINALITY WHERE '+where+' ORDER BY ordinality LIMIT 30 OFFSET %s',args+((page-1)*30,)).fetchall()
            total=c.execute('SELECT count(*) AS n FROM resource_automation CROSS JOIN LATERAL jsonb_array_elements(results) WHERE '+where,args).fetchone()['n']
        return row|{'items':[x['value'] for x in rows],'result_total':total,'page':page,'page_size':30}

    @app.post('/api/resources/automation/{bid}/cancel',dependencies=[Depends(admin)])
    def cancel(bid:uuid.UUID):
        with db.tx() as c:
            updated=c.execute("UPDATE resource_automation SET state='cancelled',updated_at=now() WHERE id=%s AND state IN ('queued','running') AND (lease_until IS NULL OR lease_until<now()) RETURNING id",(bid,)).fetchone()
            if not updated:raise HTTPException(409,'批次已结束或正在处理一个文件，请等待本项处理结束')
            db.audit('recognition','已取消该批次剩余操作；已生成的入库任务可在任务页管理',bid,conn=c)
        return {'ok':True,'message':'已取消该批次剩余识别'}

def one(manual_only=False):
    import threading
    from . import playback_intake
    with db.tx() as c:
        c.execute('SELECT pg_advisory_xact_lock(67922241)')
        playback=playback_intake.decision(c)
        if playback['mode']!='idle':
            if not playback_intake.allowed(c,playback,manual_only):return False
            batch=playback_intake.batch(c,lock=True)
            if batch:playback_intake.reserve(c,playback)
        else:
            from .task_priority import follow_active
            manual_only=manual_only or follow_active(c)
            batch=c.execute("SELECT * FROM resource_automation WHERE state IN ('queued','running') AND next_run<=now() AND (NOT %s OR coalesce(options->>'automatic','false')<>'true') AND (lease_until IS NULL OR lease_until<now()) ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1",(manual_only,)).fetchone()
        if not batch:return False
        c.execute("UPDATE resource_automation SET state='running',lease_until=now()+interval '5 minutes' WHERE id=%s",(batch['id'],))
    rid=uuid.UUID(batch['ids'][batch['cursor']])
    stop=threading.Event()
    def heartbeat():
        while not stop.wait(30):
            try:
                with db.tx() as c:c.execute("UPDATE resource_automation SET lease_until=now()+interval '5 minutes' WHERE id=%s AND cursor=%s AND state='running'",(batch['id'],batch['cursor']))
            except Exception:pass
    keeper=threading.Thread(target=heartbeat,daemon=True);keeper.start();resource=None
    options=batch.get('options') or {}
    token=playback_intake.active.set(playback['mode'] if options.get('automatic') else '')
    try:
        with db.tx() as c:
            playback_intake.checkpoint(c)
            resource=c.execute(f"""SELECT r.* FROM resources r JOIN resource_search_names n ON n.id=r.id
                WHERE r.id=%s AND r.available AND r.retired_at IS NULL AND r.missing_since IS NULL
                AND NOT r.labels ?| array['primary_deleted','mapping_quarantine'] AND {batch_scope(options)}""",(rid,)).fetchone()
            pending=pending_intake(c,rid) if resource and options.get('automatic') and not options.get('rescrape_mapped') else None
        from .disc_policy import holds
        if not resource:result={'state':'skipped','reason':'资源已移除或不再符合本批次筛选条件'}
        elif pending:result={'state':'skipped','reason':pending['message'],'job_id':pending.get('id')}
        elif holds(resource):result={'state':'skipped','reason':'按网盘 ISO 策略暂停识别及入库'}
        else:
            if options.get('rescrape_mapped'):
                if not resource['emby_item_id'] or not resource['verified_at'] or resource['labels'].get('content_changed'):
                    result={'state':'skipped','reason':'资源身份或映射需要核对，未重刮'}
                else:
                    from .api import Rescrape,rescrape_selected
                    title=resource['labels'].get('title') or Path(resource['path']).stem
                    identity=resource['identity'];requested=options.get('refresh_identity')
                    if requested:
                        if media.asset_key(requested)!=media.asset_key(identity):raise HTTPException(409,'资源身份或季集已变化，请刷新列表后重试')
                        identity=identity|{'metadata_links':identity.get('metadata_links',{})|requested.get('metadata_links',{})}
                    rescrape_selected(Rescrape(title=title,identity=identity),rid)
                    result={'state':'completed','reason':'已刷新所选资源的元数据和封面'}
            else:
                paced=playback_intake.active.get() in ('direct','proxy')
                idle_reason=''
                waiting_identity=resource['identity']
                try:
                    try:
                        result=identify(resource,options) if options.get('source') or options.get('identity') else identify(resource)
                    except Deferred:
                        # Let all ordinary evidence (including release orders)
                        # run first. Only an uncached masked-folder lookup
                        # needs the idle-only NFO reader.
                        from . import nfo_evidence
                        if (not paced or not nfo_evidence.candidate(resource) or
                                db.setting(nfo_evidence.key(resource),{}).get('until',0)>time.time()):raise
                        idle_reason='等待播放结束后读取剧集目录资料并复核编号'
                    if not idle_reason and result['state']=='matched' and batch['organize']:
                        playback_intake.checkpoint()
                        if playback_intake.active.get()=='proxy' and resource['provider_hash']:
                            # identify() may just have attached the original's
                            # identity. Check the saved row before any stat.
                            with db.tx() as c:
                                fresh=c.execute('SELECT * FROM resources WHERE id=%s',(rid,)).fetchone()
                            if fresh and equivalent(fresh):
                                waiting_identity=result.get('identity',waiting_identity)
                                idle_reason='等待代理播放结束后核验主副文件大小和强散列'
                        if not idle_reason:
                            queued=queue_resource(rid,automatic=True) if options.get('automatic') else queue_resource(rid)
                            if queued.get('pending_intake'):pending=queued
                            if queued.get('review'):result=mark(resource|{'identity':result.get('identity',resource['identity'])},'manual',queued['message'])
                            else:result.update(state='merged' if queued.get('merged') else 'skipped' if queued.get('skipped') else 'queued',reason=queued['message'],job_id=queued.get('id'))
                except MetadataIdentityMissing as error:
                    result=mark(resource,'manual',error.safe_message)
                if idle_reason:
                    # A single item waits, not the whole batch. Keep its
                    # evidence and merge_only flag. Idle intake re-evaluates
                    # the original resource, never an inferred replacement.
                    with db.tx() as c:
                        if not c.execute("""SELECT 1 FROM resource_automation WHERE id=%s AND cursor=%s
                            AND state='running' FOR UPDATE""",(batch['id'],batch['cursor'])).fetchone():return False
                        saved=c.execute("""UPDATE resources SET labels=(labels-'automation_snapshot')||%s
                            WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s AND identity=%s
                              AND mapping_version=%s AND available AND emby_item_id='' AND retired_at IS NULL
                              AND missing_since IS NULL AND NOT labels ?| array['content_changed','mapping_quarantine']
                            RETURNING id""",(Jsonb({'automation_wait_idle':idle_reason}),rid,resource['path'],
                            resource['size'],resource['provider_hash'],Jsonb(waiting_identity),resource['mapping_version'])).fetchone()
                        waiting={'id':str(rid),'path':resource['path'],'state':'waiting' if saved else 'skipped',
                                 'reason':idle_reason if saved else '资源已变化，未修改新记录'}
                        c.execute("""UPDATE resource_automation SET cursor=cursor+1,results=results||%s,
                            state=%s,lease_until=NULL,attempts=0,last_error='',updated_at=now() WHERE id=%s""",
                            (Jsonb([waiting]),'completed' if batch['cursor']+1==len(batch['ids']) else 'running',batch['id']))
                    return True
        if result['state']=='manual':
            from . import title_identity
            title_identity.notice(resource,result['reason'])
        result.update(id=str(rid),path=resource['path'] if resource else '')
        if resource and not pending and not batch.get('options',{}).get('rescrape_mapped'):
            with db.tx() as c:c.execute("UPDATE resources SET labels=(labels-'automation_wait_idle')||jsonb_build_object('automation_snapshot',jsonb_build_array(path,size,provider_hash,identity,%s::int)) WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s",(RECOGNITION_VERSION,rid,resource['path'],resource['size'],resource['provider_hash']))
        with db.tx() as c:
            next_cursor=batch['cursor']+1
            if playback_intake.active.get() in ('direct','proxy') and result['state'] in ('matched','queued','merged'):
                db.audit('paced_recognition','播放期间已完成单文件识别',rid,
                         {'paced_intake':playback_intake.active.get()},conn=c)
            c.execute("UPDATE resource_automation SET cursor=%s,results=results||%s,state=%s,lease_until=NULL,attempts=0,last_error='',updated_at=now() WHERE id=%s AND cursor=%s",(next_cursor,Jsonb([result]),'completed' if next_cursor==len(batch['ids']) else 'running',batch['id'],batch['cursor']))
    except Deferred as error:
        with db.tx() as c:c.execute("UPDATE resource_automation SET lease_until=NULL,next_run=now()+%s*interval '1 second',last_error=%s,updated_at=now() WHERE id=%s",(min(3600,max(5,error.retry_after)),redacted_error(error),batch['id']))
    except Exception as error:
        if isinstance(error,UpstreamError) and not error.permanent:
            # One unavailable metadata source must not hold all later files at
            # the head of a batch. Retry this resource in a later bounded pass.
            delay=error.retry_after if isinstance(error,PendingOriginal) else min(21600,max(1800,error.retry_after))
            result={'id':str(rid),'path':resource['path'] if resource else '', 'state':'waiting','reason':redacted_error(error)+'；此项延后重试，其他资源继续处理'}
            with db.tx() as c:
                if resource:
                    detail={'state':'waiting','reason':result['reason']}
                    if isinstance(error,PendingOriginal):detail['merge_only']=True
                    c.execute("UPDATE resources SET labels=(labels-'automation_snapshot')||%s WHERE id=%s AND path=%s AND size=%s AND provider_hash=%s AND emby_item_id=''",(Jsonb({'automation_retry_at':int(time.time())+delay,'recognition':detail}),rid,resource['path'],resource['size'],resource['provider_hash']))
                c.execute("UPDATE resource_automation SET cursor=cursor+1,results=results||%s,state=%s,lease_until=NULL,attempts=0,last_error='',updated_at=now() WHERE id=%s AND cursor=%s",(Jsonb([result]),'completed' if batch['cursor']+1==len(batch['ids']) else 'running',batch['id'],batch['cursor']))
                db.audit('recognition_wait',result['reason'],rid,conn=c)
            return True
        result={'id':str(rid),'state':'failed','reason':str(error.detail)[:200] if isinstance(error,HTTPException) else redacted_error(error)}
        if resource:
            with db.tx() as c:c.execute('UPDATE resources SET labels=labels||%s WHERE id=%s AND path=%s AND size=%s',(Jsonb({'automation_retry_at':int(time.time())+21600}),rid,resource['path'],resource['size']))
        with db.tx() as c:c.execute('UPDATE resource_automation SET cursor=cursor+1,results=results||%s,state=%s,lease_until=NULL,attempts=0,last_error=%s,updated_at=now() WHERE id=%s AND cursor=%s',(Jsonb([result]),'completed' if batch['cursor']+1==len(batch['ids']) else 'running',result['reason'],batch['id'],batch['cursor']))
        db.audit('recognition_error',result['reason'],rid)
    finally:
        playback_intake.active.reset(token)
        stop.set();keeper.join(timeout=1)
    return True
