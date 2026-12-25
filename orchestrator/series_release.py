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


def clean(value):
    m=re.match(r'^\[([^\]]{2,90})\]\s*(.+)$',value)
    if m and all(titles.key(x) in CREDITS for x in m[1].split('&')):
        value=m[2]
    value=re.sub(r'(?i)^(.*[a-z])[ ._-]+Season[ ._-]+(S\d{1,3})[ ._-]+((?:19|20)\d{2})[ ._-]+(E\d{1,4})(?=$|[ ._-])',r'\1.\3.\2\4',value)
    return re.sub(r'(?i)\[HDrip\](?=\[S\d+E\d+\])',' ',value)


def evidence(parts,parsed):
    """Return a strict second check, never an unconditional folder override."""
    from .naming import title_evidence
    from .release_names import years
    season=parsed.get('season')
    if (len(parts)<3 or not season or not parsed.get('episode') or parsed.get('season_evidence')
            or parsed.get('media_id') or not parsed.get('file_evidence')):return None
    filename=clean(parts[-1].rsplit('.',1)[0])
    explicit=EPISODE.search(filename)
    if not explicit and not INDEX_TITLE.fullmatch(filename):return None
    if explicit and tuple(map(int,explicit.groups()))!=(season,parsed['episode']):return None
    leaf=parsed['file_evidence']
    parent=clean(parts[-2])
    folder=DATED.fullmatch(parent)
    if not folder and len(parts)>=4:
        folder=DATED.fullmatch(parts[-3])
        if folder:
            marker=SEASON_DIR.fullmatch(parent)
            if marker:
                if int(marker[1])!=season:return None
            elif re.fullmatch(r'S\*{3,}',parent) and titles.key(folder[1])==titles.key(leaf):
                pass  # Redacted directory, explicit filename and dated root agree.
            elif not (re.search(r'(?i)(?<!\w)(?:Season[._ -]*|S)0*'+str(season)+r'(?!\d)',parent)
                      and titles.key(title_evidence(parent))==titles.key(leaf)):
                return None
    if folder:
        name,year=folder.groups()
        if any(m[0]!=year for m in years(filename)):return None
        if any(m[0]!=year for m in years(parent)):return None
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
    chunks=titles.parts(title_evidence(label))
    if len(chunks)!=2 or titles.key(chunks[1])!=titles.key(leaf):return None
    if not re.search(r'[\u3400-\u9fff]',chunks[0]) or not re.fullmatch(r"[A-Za-z0-9 '.:-]+",chunks[1]):return None
    if [m[0] for m in years(label)]!=[str(parsed['year'])]:return None
    return {'name':chunks[0],'season_year':parsed['year']}


def confirms(anchor,leaf,meta,identity):
    """A folder search alone cannot attest the episode's release name."""
    aliases=titles.names(meta)
    first=str(meta.get('first_air_date') or '')[:4]
    season=meta.get('_season') or {}
    if str(season.get('season_number'))!=str(identity['season']):return False
    if anchor.get('year') and first!=str(anchor['year']):return False
    if anchor.get('season_year') and str(season.get('air_date') or '')[:4]!=str(anchor['season_year']):return False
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
