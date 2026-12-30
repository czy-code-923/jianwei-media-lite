"""Independent dated series evidence for nested, multilingual episode releases."""
import re
from . import title_identity as titles

# Strip only a complete, bracketed credit before another title. A bare group
# name, an unknown bracket or a loose substring is still part of the evidence.
CREDITS={'lolihouse','nekomoekissaten','vcbstudio','dmg','airota','sakurato',
         'caso','hkacgfeatpnt','kamigami','moozzi2','flsnow','uhawings','awei',
         'shirokoi','dhr','pussub','liuyun','reinforce','gmteam','hysub','orionorigin'}
DATED=re.compile(r'([^()\[\]【】]{2,100}?)\s*\(((?:19|20)\d{2})\)')
EPISODE=re.compile(r'(?i)(?<![a-z0-9])S(\d{1,3})[ ._-]*E(\d{1,4})(?![a-z0-9])')
SEASON_DIR=re.compile(r'(?i)(?:Season[ ._-]*|S)(\d{1,3})')
INDEX_TITLE=re.compile(r'(\d{1,3})\s+-\s+(.+)')
SEASON_VARIANT=re.compile(
    SEASON_DIR.pattern+r'(?:\s*\(((?:19|20)\d{2})\)|(?:[ ._-]+(?:[48]K|(?:480|720|1080|2160)p|'
    r'[国國粤粵日英韩韓中][国國粤粵日英韩韓中]?(?:语|語|配|双语|雙語|双音轨|雙音軌)))+)')
FANSUB_NUMBER=re.compile(r'(?i).+?\s+-\s+(\d{1,3})(?:v\d)?\s+\[(?:BD(?:Rip)?\b|WEBRip\b|\d{3,4}(?:p\b|[x×]\d{3,4}\b))')
EP_VARIANT=re.compile(r'(?i)(?<![a-z0-9])(S\d{1,3})[ ._-]*EP(?=\d{1,4}(?![a-z0-9]))')
REPEATED_NUMBER=re.compile(r'(?i)(?<![a-z0-9])(S\d{1,3}E\d{1,4})\s+-\s+\1$')


def regional_title(title):
    """A PT edition suffix is evidence, not a generic word to strip."""
    if not isinstance(title,str):return None
    # GB is also a subtitle encoding marker, so only UK denotes this edition.
    m=re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9 '&:.-]{1,98}?)\s+(US|UK|AU|NZ|CA)",title)
    if not m or not re.search('[a-zA-Z]',m[1]):return None
    # Avoid treating THIS IS US and THE LAST OF US as editions of shorter works.
    if m[2]=='US' and re.search(r'(?i)\b(?:is|of|to|for|from|with|between|among|like|against|all)$',m[1]):return None
    return m[1],('GB' if m[2]=='UK' else m[2])


def region_matches(meta,region):
    countries=meta.get('origin_country')
    return isinstance(countries,list) and len(countries)==1 and countries[0]==region


def season_directory(value,outer):
    """A technical subfolder is transparent only below a dated work."""
    ordinary=SEASON_DIR.fullmatch(value)
    if ordinary:return ordinary
    variant=SEASON_VARIANT.fullmatch(value)
    if not variant:return None
    folder=DATED.fullmatch(outer)
    if not folder or '*' in outer or variant[2] and variant[2]!=folder[2]:return None
    return variant


def credit(label,dated):
    names=label.split('&')
    if all(titles.key(x) in CREDITS for x in names):return True
    if not dated:return False
    def known(name):
        return titles.key(name) in CREDITS or re.fullmatch(r'(?i)[\w-]{1,40}(?:字幕[组組]|subs?|[-_]raws?)',name)
    # A joint credit needs a recognizable group marker. Unknown bracketed
    # work names stay part of the title, including a lone acronym.
    return (any(known(x) for x in names) and
            all(known(x) or re.fullmatch(r'[A-Z][A-Z0-9_-]{1,20}',x) for x in names))


def clean(value,*,dated=False):
    value=EP_VARIANT.sub(r'\1E',value)
    value=re.sub(r'(?i)(S\d{1,3}E\d{1,4}\s*[-~至到]\s*)EP(?=\d)',r'\1E',value)
    value=REPEATED_NUMBER.sub(r'\1',value)
    m=re.match(r'^\[([^\]]{2,90})\]\s*(.+)$',value)
    if m and credit(m[1],dated):
        value=m[2]
        if dated and not re.search(r'第[一二三四五六七八九十\d]+季',value):
            value=re.sub(r'(?i)^\[(?:国漫|國漫|BDRip)\](?=\[[^\]]{2,100}\].*S\d{1,3}(?:E\d|\b))','',value)
    value=re.sub(r'(?i)^(.*[a-z])[ ._-]+Season[ ._-]+(S\d{1,3})[ ._-]+((?:19|20)\d{2})[ ._-]+(E\d{1,4})(?=$|[ ._-])',r'\1.\3.\2\4',value)
    return re.sub(r'(?i)\[HDrip\](?=\[S\d+E\d+\])',' ',value)


def evidence(parts,parsed):
    """Return a strict second check, never an unconditional folder override."""
    from .naming import title_evidence
    from .release_names import years
    season=parsed.get('season')
    if (len(parts)<3 or not season or not parsed.get('episode') or parsed.get('season_evidence')
            or parsed.get('media_id') or not parsed.get('file_evidence')):return None
    dated=any(DATED.fullmatch(part) for part in parts[-3:-1])
    filename=clean(parts[-1].rsplit('.',1)[0],dated=dated)
    explicit=EPISODE.search(filename)
    fansub=FANSUB_NUMBER.match(filename)
    if not explicit and not INDEX_TITLE.fullmatch(filename) and not fansub:return None
    if fansub and (int(fansub[1])!=parsed['episode'] or len(parts)<4
                   or not season_directory(parts[-2],parts[-3])):return None
    if explicit and tuple(map(int,explicit.groups()))!=(season,parsed['episode']):return None
    leaf=parsed['file_evidence']
    parent=clean(parts[-2],dated=dated)
    folder=DATED.fullmatch(parent)
    if not folder and len(parts)>=4:
        folder=DATED.fullmatch(parts[-3])
        if folder:
            marker=season_directory(parent,parts[-3])
            if marker:
                if int(marker[1])!=season:return None
            elif re.fullmatch(r'S\*{3,}',parent) and titles.key(folder[1])==titles.key(leaf):
                pass  # Redacted directory, explicit filename and dated root agree.
            elif not (re.search(r'(?i)(?<!\w)(?:Season[._ -]*|S)0*'+str(season)+r'(?!\d)',parent)
                      and titles.key(title_evidence(parent))==titles.key(leaf)):
                return None
    if folder:
        name,year=folder.groups()
        if '*' in name:return None
        file_dates=[m[0] for m in years(filename)]
        folder_dates=[m[0] for m in years(parent)]
        # A long-running season can be labelled with a later broadcast year.
        # Require the same dated foreign release twice and check its broadcast
        # against the actual episodes of the requested provider season below.
        if (explicit and len(parts)>=4 and len(file_dates)==1 and file_dates==folder_dates and file_dates[0]>year
                and DATED.fullmatch(parts[-3]) and titles.key(title_evidence(parent))==titles.key(leaf)
                and re.search(r'(?i)(?<!\w)(?:Season[._ -]*|S)0*'+str(season)+r'(?!\d)',parent)
                and re.search(r'[\u3400-\u9fff]',name) and re.fullmatch(r"[A-Za-z0-9 '.:-]+",leaf)):
            return {'name':name.strip(),'year':int(year),'broadcast_year':int(file_dates[0])}
        if any(date!=year for date in file_dates+folder_dates):return None
        return {'name':name.strip(),'year':int(year)}
    # Bilingual packs must repeat the complete foreign title in the dated
    # per-season directory AND the individual episode release.
    if not explicit or not parsed.get('year') or not re.search(r'(?i)(?<!\w)S0*'+str(season)+r'\b',parent):return None
    if re.match(r'^【[^】]+】',parent) and titles.key(parsed['title'])==titles.key(title_evidence(parent)):
        # The first-season marker can separate the two full translations.
        foreign=title_evidence(re.split(r'第[一1]季[ ._-]+',parent)[-1])
        if (season==1 and re.search(r'第[一1]季[ ._-]+',parent) and titles.key(foreign)==titles.key(leaf)
                and [m[0] for m in years(parent)]==[str(parsed['year'])]):
            return {'name':parsed['title'],'season_year':parsed['year']}
    label=re.sub(r'^〖[A-Za-z0-9_-]{2,24}〗','',parent)
    label=re.sub(r'^(?:火热|热门)?(?:韩剧|日剧|美剧|英剧|港剧|台剧|国产剧):\s*','',label)
    chunks=titles.parts(title_evidence(label))
    if len(chunks)!=2 or titles.key(chunks[1])!=titles.key(leaf):return None
    if not re.search(r'[\u3400-\u9fff]',chunks[0]) or not re.fullmatch(r"[A-Za-z0-9 '.:-]+",chunks[1]):return None
    if [m[0] for m in years(label)]!=[str(parsed['year'])]:return None
    return {'name':chunks[0],'season_year':parsed['year']}


def confirms(anchor,leaf,meta,identity):
    """A folder search alone cannot attest the episode's release name."""
    if meta.get('id') is not None and str(meta['id'])!=str(identity['media_id']):return False
    aliases=titles.names(meta)
    first=str(meta.get('first_air_date') or '')[:4]
    season=meta.get('_season') or {}
    if str(season.get('season_number'))!=str(identity['season']):return False
    if anchor.get('year') and first!=str(anchor['year']):return False
    if anchor.get('season_year') and str(season.get('air_date') or '')[:4]!=str(anchor['season_year']):return False
    if anchor.get('broadcast_year') and not any(
            str(episode.get('air_date') or '')[:4]==str(anchor['broadcast_year'])
            for episode in season.get('episodes',[])):return False
    if not titles.matches_names(anchor['name'],aliases,first):
        if not titles.compatible(anchor['name'],meta,identity):return False
    if not leaf or not titles.key(leaf):return False
    # If the provider associates the exact subtitle with a different season
    # of this show, an otherwise valid S01E01 is still unsafe to map.
    if identity.get('source')=='tmdb':
        credit_season=SEASON_LABELS.get((identity['media_id'],titles.key(leaf)))
        if credit_season and identity['season']!=credit_season:return False
    # Some packs label separate broadcasts of the same season as S02/03.
    # Date and episode existence alone cannot validate that ordering.
    if (identity.get('source')=='tmdb' and identity['media_id']==87093 and identity['season']>1):
        return False
    # A release may give both a localized title and the roman numeral
    # for season one. The latter must be a suffix on a second exact alias.
    chunks=leaf.split(' | ')
    if len(chunks)==2 and titles.key(chunks[0])==titles.key(anchor['name']) and identity['season']==1:
        if re.fullmatch(r'.{6,} I',chunks[1]) and titles.compatible(chunks[1][:-2],meta,identity):return True
    if titles.compatible(leaf,meta,identity):return True
    # Release labels are not search synonyms. Only accept the full label on
    # the independently resolved TMDB show with both a bilingual and a dated
    # season directory. Never drop arbitrary modifiers, numbers or sequels.
    if identity.get('source')!='tmdb' or str(meta.get('id'))!=str(identity['media_id']):return False
    return verified_label(identity,first,anchor,leaf,meta,pack=bool(anchor.get('season_year')))


# Regional release names absent from alternative_titles. Each variant is
# bound to a provider work, premiere, two titles, scope and directory style.
# They can only corroborate an independently unique search, never select IDs.
SEASON_LABELS={(66875,'nonnonbiyorirepeat'):2,(66875,'nonnonbiyorinonstop'):3,
               (64710,'noragamiaragoto'):2,(52891,'yuruyurisanhai'):3}
RELEASE_LABELS={
    1412:('2012','绿箭侠','Arrow','Green Arrow',range(1,9),True),
    83639:('2018','禁忌女孩','Girl from Nowhere','Girl From Nowhere 2',(2,),True),
    65294:('2017','雷蒙·斯尼奇的不幸历险','A Series of Unfortunate Events','A Series of Unfortunate Event',(2,3),True),
    118299:('2021','喜羊羊与灰太狼之筐出胜利','Dunk for Victories','Pleasant Goat and Big Big Wolf Dunk For Victories',(1,),False),
    85672:('1999','西游记','Journey to the West: Legends of the Monkey King','Journey to the West',(1,),False),
    52891:('2011','摇曳百合','Yuru Yuri','Yuru Yuri San Hai!',(3,),False),
}


def verified_label(identity,first,anchor,leaf,meta,*,pack):
    record=RELEASE_LABELS.get(identity['media_id'])
    if not record:return False
    year,local,canonical,label,seasons,bilingual=record
    key=titles.key
    return (bilingual==pack and year==first and identity['season'] in seasons
            and key(anchor['name'])==key(local) and key(leaf)==key(label)
            and key(canonical) in {key(n) for n in titles.names(meta)})
