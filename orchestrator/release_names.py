"""Tracker-independent release syntax. Explicit tokens outrank absolute numbers."""
import re,unicodedata

CN='零一二三四五六七八九十百千两'
SEP=r'[ ._\-]'
TECH=r'(?:4320[pi]|2160[pi]|1440[pi]|1080[pi]|720[pi]|576[pi]|480[pi]|[48]K|UHD|FHD|WEB[ ._-]?(?:DL|RIP)|Blu[ ._-]?Ray|BDRIP|BRRIP|HDTV|REMUX|DVDRIP|DVD|HEVC|AVC|AV1|H[ ._-]?26[45]|X26[45]|AAC|DDP?|DTS|TRUEHD|ATMOS|HDR10?\+?|DOVI|DOLBY[ ._-]?VISION|10[ ._-]?BIT|CHS|CHT|ENG|JPN|GB|BIG5|简繁(?:中字|内封)?|中文字幕|国语|粤语|中字)'
GROUPS={'mteam','mteamtv','mweb','pterweb','pter','ourtv','ubweb','hdsweb','hdsky','hdarea','chdbits','chd','cmct','wiki','frds','beast','ttg','pthome','hhweb','hdchina','hares','framestor','ctrlhd','vcbstudio','leaguenf','byndr','pt','rss'}
RELEASE_NOTE=re.compile(
    r'(?i)(?:DIY[ ._-]*(?:LD[ ._-]*)?)?(?:[ ._,+|、/-]*(?:官译|内封|內封|内嵌|內嵌|外挂|外掛|'
    r'[1-9]?特效|精[调調][轴軸]|双语|雙語|'
    r'中字|字幕|配音|音轨|音軌|国语|國語|粤语|粵語|日语|日語|简体|簡體|繁体|繁體|'
    r'简繁|簡繁|简中|簡中|繁中|双字|雙字|[中英日韩韓国國粤粵简簡繁双雙]))+'
    r'|(?:HDR(?:10\+?)?\s*\+\s*)?杜比视界双版本|Netflix尝鲜版(?:\s*[,，]\s*CC即将发行蓝光)?|(?:Netflix|[网網]飞|網飛)版'
)

def normalize(text):
    value=unicodedata.normalize('NFKC',str(text))[:4096]
    return ''.join(c for c in value if unicodedata.category(c)!='Cf').replace('–','-').replace('—','-').replace('～','~')


def years(text):
    from datetime import date
    # A number glued to a title is not a release date (唐探1900). When a
    # numeric English title precedes the real date, the last date is the one
    # adjacent to release tags; preserve the title's earlier number.
    return [m for m in re.finditer(r'(?<![\w])(?:19|20)\d{2}(?![A-Za-z0-9]|\s*[×✕xX]\s*\d{3,4}\b)',normalize(text)) if m.start()>0 and int(m[0])<=date.today().year+1]

def release_year(text):
    text=normalize(text);dates=years(text)
    # An explicit work date outranks a later streaming/remaster marketing date.
    explicit=[m for m in dates if text[m.start()-1] in '(（' and text[m.end():m.end()+1] in ')）']
    if explicit:return explicit[0]
    return (dates[0] if len({m[0] for m in dates})==1 else dates[-1]) if dates else None


def scope(text):
    from .naming import number
    text=normalize(text)
    # Never mistake a date following the episode for a range end.
    if '-' in text:
        text=re.sub(r'(?i)(EP?\d{1,4})\s*-\s*(?=(?:19|20)\d\d(?:[-./]\d\d?[-./]\d\d?(?!\d)|[ ._-]+(?:\d{3,4}p|[48]k)\b))',r'\1 ',text)
    # Treat 第289集至第290集 like 第289-290集, including enumerated badges.
    if '集' in text:
        text=re.sub(r'(?<!\d)(\d{1,4})\s*集\s*[-~至到]\s*第?\s*(\d{1,4})\s*集',r'\1-\2集',text)
    # Canonical webpage scopes can enumerate disjoint ranges. Preserve every
    # listed episode rather than widening gaps or stopping after the first run.
    segments=re.findall(r'(?:第\s*)?(?<!\d)(\d{1,4})(?:\s*[-~至到]\s*(\d{1,4}))?\s*集',text)
    if len(segments)>1 and re.search(r'[/、,，;；|+]',text):
        seasons=re.findall(r'第\s*(\d{1,3})\s*季',text)
        if len(set(seasons))>1:return {'conflict':True}
        episodes=set()
        for a,b in segments:
            lo,hi=int(a),int(b or a)
            if not 1<=lo<=hi<=10000:return {'conflict':True}
            episodes.update(range(lo,hi+1))
        return {'season':int(seasons[0]) if seasons else None,'start':min(episodes),'end':max(episodes),'episodes':sorted(episodes),'pack':True}
    # S01E289-E291 is a range. S01EP289+EP291 lists only two numbers.
    m=re.search(r'(?i)(?<![A-Za-z0-9])S(\d{1,3})[ ._-]*EP?(\d{1,4})'
                r'(?:((?:[ ._+,&、]*EP?\d{1,4})+)|\s*[-~至到]\s*(?:S\d{1,3}[ ._-]*)?(?:EP?)?(\d{1,4}))?'
                r'(?![A-Za-z0-9])',text)
    if m:
        s,a,b=int(m[1]),int(m[2]),int(m[4] or m[2])
        if m[3]:
            episodes=[a,*map(int,re.findall(r'\d+',m[3]))]
            if episodes!=sorted(set(episodes)):return {'conflict':True}
            b=episodes[-1]
        if not 0<=s<=999 or not 1<=a<=b<=10000:return {'conflict':True}
        repeats={(int(season),int(episode)) for season,episode in re.findall(r'(?i)(?<![A-Za-z0-9])S(\d{1,3})[ ._-]*EP?(\d{1,4})',text)}
        if any(season!=s or episode not in (a,b) for season,episode in repeats):
            return {'conflict':True}
        result={'season':s,'start':a,'end':b,'pack':a!=b}
        if m[3]:result['episodes']=episodes
        return result
    m=re.search(r'(?i)(?<!\d)(\d{1,3})x(\d{1,3})(?!\d)',text)
    if m:return {'season':int(m[1]),'start':int(m[2]),'end':int(m[2]),'pack':False}
    season_matches=re.findall(r'(?i)(?<![A-Za-z0-9])(?:S|Season[ ._-]*)(\d{1,3})(?![A-Za-z0-9])|第\s*(['+CN+r'\d]+)\s*[季期]|시즌\s*(\d{1,3})',text)
    seasons={int(a or c) if a or c else number(b) for a,b,c in season_matches}
    if len(seasons)>1:return {'conflict':True}
    season=next(iter(seasons),None)
    m=re.search(r'(?i)(?:E(?:P(?:ISODE)?)?[ ._-]*|第\s*)?(?<!\d)(\d{1,4})\s*[-~至到]\s*(?:E(?:P)?[ ._-]*|第\s*)?(\d{1,4})\s*(?:集|話|话|eps?\b|END\b|完)|(?<![A-Za-z0-9])(?:EP?|Episodes?)[ ._-]*(\d{1,4})\s*[-~至到]\s*(?:EP?)?(\d{1,4})(?![A-Za-z0-9])',text)
    if m:
        a,b=int(m[1] or m[3]),int(m[2] or m[4])
        return {'season':season,'start':a,'end':b,'pack':a!=b} if 1<=a<=b<=10000 else {'conflict':True}
    complete=re.search(r'全\s*(\d{1,4})\s*集',text)
    if complete:return {'season':season,'start':1,'end':int(complete[1]),'pack':True}
    m=re.search(r'(?:第\s*)?(['+CN+r'\d]+)\s*[集話话](?=$|[\s.\-_\]】()（）])|(?:제\s*)?(\d{1,4})\s*[화회](?:$|\W)|(?i:(?<![A-Za-z0-9])(?:EP?|Episode)[ ._-]*(\d{1,4})(?![A-Za-z0-9]))',text)
    if m:
        ep=number(m[1]) if m[1] else int(m[2] or m[3])
        return {'season':season,'start':ep,'end':ep,'pack':False} if ep and 1<=ep<=10000 else {'conflict':True}
    m=re.search(r'(?i)(?:全\s*(\d{1,4})\s*集|Complete(?:[ ._-]+Season)?|全集|合集|(?<!\w)PACK(?!\w))',text)
    if m:
        result={'season':season,'pack':True}
        if m[1]:result.update(start=1,end=int(m[1]))
        return result
    # Fansub absolute syntax is accepted only in delimiters, never a year or 4K.
    m=re.search(r'(?:\[|【)(\d{1,3})(?:v\d)?(?:\]|】)|\s-\s(\d{1,3})(?:v\d)?(?=$|[ ._\-\[])',text)
    if m:
        ep=int(m[1] or m[2]);return {'season':season,'start':ep,'end':ep,'pack':False,'absolute':True} if ep>0 else {}
    return {'season':season,'pack':True} if season is not None else {}

def titles(text,strip_year=True,keep_translations=False):
    """Keep bracketed Chinese names; remove technical/group wrappers, not keywords."""
    text=normalize(text)
    text=re.sub(r'^映画\s*(?=[『「])','',text)
    text=re.sub(r'[\[【(\*]([^\]】)\*]{1,64})[\]】)\*]',
                lambda m:' ' if RELEASE_NOTE.fullmatch(m[1].strip()) else m[0],text)
    text=re.sub(r'(^|[ ._-])(?:内封|內封|内嵌|內嵌)(?:简繁|簡繁|简中|簡中|繁中|中字|字幕)(?=$|[ ._-])',' ',text)
    # A source code immediately before a WEB release marker is a service tag.
    # Preserve the same letters when they occur within the actual work title.
    text=re.sub(r'(?i)[ ._-](?:NF|AMZN|DSNP|HMAX|ATVP|iT)(?=[ ._-]+(?:(?:2160|1080|720)p[ ._-]+)?WEB[ ._-]?(?:DL|RIP|(?:2160|1080|720)p)\b)',' ',text)
    text=re.sub(r'(?i)[\[【(（]\s*(?:(?:\d+(?:[.,]\d+)?\s*(?:TiB|GiB|MiB|TB|GB|MB))|(?:UHD\s*)?(?:蓝光|原盘|流媒体)(?:版)?|(?:类型|评分|片长|豆瓣|IMDb)\s*[:：]?.{0,65})\s*[\]】)）]',' ',text)
    text=re.sub(r'(?i)[\[【](?:1080[pi]|2160[pi]|720[pi]|[48]K)(?:重编码|重編碼|重压|重壓|中字|字幕|简繁|簡繁|内封|內封|內嵌|内嵌)+[\]】]','',text)
    text=re.sub(r'(?i)[\[{](?:tmdb|tvdb)(?:id)?[=:-]\d+[\]}]','',text)
    # Only a trailing extension is removed; release dots remain word separators.
    text=re.sub(r'(?i)\.(?:mkv|mp4|m4v|avi|ts|m2ts|mov|torrent)$','',text)
    # A final title letter E before a release year and a separate Sxx marker
    # isn't an Eyyyy episode token. Use parentheses to keep it as a year.
    text=re.sub(r'(?i)(\w[ ._-]+E)[ ._-]+((?:19|20)\d{2})(?=[ ._-]+S\d{1,3}(?:E\d|\b))',r'\1 (\2)',text)
    text=re.split(r'(?i)(?<![A-Za-z0-9])S\d{1,3}(?:[ ._-]*E\d|\b)|Season[ ._-]*\d|\d{1,3}x\d{1,3}\b|第\s*['+CN+r'\d]+\s*[季期集話话]|(?<!\d)\d{1,4}\s*(?:[-~至到]\s*\d{1,4})?\s*[集話话]|(?<![A-Za-z0-9])(?:EP?|Episodes?)[ ._-]*\d|시즌\s*\d|(?:제\s*)?\d+\s*[화회기]',text)[0]
    text=re.split(r'(?i)(?:^|[\s.\-_\[【])'+TECH+r'(?=$|[\s.\-_\]】(（])',text)[0]
    # Keep numeric titles (1917, 2001, Blade Runner 2049); only a trailing
    # plausible release year with a preceding title is removed.
    chosen=release_year(text)
    if chosen and strip_year:
        # A bracketed translation after a date is still title evidence.
        translated=re.findall(r'[\[【(（]([^\]】)）]+)[\]】)）]',text[chosen.end():])
        cjk=r'[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]'
        translated=[x for x in translated if re.search(cjk,x)] if keep_translations and not re.search(cjk,text[:chosen.start()]) else []
        text=text[:chosen.start()]+''.join(' ['+x+']' for x in translated)
    text=re.split(r'\[(?:\d{1,3})(?:v\d)?\]|\s-\s\d{1,3}(?:v\d)?(?:$|\s)',text)[0]
    text=text.strip(' ._-')
    text=re.sub(r'(?i)[ ._-]+(?:the[ ._-]+)?complete[ ._-]+(?:series|collection|seasons?)$|[ ._-]+(?:全集|全系列)$','',text)
    text=re.sub(r'(?:[ ._-]+)(?:内封|內封|内嵌|內嵌)(?:中字|字幕|简繁|簡繁|简中|繁中|簡中|繁中)*$', '',text)
    chunks=re.split(r'\s*[/|]\s*|[\[\]【】〖〗「」『』]',text)
    result=[]
    for chunk in chunks:
        chunk=re.sub(r'[._]+',' ',chunk).strip(' -()（）')
        if len(chunk)<2 or re.fullmatch(r'(?i)'+TECH,chunk):continue
        if re.fullmatch(r'(?i).*(?:Raws|Subs?|字幕组|字幕組|压制|壓製)',chunk):continue
        if re.sub(r'[\W_]+','',chunk.casefold()) in GROUPS:continue
        if re.fullmatch(r'(?:国|粤|英|日|韩|中|双|多|简|繁|内封|内嵌|字幕|配音|语|音轨|中字|体)+',chunk):continue
        if chunk not in result:result.append(chunk)
    return result

def title_matches(text,expected):
    """Unicode token boundaries prevent Alien/Aliens and 仙逆/仙逆传 collisions."""
    text=normalize(text).casefold();expected=normalize(expected).casefold().strip()
    words=re.findall(r'[^\W_]+',expected)
    if not words:return False
    pattern=r'[\W_]+'.join(re.escape(x) for x in words)
    return bool(re.search(r'(?<![^\W_])'+pattern+r'(?![^\W_])',text))
