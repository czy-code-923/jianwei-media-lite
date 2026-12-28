"""Use a small, local tvshow.nfo as evidence only for anonymized series."""
from pathlib import PurePosixPath
import re
import time
from xml.etree import ElementTree
from psycopg.types.json import Jsonb
from . import db,media
from .adapters import OpenList,Deferred,UpstreamError
from .security import digest

MAX_FILE=64*1024
FOLDER=re.compile(r'(?:S|Season[ ._-]*)(\d{1,3})(?:[ ._-](?:国语|日语|粤语|英语|台配|国配|日配|双语))?',re.I)
LEAF=re.compile(r'S(\d{1,3})E(\d{1,5})(?:[ ._-](?:国语|日语|粤语|英语|台配|国配|日配|双语))?',re.I)


def candidate(resource):
    path=PurePosixPath(resource.get('path') or '')
    labels=resource.get('labels') or {}
    if (not resource.get('connector_id') or not resource.get('available') or resource.get('retired_at')
        or resource.get('emby_item_id') or (resource.get('identity') or {}).get('media_id')
        or any(k in labels for k in ('content_changed','library_detached','invalid_media','disc_image'))
        or not path.is_absolute() or '..' in path.parts or '\\' in str(path)
        or path.suffix.lower() not in media.VIDEO-media.AUDIO
        or len(path.parts)<5 or '**' not in path.parent.parent.name):return ''
    season=FOLDER.fullmatch(path.parent.name)
    item=LEAF.fullmatch(path.stem)
    if not season or not item or int(season[1])!=int(item[1]) or not int(item[1]) or not int(item[2]):return ''
    return str(path.parent.parent/'tvshow.nfo')


def parse(raw):
    if not 0<len(raw)<=MAX_FILE or b'\0' in raw or re.search(br'<!\s*(?:ENTITY|DOCTYPE)',raw,re.I):return {}
    try:node=ElementTree.fromstring(raw.decode('utf-8-sig'))
    except (ValueError,ElementTree.ParseError):return {}
    if node.tag!='tvshow':return {}
    def unique(tag,source=None):
        fields={str(child.text or '').strip() for child in node
                if child.tag==tag or (source and child.tag=='uniqueid' and child.get('type')==source)}
        return fields.pop() if len(fields)==1 else ''
    first=unique('year');title=unique('title')
    tmdb=unique('tmdbid','tmdb');tvdb=unique('tvdbid','tvdb')
    if (not re.fullmatch(r'(19|20)[0-9]{2}',first) or not 1<len(title)<=120
            or not all(re.fullmatch('[1-9][0-9]{0,9}',s) for s in (tmdb,tvdb))):return {}
    return {'title':title,'year':int(first),'tmdb':int(tmdb),'tvdb':int(tvdb)}


def key(resource):
    return 'show_hint_'+digest(str(resource['connector_id'])+'\n'+candidate(resource))


def confirmed(conn,resource):
    if not candidate(resource):return False
    row=conn.execute('SELECT value FROM settings WHERE key=%s',(key(resource),)).fetchone()
    return bool(row and row['value'].get('confirmed') and row['value'].get('until',0)>time.time())


def read(resource):
    from . import subtitles,background_budget
    path=candidate(resource)
    if not path:return {}
    name=key(resource)
    saved=db.setting(name,{})
    if saved.get('until',0)>time.time():return saved.get('hint',{})
    if background_budget.playback_active():raise Deferred('播放优先，稍后核对剧集目录',retry_after=30)
    site=next((s for s in db.connectors('openlist') if s['id']==resource['connector_id']),None)
    if not site or not db.connectors('tmdb'):return {}
    # Only inspect the immediate series folder. Never follow paths, URLs
    # or embedded artwork from untrusted XML. Use normal account admission.
    hint={}
    contents=OpenList(site).list(str(PurePosixPath(path).parent),per_page=40).get('content') or []
    matches=[f for f in contents if f.get('name')=='tvshow.nfo' and not f.get('is_dir')]
    if len(matches)==1 and 0<int(matches[0].get('size') or 0)<=MAX_FILE:
        if background_budget.playback_active():raise Deferred('播放优先，稍后读取剧集资料',retry_after=30)
        try:hint=parse(subtitles.read(site,path,int(matches[0]['size'])))
        except Deferred:raise
        except UpstreamError as error:
            if not error.permanent:raise
    db.save_setting(name,{'hint':hint,'until':int(time.time())+(21600 if hint else 3600)})
    return hint


def verify(resource,parsed,hint,meta):
    from . import artwork,title_identity
    leaf=LEAF.fullmatch(PurePosixPath(resource['path']).stem)
    season=artwork.season_metadata(meta,parsed['season'])
    ok=(leaf and int(leaf[1])==parsed['season'] and int(leaf[2])==parsed['episode']
        and str(meta.get('id'))==str(hint['tmdb'])
        and str((meta.get('external_ids') or {}).get('tvdb_id'))==str(hint['tvdb'])
        and str(meta.get('first_air_date',''))[:4]==str(hint['year'])
        and title_identity.key(hint['title']) in {title_identity.key(s) for s in
            [meta.get('name'),meta.get('original_name'),*meta.get('_aliases',[])] if s}
        and sum(1 for e in season.get('episodes',[]) if e.get('episode_number')==parsed['episode']
                and e.get('season_number',parsed['season'])==parsed['season'])==1)
    if ok:
        with db.tx() as c:
            c.execute("""UPDATE settings SET value=value||'{"confirmed":true}'::jsonb,updated_at=now()
                         WHERE key=%s AND value->>'confirmed' IS DISTINCT FROM 'true'
                         AND value->'hint'=%s""",(key(resource),Jsonb(hint)))
    return bool(ok)
