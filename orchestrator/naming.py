"""Conservative path parsing. A proposal never renames an upstream cloud file."""
import re,unicodedata
from pathlib import PurePosixPath
from . import media,libraries
from .security import safe_name

DIGITS={c:i for i,c in enumerate('零一二三四五六七八九')}
PROVIDER_TAG=re.compile(r'[\[{](tmdb|tvdb)(?:id)?[=:-](\d+)[\]}]',re.I)
NUMBERED_EPISODE=re.compile(r'(\d{1,4})(?:v[1-9])?(?:[ ._-]+(?:4K|8K|\d{3,4}p|HEVC|AVC|[HX][ .]?26[45]|HDR|SDR|WEB[ ._-]?(?:DL|RIP)|BLU[ ._-]?RAY|REMUX|AV1|10[ ._-]?BIT|HDR10\+?|DV|AAC|DDP(?:[ ._]?[257][ ._]?[01])?))*',re.I)
YEAR_ONLY_RELEASE=re.compile(r'((?:19|20)\d{2})[ ._-]+(?:[48]K|\d{3,4}p)'
    r'(?:[ ._-]+(?:NF|AMZN|DSNP|HDR10\+?|HDR|SDR|DV|\d{2,3}FPS|WEB[ ._-]?(?:DL|RIP)|BLU[ ._-]?RAY|'
    r'REMUX|HEVC|AVC|[HX][ .]?26[45]|AV1|10[ ._-]?BIT|AAC(?:[ ._]?[257][ ._]?[01])?|DDP(?:[ ._]?[257][ ._]?[01])?))*',re.I)
def number(text):
    text=unicodedata.normalize('NFKC',text)
    if text.isdigit():return int(text)
    if all(c in DIGITS or c in '十百千' for c in text):
        total=0;digit=0
        for c in text:
            if c in DIGITS:digit=DIGITS[c]
            else:total+=(digit or 1)*{'十':10,'百':100,'千':1000}[c];digit=0
        return total+digit
    if text=='两':return 2
    if '十' in text:
        a,b=text.split('十',1);return (DIGITS.get(a,1) if a else 1)*10+DIGITS.get(b,0)
    return DIGITS.get(text)

def clean_title(value):
    from .release_names import titles
    candidates=titles(value)
    if candidates:
        return next((x for x in candidates if re.search(r'[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]',x)),candidates[0])
    value=unicodedata.normalize('NFKC',value)
    value=re.split(r'(?i)시즌\s*\d+|제?\s*\d+\s*[화회기]|第[零一二三四五六七八九十百千\d]+(?:話|话|期)',value)[0]
    value=PROVIDER_TAG.sub('',value)
    value=re.split(r'(?i)S\d{1,3}[ ._-]*E\d|第[零一二三四五六七八九十百\d]+季|(?:第\s*)?[零一二三四五六七八九十百千\d]+\s*[集话話](?=$|[ ._\-\[【(（])',value)[0]
    value=re.split(r'(?i)(?:\b|[ ._-])(?:\d{3,4}p|[48]K|WEB[- .]?DL|WEBRIP|BluRay|HEVC|AVC|H[ .]?26[45]|X26[45]|AAC|DDP|HDR|DOVI)(?:\b|[ ._-])',value)[0]
    value=re.sub(r'[\[【][^\]】]*[\]】]','',value)
    value=re.sub(r'[（(]?(?:19|20)\d{2}[)）]?','',value)
    return re.sub(r'[._]+',' ',value).strip(' -_[]()（）')

def title_evidence(value):
    from .release_names import titles
    candidates=titles(value,keep_translations=True)
    return ' | '.join(candidates) if candidates else clean_title(value)

def file_evidence(path):
    """Folder context may complete an opaque filename, but cannot veto an exact filename match."""
    path=PurePosixPath(path.replace('\\','/'))
    leaf=parse('/cloud/'+path.name)
    if leaf.get('manual_reason') or NUMBERED_EPISODE.fullmatch(path.stem):return None
    if YEAR_ONLY_RELEASE.fullmatch(path.stem):return None
    if not leaf.get('file_title'):return None
    categories={name:key for key,name,_ in libraries.CATALOG}
    category=next((categories[x] for x in reversed(path.parts[:-1]) if x in categories),'')
    leaf['category']=category
    if not any(leaf.get(k) for k in ('episode','media_id','year')) and category in {key for key,_,kind in libraries.CATALOG if kind=='tvshows'}:
        return None  # no episode evidence, use the full-path fallback or ask for a season/episode
    return leaf


def collection_folder(value):
    return bool(re.fullmatch(
        r'(?i)(?:Netflix|奈飞|网飞|NF)(?:[\s(]+(?:Netflix|奈飞|网飞|网飞源|NF|WEB(?:[- .]?DL)?)[\s)]*)*'
        r'\s*(?:资源合集|网飞源|[中外港台日韩欧美]*剧集\s*\d+\s*部|电影|影视合集)'
        r'(?:\s*\(NF\s+WEB\))?(?:\s+中文字幕)?(?:\s*[【\[]?\d+(?:\.\d+)?\s*(?:Ti?B?|Gi?B?)[】\]]?)?',value))


def parse(path):
    path=unicodedata.normalize('NFKC',path)
    parts=list(PurePosixPath(path.replace('\\','/')).parts);filename=parts[-1];stem=PurePosixPath(filename).stem
    from . import series_release
    dated=any(series_release.DATED.fullmatch(part) for part in parts[-3:-1])
    normalized=series_release.clean(stem,dated=dated)
    if (series_release.EPISODE.search(normalized) or
            (len(parts)>=4 and series_release.FANSUB_NUMBER.match(normalized)
             and series_release.DATED.fullmatch(parts[-3])
             and series_release.season_directory(parts[-2],parts[-3]))):stem=normalized
    parts=[part for part in parts[:-1] if not collection_folder(part)]+[filename]
    # A terminal release checksum after a codec block is not a date. Keep
    # opaque numeric stems and timestamps subject to the normal refusal.
    if series_release.EPISODE.search(stem):
        stem=re.sub(r'(?i)(?<=[\]）)])\s*(?:\[[a-f0-9]{8}\]|\([a-f0-9]{8}\))$','',stem)
    if re.search(r'\d{8,}|\d{4}-\d{2}-\d{2}',PROVIDER_TAG.sub('',stem)):return {'manual_reason':'文件名包含采集时间戳或随机编号，需手动指定资料'}
    season_values=[];season_ranges=[]
    for component in parts:
        season_range=re.search(r'(?i)(?<![A-Za-z0-9])S(\d{1,3})\s*[-~至到]\s*S(\d{1,3})(?![A-Za-z0-9])',component)
        if season_range:
            low,high=map(int,season_range.groups())
            if low>high:return {'manual_reason':'合集季数范围无效，需手动指定'}
            season_ranges.append((low,high));continue
        match=re.search(r'(?i)(?:Season[ ._-]*|\bS)(\d{1,3})(?:\b|E)|第([零一二三四五六七八九十\d]+)季',component)
        if match:season_values.append(int(match[1]) if match[1] else number(match[2]))
    for component in parts:
        match=re.search(r'시즌\s*(\d{1,3})|(?:제\s*)?(\d{1,3})\s*기(?:$|\W)|第([零一二三四五六七八九十百千\d]+)期',component)
        if match:season_values.append(int(match[1] or match[2]) if match[1] or match[2] else number(match[3]))
    explicit=media.episode_number(stem)
    scope=media.release_scope(stem)
    if scope.get('conflict'):return {'manual_reason':'发布名的季集标记冲突，需人工核实'}
    joined=None
    if scope.get('pack') and scope.get('start')!=scope.get('end'):
        from . import joined_episode
        joined=joined_episode.parse(filename)
        if not joined or joined!=(scope.get('season'),scope.get('start'),scope.get('end')):
            return {'manual_reason':'单文件标注合集或多集范围，需人工确认实际季集，不按第一集入库'}
        explicit=joined[:2]
    if explicit and (series_release.EP_VARIANT.search(filename) or series_release.REPEATED_NUMBER.search(PurePosixPath(filename).stem)):
        # The canonical parser stops after a full SxxEyy. An independent EP,
        # 第N集, 1xNN, or season token may still contradict a variant spelling.
        other=media.release_scope(series_release.EPISODE.sub(' ',stem))
        if (other.get('conflict') or other.get('season') not in (None,explicit[0])
                or other.get('start') not in (None,explicit[1]) or other.get('end') not in (None,explicit[1])
                or re.search(r'(?i)S\d{1,3}E\d{1,4}\s*[,、+#]\s*\d',stem)):
            return {'manual_reason':'发布名的季集标记冲突，需人工核实'}
    if explicit:season_values.append(explicit[0])
    episode=explicit[1] if explicit else None
    if episode is None and scope.get('start') and not scope.get('pack'):episode=scope['start']
    if scope.get('season') is not None:season_values.append(scope['season'])
    # A matching nearest season folder plus explicit filename outranks stale
    # outer collection labels. A direct parent/file disagreement stays manual.
    nearest=None
    for component in reversed(parts[:-1]):
        value=media.release_scope(component)
        if value.get('season') is not None:
            nearest=value['season'];break
    nearest_confirmed=bool(explicit and nearest==explicit[0])
    if nearest_confirmed:season_values=[explicit[0]]
    seasons=set(x for x in season_values if x is not None)
    season_override=False
    if len(seasons)>1 and explicit:
        # A full release-title folder can have a stale Sxx label. Prefer the
        # explicit per-file SxxEyy only when both full titles agree; a plain
        # Season 02 folder or contradictory work names stay manual. The actual
        # provider episode must still exist before recognition commits it.
        from . import title_identity
        parent=series_release.clean(parts[-2]) if len(parts)>1 else ''
        a,b=clean_title(parent),clean_title(stem)
        if a and b and title_identity.key(a)==title_identity.key(b):
            seasons={explicit[0]};season_override=True
    if len(seasons)>1:return {'manual_reason':'文件夹与文件名的季数冲突，需手动指定'}
    season=next(iter(seasons),None)
    if not nearest_confirmed and season is not None and any(not low<=season<=high for low,high in season_ranges):return {'manual_reason':'单集季数不在文件夹合集范围内，需手动指定'}
    if episode is None:
        match=re.search(r'(?i)(?:(?:第\s*)?(?<!\d)(\d{1,4})\s*[集话話](?=$|[ ._\-\[【(（])|(?:^|[ ._\[-])E(?:P)?[ ._-]*(\d{1,4})(?:\b|[ ._\]-]))',stem)
        if match:episode=int(match[1] or match[2])
        if episode is None:
            match=re.search(r'(?:第)?([零一二三四五六七八九十百千\d]+)[話话集](?=$|[ ._\-\[【(（])|(?:제\s*)?(\d{1,4})\s*[화회](?:$|\W)',stem)
            if match:episode=number(match[1]) if match[1] else int(match[2])
    tagged=PROVIDER_TAG.findall(path)
    if len(set((s.lower(),int(i)) for s,i in tagged))>1:return {'manual_reason':'路径包含多个不同资料编号，需手动指定'}
    category_map={n:k for k,n,_ in libraries.CATALOG}|{'国产电影':'chinese_movies'}
    category=next((category_map[x] for x in reversed(parts[:-1]) if x in category_map),'')
    generic={x.casefold() for x in set(category_map)|{'见微媒体库','电影','剧集','动漫','Movies','TV','TV Shows','media','测试','见微副本','cloud','drive','library','downloads','staging','资源','合集','电视剧','Inbox','Incoming','待整理','待入库','资源待整理','视频','备份','转存','我的接收','我的分享','网盘下载','share','backup','video','videos','download','qBittorrent'}}
    parents=[];parent_years=[];parent_evidence=[]
    for index in range(len(parts)-2,0,-1):
        part=parts[index]
        if episode and series_release.season_directory(part,parts[index-1]):continue
        if re.fullmatch(r'시즌\s*\d+|(?:제\s*)?\d+\s*기|第[零一二三四五六七八九十百千\d]+期',part):continue
        if re.fullmatch(r'(?i)(?:(?:19|20)\d{2}年?|最新|热门|经典|新上|新片|高分|高清|4K|1080p|2160p|\s)*(?:电影|剧集|电视剧|合集|影视|资源|movies?|tv|series)(?:合集|资源|更新|\s)*',part):continue
        if part.casefold() in generic or re.fullmatch(r'(?i)Season[ ._-]*\d+|S\d+|第[零一二三四五六七八九十\d]+季|[\d]+[pP]|[48][kK]|[0-9a-f-]{32,36}|(?:115|cloud|drive)[-_].*|(?:\d{6,}|(?:19|20)\d{2}[-_.]\d{1,2}[-_.]\d{1,2})(?:[-_ ]?(?:备份|转存|整理|backup))?',part):continue
        part=series_release.clean(part,dated=bool(series_release.DATED.fullmatch(parts[index-1]))) if episode else part
        title=clean_title(part)
        if len(title)>=2:
            parents.append(title)
            parent_evidence.append(title_evidence(part))
            from .release_names import release_year
            found=release_year(part)
            parent_years.append(int(found[0]) if found else None)
    tv_categories={key for key,_,kind in libraries.CATALOG if kind=='tvshows'}
    # Require independent show, date, season and matching title. A year, a
    # numbered movie or an arbitrary track number cannot supply an episode.
    index=series_release.INDEX_TITLE.fullmatch(stem)
    if index and season and episode is None and len(parts)>=4 and series_release.SEASON_DIR.fullmatch(parts[-2]):
        folder=series_release.DATED.fullmatch(parts[-3])
        from .title_identity import key
        if folder and key(clean_title(index[2]))==key(folder[1]) and not media.release_scope(index[2]).get('start'):
            stem=index[2];episode=int(index[1])
    if episode is None and (season is not None or (parents and category in tv_categories)):
        # Number-only cloud filenames are meaningful when their containing
        # show folder is within a known TV category. The provider still must
        # confirm both the title and a unique season containing that episode.
        numbered=NUMBERED_EPISODE.fullmatch(stem)
        if numbered:episode=int(numbered[1])
    if episode is not None and not 1<=episode<=10000:return {'manual_reason':'集数超出支持范围'}
    file_title=clean_title(stem)
    if not re.search(r'\w',file_title or '') or episode and NUMBERED_EPISODE.fullmatch(stem):file_title=''
    opaque_release=YEAR_ONLY_RELEASE.fullmatch(stem) if file_title.isdigit() else None
    if opaque_release and parents and episode is None and season is None and category not in tv_categories:
        # A technical-only filename may inherit an exact folder title only
        # when its standalone release year independently agrees with that folder.
        if parent_years[0]!=int(opaque_release[1]):
            return {'manual_reason':'文件名只有年份和编码参数，所在目录未明确标注同一年份，需手动指定'}
        file_title=''
    title=parents[0] if parents else file_title
    if not title or len(title)>120 or re.search(r'\d{8,}|[0-9a-f]{16,}|\d{4}-\d{2}-\d{2}',title,re.I):
        return {'manual_reason':'命名无法可靠提取片名，保留原名并等待手动指定'}
    tv=episode is not None or season is not None or category in tv_categories
    from .release_names import release_year
    year=release_year(stem)
    result={'title':title,'file_title':file_title,'season':season,'episode':episode,'media_type':'tv' if tv else 'movie','category':category,'year':int(year[0]) if year else (parent_years[0] if parent_years else None)}
    evidence=title_evidence(stem) if file_title else ''
    result['title_evidence']=parent_evidence[0] if parents else evidence
    result['file_evidence']=evidence
    result['year_candidates']=list(dict.fromkeys(x for x in [result['year'],*(parent_years[:1])] if x))
    if season_override:result['season_evidence']='同片名完整发布文件夹季标冲突，采用文件明确SxxEyy并继续核实资料源季集'
    if tagged:result.update(source=tagged[-1][0].lower(),media_id=int(tagged[-1][1]))
    if joined:result['joined_through']=joined[2]
    if anchor:=series_release.evidence(parts,result):result['series_anchor']=anchor
    return result

def standard_name(meta,identity,original):
    title=safe_name(meta.get('_title') or meta.get('title') or meta.get('name') or '未命名')
    if identity.get('media_type')=='tv':
        if not identity.get('episode') or not identity.get('season'):return None
        title+=' - S%02dE%02d'%(int(identity['season']),int(identity['episode']))
        if identity.get('joined_through'):
            from . import joined_episode
            if not joined_episode.span(identity):return None
            title+='-E%02d'%int(identity['joined_through'])
    else:
        year=str(meta.get('release_date') or meta.get('first_air_date') or identity.get('year') or '')[:4]
        if year.isdigit():title+=' ('+year+')'
    quality=media.quality(original)
    for key in ('resolution','codec'):
        if quality[key]!='unknown':title+='.'+quality[key]
    return safe_name(title)+PurePosixPath(original).suffix.lower()
