"""Narrow, independently verifiable release orders, never a fuzzy search fallback."""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
import unicodedata

from . import title_identity as titles


@dataclass(frozen=True)
class Order:
    provider_id: int
    canonical: str
    premiere: int
    season: int
    count: int
    episode: int
    start: int = 1
    source: str = 'tmdb'
    season_name: str = ''
    animation: bool = True
    episode_title: str = ''
    witness: str = ''

    def corroborated(self,resource):
        if not self.witness:return True
        from . import db
        sibling=str(PurePosixPath(resource['path']).with_name(self.witness))
        with db.tx() as conn:
            return bool(conn.execute("""SELECT 1 FROM resources WHERE connector_id=%s AND path COLLATE "C"=%s
                AND available AND retired_at IS NULL AND missing_since IS NULL AND size>0
                AND NOT labels ?| array['invalid_media','content_changed','library_detached'] LIMIT 1""",
                (resource.get('connector_id'),sibling)).fetchone())


    def identity(self):
        return dict(media_type='tv',media_id=self.provider_id,source=self.source,
                    season=self.season,year=self.premiere)

    def confirms(self,meta):
        if (str(meta.get('id'))!=str(self.provider_id)
                or str(meta.get('first_air_date',''))[:4]!=str(self.premiere)
                or titles.key(self.canonical) not in {titles.key(meta.get(k,'')) for k in ('title','name','original_name')}
                or meta.get('_provider',self.source)!=self.source):
            return False
        if self.animation and self.source=='tmdb' and not any(g.get('id')==16 for g in meta.get('genres',[])):
            return False
        data=meta.get('_season') or {}
        if str(data.get('season_number'))!=str(self.season):return False
        if self.season_name and titles.key(data.get('name',''))!=titles.key(self.season_name):return False
        numbers=[e.get('episode_number') for e in data.get('episodes',[])
                 if e.get('season_number',self.season)==self.season]
        if len(numbers)!=len(data.get('episodes',[])) or not all(type(n) is int for n in numbers):return False
        if self.episode_title and not any(
                ep.get('episode_number')==self.episode and titles.key(ep.get('name',''))==titles.key(self.episode_title)
                for ep in data['episodes']):return False
        return (sorted(numbers)==list(range(self.start,self.start+self.count))
                and self.episode in numbers)


# Local release aliases are constrained by a dated series, an independent
# filename, the provider work, the exact season and its complete numbering.
LABELS={
    ('一念永恒',2020,'A Wil Eternal'):(107371,'一念永恒',{1:200}),
    ('神奇阿呦',2013,'Amazing Ayo'):(136075,'神奇阿呦',{1:52,2:52}),
    ('三国演义',2009,'The Story of Three Kingdoms'):(81191,'三国演义',{1:52}),
    ('Q版三国之刘关张',2003,'Q Ban San Guo'):(158759,'Q版三国',{1:39}),
    ('冰海战记',2019,'Vindland Saga'):(88803,'冰海战记',{1:24,2:24}),
    ('DT战士',1998,'DT战士 DT Eightron'):(45151,'DT战士',{1:26}),
}
VOLUMES={
    1:('虹猫蓝兔七侠传',2006,1,108,'虹猫蓝兔七侠传'),
    2:('虹猫仗剑走天涯',2008,3,108,'虹猫仗剑走天涯'),
    3:('虹猫蓝兔光明剑',2009,4,79,'虹猫蓝兔光明剑'),
    4:('虹猫蓝兔勇者归来',2010,5,52,'虹猫蓝兔勇者归来'),
    5:('虹猫蓝兔阿木星',2007,2,30,'虹猫蓝兔阿木星（外传）'),
}
BARE={
    ('乱马',1989,1):(57706,'乱马½',161,1),
    ('数码宝贝03:驯兽师',2001,1):(9302,'数码宝贝：驯兽师之王',51,1),
    ('数码宝贝05:拯救者',2006,1):(39980,'数码宝贝：拯救者',48,1),
    ('火影忍者',2002,2):(46260,'火影忍者',52,53),
    ('火影忍者',2002,3):(46260,'火影忍者',54,105),
}
SEASON=re.compile(r'(?i)(?:Season\s*|S)0*(\d+)(?:\s+\((\d{4})\))?')
PAIR=re.compile(r'(?i)(?<![a-z0-9])S(\d{1,3})[ ._-]*E(\d{1,4})(?![a-z0-9])')


def new_evidence(path, p):
    if not isinstance(p, dict) or p.get('media_id') or titles.sample(path):
        return None
    from . import pokemon_release, release_aliases
    if pokemon_release.edition(path):
        return pokemon_release.candidate(path, p)
    return release_aliases.candidate(path, p)


def candidate(path,p):
    added = new_evidence(path, p)
    if added:
        return added
    # The volume itself is titled II. Its local S01 label is inside that
    # volume; the provider indexes it as season two of the original title.
    if (p.get('manual_reason')=='文件夹与文件名的季数冲突，需手动指定' and not p.get('media_id')
            and PurePosixPath(path).parent.name.startswith('刀剑神域第二季.Sword.Art.Online.II.S01.')
            and not titles.sample(path)):
        entry=re.fullmatch(r'Sword\.Art\.Online\.II\.S01E([0-9]{2})\.(?:720|1080|2160)p(?:\.[a-zA-Z0-9.-]+)?',PurePosixPath(path).stem)
        if entry and 1<=int(entry[1])<=24 and len(PAIR.findall(path.split('/')[-1]))==1:
            return Order(45782,'刀剑神域',2012,2,24,int(entry[1]),season_name='刀剑神域 Ⅱ')
        return None
    if (p.get('media_type')!='tv' or p.get('manual_reason') or p.get('media_id') or p.get('season_evidence')
            or p.get('season',0) in (None,0) or titles.sample(path)):
        return None
    s,e=p['season'],p.get('episode')
    parts=PurePosixPath(unicodedata.normalize('NFKC',path)).parts
    if len(parts)<3:return None
    folder,sub,file=parts[-3:]
    stem=PurePosixPath(file).stem
    root=re.fullmatch(r'(.+?)\s*\(((?:19|20)\d{2})\)',folder)
    name,year=(root[1],int(root[2])) if root else ('',0)
    leaf=p.get('file_evidence') or ''
    if (name,year)==('不死者之王',2015) and s in (1,2,3) and sub==f'Season {s}':
        volume={1:'',2:' II',3:' III'}[s]
        entry=re.fullmatch(r'\[ReinForce\] Overlord'+volume+r' ([0-9]{2}) \(BDRip 1920x1080 x264 FLAC\)',stem)
        if entry and 1<=int(entry[1])<=13 and e in (None,int(entry[1])):
            return Order(64196,name,year,s,13,int(entry[1]))
    if type(e) is not int or e<1:return None
    if (name,year,s)==('哪吒传奇',2003,1) and sub=='S01' and re.fullmatch(
            r'哪吒传奇\(动画版\)\.2003\.Ep0*'+str(e)+r'\.DVDRip\..+',stem,re.I) and e<=52:
        return Order(68506,name,year,1,52,e)
    pairs=PAIR.findall(stem)
    if len(pairs)!=1 or tuple(map(int,pairs[0]))!=(s,e):return None
    if name and p.get('year') not in (None,year) and name!='虹猫蓝兔武侠系列':return None
    bare=BARE.get((name,year,s))
    if bare and not leaf and PAIR.fullmatch(stem):
        sd=SEASON.fullmatch(sub)
        if sd and int(sd[1])==s and (not sd[2] or int(sd[2])==year):
            mid,canonical,count,start=bare
            if e<=count:return Order(mid,canonical,year,s,count,start+e-1,start)
    if (name,year,s)==('七龙珠',1986,1) and leaf=='七龙珠' and sub in ('Season 1.国语','Season 1.日语'):
        # The two language tracks use absolute numbering. Keep the provider
        # and series already used by their first 13 episodes.
        for season,count in enumerate((13,15,40,33,31,21),1):
            if e<=count:return Order(76666,'七龙珠',1986,season,count,e,source='tvdb')
            e-=count
        return None
    if (s==1 and e<=24 and leaf=='Sword Art Online II'
            and sub.startswith('刀剑神域第二季.Sword.Art.Online.II.S01.')
            and stem.startswith('Sword.Art.Online.II.S01E')):
        return Order(45782,'刀剑神域',2012,2,24,e,season_name='刀剑神域 Ⅱ')
    if (name,year,s,sub,leaf)==('寒蝉鸣泣之时',2006,2,'S02','寒蝉鸣泣之时 解') and e<=24:
        return Order(25760,name,year,s,24,e,season_name='寒蝉鸣泣之时·解')
    if ((name,year,s,sub)==('拳愿阿修罗',2019,1,'S01.喵萌奶茶屋') and e<=24
            and re.fullmatch(r'S01E[0-9]{2} \[Nekomoe kissaten\] Kengan Ashura \[BDRip [^]]+\]',stem)):
        return Order(90660,name,year,1,24,e)
    if (name,year)==('红白黑黄',2013) and s in (6,7,8,9):
        count={6:13,7:13,8:14,9:10}[s]
        if e<=count and ((sub.startswith(f'[AJZ][RWBY_Volume_{s}][S{s:02}]') and
                          stem.startswith(f'[AJZ][RWBY_Volume_{s}][S{s:02}E{e:02}]')) or
                         (sub.startswith(f'[AJZ&TD-RAWS] RWBY Volume S{s:02} ') and
                          stem.startswith(f'[AJZ&TD-RAWS] RWBY Volume {s} - S{s:02}E{e:02} '))):
            return Order(50137,'四色战记',year,s,count,e)
    if name=='虹猫蓝兔武侠系列' and year==2006 and s in VOLUMES and leaf=='The Story of HongMao and LanTu':
        label,date,num,count,season_name=VOLUMES[s]
        prefix=f'S{s:02d}.{label}'
        tail=f'The.Story.of.HongMao.and.LanTu.Complete.S{s:02d}.{date}.'
        if (sub.startswith((prefix+'.'+tail,prefix+tail)) and p.get('year')==date
                and f'.{date}.' in file and e<=count):
            return Order(103270,name,year,num,count,e,season_name=season_name)
    if (folder,sub,s,leaf)==('数码宝贝02','Season 1',1,'数码宝贝2') and e<=50:
        return Order(31654,'数码宝贝',1999,2,50,e,season_name='数码宝贝大冒险02')
    rule=LABELS.get((name,year,leaf))
    if rule:
        mid,canonical,seasons=rule
        corroborated=(p.get('series_anchor') or {}).get('name')==name
        if name=='冰海战记':corroborated=sub.startswith(f'冰海战记.Vindland.Saga.S{s:02d}.')
        if name=='DT战士':corroborated='[DT战士][DTエイトロン][DT Eightron][1998]' in sub and sub.endswith(' S01')
        if corroborated and e<=seasons.get(s,0):return Order(mid,canonical,year,s,seasons[s],e)
    if name=='棒球英豪' and year==1985 and s in (2,3,4) and sub==f'Season {s}' and leaf==name:
        title=re.fullmatch(r'棒球英豪 - S0*'+str(s)+r'E0*'+str(e)+r' - (.{4,})',stem)
        offset={2:27,3:56,4:79}[s]
        if title and e<={2:29,3:23,4:22}[s]:
            return Order(22104,name,1985,1,101,e+offset,episode_title=title[1])
    if name=='生命树' and year==2026 and s==1 and e<=40 and sub=='Season 1' and leaf==name:
        # Two matching titles premiered in this year. A same-release episode
        # 40 in this exact directory excludes the eight-episode documentary.
        if re.fullmatch(r'生命树 - S01E0*'+str(e)+r' - 第 0*'+str(e)+r' 集\.mkv',file):
            return Order(282558,name,year,1,40,e,animation=False,witness='生命树 - S01E40 - 第 40 集.mkv')
    if (s in (4,5) and leaf=='Fights Break Sphere'
            and sub.startswith(f'Fights.Break.Sphere.S{s:02d}.')
            and file.startswith(f'Fights.Break.Sphere.S{s:02d}E')
            and any(re.match(r'^动漫(?:$|[ ._-])',label) for label in parts[:-3])
            and re.fullmatch(r'斗[*]{3,}',folder) and e<={4:24,5:219}[s]):
        # The live-action namesake has no such season. A masked root alone
        # cannot select either title. Require the animated catalog and dates.
        return Order(79481,'斗破苍穹',2017,s,{4:24,5:219}[s],e)
    if s==1 and p.get('year') in (1994,1997):
        edition=p['year']
        if (sub.startswith((f'请回答.Reply.{edition}.S01.',f'请回答{edition}(全'))
                and re.match(rf'^(?:请回答{edition}\.)?Reply[. ]{edition}[. ]S01E',file,re.I)):
            mid,premiere,count={1994:(58761,2013,21),1997:(46553,2012,16)}[edition]
            if e<=count:return Order(mid,f'请回答{edition}',premiere,1,count,e,animation=False)
    if (s==1 and leaf=='Teletubbies' and sub.startswith('Teletubbies.2022.S01.')
            and file.startswith('Teletubbies.2022.S01E') and e<=26):
        return Order(211069,'天线宝宝：梦想再出发',2022,1,26,e)
    return None
