import uuid,time
import pytest
from psycopg.types.json import Jsonb
from orchestrator import db,media,recognition,metadata_policy,automation,title_identity as titles
from test_workflow import isolated
from test_automation import resource,row
from test_sources_and_retention import source


@pytest.mark.parametrize('value,aliases,year',[
 ('抓娃娃 Successor',['抓娃娃','Successor'],2024),
 ('抓娃娃.Successor.2024.2160p.WEB-DL.H265.HQ.DV.DDP5.1',['抓娃娃','Successor'],2024),
 ('[抓娃娃][Successor][2024][4K]',['抓娃娃','Successor'],2024),
 ('头脑特工队2 Inside Out 2',['头脑特工队2','Inside Out 2'],2024),
 ('Successor 抓娃娃',['抓娃娃','Successor'],2024),
 ('Deadpool and Wolverine',['Deadpool & Wolverine'],2024),
 ('神鬼对决 Troll Factory',['神鬼對決','Troll Factory'],2024),
 ('18×2 Beyond Youthful Days',['18x2 Beyond Youthful Days'],2024),
 ('Kalki 2898 AD Hindi',['Kalki 2898-AD'],2024),
 ('2024 最后一场战斗',['最后一场战斗'],2024),
 ('2001 A Space Odyssey',['2001: A Space Odyssey'],1968),
 ('1917',['1917'],2019),
 ('모가디슈 Escape from Mogadishu',['모가디슈','Escape from Mogadishu'],2021),
 ('劇場版 鬼滅の刃 Demon Slayer',['劇場版 鬼滅の刃','Demon Slayer'],2020),
 ('八号出口 Exit 8',['8号出口','Exit 8'],2025),
 ('पटना शुक्ला',['पटना शुक्ला'],2024)])
def test_verified_multilingual_alias_equivalence(value,aliases,year):
 assert titles.matches_names(value,aliases,year)


@pytest.mark.parametrize('value,aliases',[
 ('抓娃娃 Avatar',['抓娃娃','Successor']),('头脑特工队 Inside Out 2',['头脑特工队','Inside Out']),
 ('Aliens',['Alien']),('仙逆传',['仙逆']),('Johnny English',['Johnny']),
 ('The Other Film',['Film']),('2023 最后一场战斗',['最后一场战斗']),
 ('八号出口 Exit 9',['8号出口','Exit 8']),('九号出口',['8号出口'])])
def test_real_conflicts_sequels_and_substrings_stay_blocked(value,aliases):
 assert not titles.matches_names(value,aliases,2024)


def test_real_reported_name_passes_without_fetching_another_provider(monkeypatch):
 rid=resource('/drive/抓娃娃/抓娃娃.Successor.2024.2160p.WEB-DL.H265.HQ.DV.DDP5.1.mkv')
 monkeypatch.setattr(metadata_policy,'match',lambda *a:({'source':'tmdb','media_id':1299537},''))
 monkeypatch.setattr(media,'metadata',lambda *a:{'id':1299537,'_title':'抓娃娃','title':'抓娃娃','_aliases':['Successor'],'release_date':'2024-07-13'})
 monkeypatch.setattr(titles,'alternative_aliases',lambda *a:pytest.fail('known bilingual aliases need no extra requests'))
 result=recognition.identify(row(rid))
 assert result['state']=='matched' and result['identity']['media_id']==1299537


def test_wrong_english_component_is_not_excused_by_matching_chinese(monkeypatch):
 rid=resource('/drive/抓娃娃/抓娃娃.Avatar.2024.2160p.mkv')
 monkeypatch.setattr(metadata_policy,'match',lambda *a:({'source':'tmdb','media_id':1299537},''))
 monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'抓娃娃','_aliases':['Successor'],'release_date':'2024-07-13','_recognition_aliases_checked_at':int(time.time()),'_recognition_aliases_version':2})
 assert recognition.identify(row(rid))['state']=='manual'

@pytest.mark.parametrize('english,state',[('Successor','matched'),('Avatar','manual')])
def test_tracker_bracketed_secondary_title_remains_identity_evidence(english,state,monkeypatch):
 rid=resource(f'/drive/抓娃娃/[M-Team][抓娃娃][{english}].2024.2160p.mkv')
 monkeypatch.setattr(metadata_policy,'match',lambda *a:({'source':'tmdb','media_id':1299537},''))
 monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'抓娃娃','_aliases':['Successor'],'release_date':'2024-07-13'})
 monkeypatch.setattr(titles,'alternative_aliases',lambda *a:None)
 assert recognition.identify(row(rid))['state']==state


def test_bilingual_search_enriches_only_exact_anchors_in_long_provider_results(monkeypatch):
 seen=[]
 def metadata(ident,*args):
  seen.append(ident['media_id'])
  return {'_title':'抓娃娃','_aliases':['Successor']}
 monkeypatch.setattr(media,'metadata',metadata)
 results=[{'id':n,'title':f'其他影片 {n}'} for n in range(10)]
 fixture={'id':1299537,'title':'抓娃娃','release_date':'2024-07-13'}
 assert metadata_policy.exact([*results,fixture],{'title':'抓娃娃 | Successor','media_type':'movie'},'tmdb')==[fixture]
 assert seen==[1299537]


def test_sample_file_skips_without_matching_or_scraping(monkeypatch):
 rid=resource('/drive/Film/Sample.mkv')
 monkeypatch.setattr(media,'metadata',lambda *a:pytest.fail('sample must not scrape'))
 assert recognition.identify(row(rid))['state']=='skipped' and not row(rid)['identity']


def test_conflicting_folder_does_not_override_exact_title_and_season_in_file(monkeypatch):
 rid=resource('/drive/不相干的目录/Season 02/Black.Mirror.2011.S01E03.mkv');seen=[]
 def match(parsed,*_):
  seen.append((parsed['title'],parsed['season'],parsed['episode']))
  return {'source':'tmdb','media_id':42009},''
 monkeypatch.setattr(metadata_policy,'match',match)
 monkeypatch.setattr(media,'metadata',lambda *_:{'_title':'黑镜','_aliases':['Black Mirror'],
     'first_air_date':'2011-12-04','_season':{'season_number':1,'episodes':[{'episode_number':3}]}})
 result=recognition.identify(row(rid))
 assert seen==[('Black Mirror',1,3)]
 assert result['state']=='matched' and result['identity']['episode']==3 and result['identity']['season']==1


def test_release_technical_labels_do_not_become_title_aliases():
 from orchestrator import naming
 result=naming.file_evidence('/drive/封神第二部：战火西岐 [85.83GB][UHD原盘][Creation of the Gods II Demon Force].iso')
 assert result['title']=='封神第二部:战火西岐'
 assert 'Creation of the Gods II Demon Force' in result['file_evidence']
 assert '85' not in result['file_evidence'] and '原盘' not in result['file_evidence']


def test_bilingual_without_parent_searches_using_bounded_component_queries(monkeypatch):
 source('tmdb');queries=[]
 def search(query,*a):
  queries.append(query);return {'items':[{'id':1299537,'title':'抓娃娃','release_date':'2024-07-13'}]}
 monkeypatch.setattr(metadata_policy.catalog,'search',search)
 monkeypatch.setattr(media,'metadata',lambda *a:{'_title':'抓娃娃','_aliases':['Successor']})
 ident,_=metadata_policy.match({'title':'抓娃娃 Successor','media_type':'movie','year':2024})
 assert ident['media_id']==1299537 and queries==['抓娃娃']


def test_numbered_cn_title_finds_regional_spelling(monkeypatch):
 source('tmdb')
 assert '8号出口' in titles.queries('八号出口 Exit 8')
 seen=[]
 def search(query,*_):
  seen.append(query)
  return {'items':[{'id':80,'title':'8号出口','original_title':'Exit 8','release_date':'2025-08-29'}] if query=='8号出口' else []}
 monkeypatch.setattr(metadata_policy.catalog,'search',search)
 assert metadata_policy.match({'title':'八号出口 Exit 8','file_title':'Exit 8','media_type':'movie','year':2025})[0]['media_id']==80
 assert '8号出口' in seen


def test_animation_category_distinguishes_exact_same_title_adaptations():
 candidates=[{'id':1,'name':'租借女友','genre_ids':[16,35]}, {'id':2,'name':'租借女友','genre_ids':[18,35]}]
 parsed={'title':'租借女友','media_type':'tv','season':1}
 assert metadata_policy.exact(candidates,parsed,'tmdb')==candidates
 assert metadata_policy.exact(candidates,parsed|{'category':'japanese_animation'},'tmdb')==candidates[:1]
 candidates[1]['genre_ids'].append(16)
 assert metadata_policy.exact(candidates,parsed|{'category':'japanese_animation'},'tmdb')==candidates


@pytest.mark.parametrize('untyped_seasons,resolved',[( [5],True),([1],False),([],False)])
def test_incomplete_same_title_record_does_not_override_explicit_animated_season(monkeypatch,untyped_seasons,resolved):
 candidates=[{'id':96316,'name':'租借女友','genre_ids':[16,35]},
             {'id':201910,'name':'租借女友','genre_ids':[18,35]},
             {'id':320068,'name':'租借女友','genre_ids':[]}]
 def detail(identity,*_):
  assert identity['media_id']==320068
  return {'seasons':[{'season_number':s} for s in untyped_seasons],'genres':[]}
 monkeypatch.setattr(media,'search_metadata',detail)
 parsed={'title':'租借女友','media_type':'tv','season':1,'episode':10,'category':'japanese_animation'}
 assert metadata_policy.exact(candidates,parsed,'tmdb')==(candidates[:1] if resolved else candidates)


def test_alternative_alias_request_is_bounded_and_cached(monkeypatch):
 source('tmdb');calls=[]
 monkeypatch.setattr(media.TMDB,'__init__',lambda self,*a:None)
 def get(self,path,**params):
  calls.append((path,params))
  return {'alternative_titles':{'titles':[{'title':'Mu Zhong Wu Ren'}]},'translations':{'translations':[{'data':{'title':'目中無人'}}]}}
 monkeypatch.setattr(media.TMDB,'get',get)
 meta={'_title':'目中无人','_aliases':['Eye for an Eye'],'release_date':'2022-09-10'}
 identity={'source':'tmdb','media_id':983311,'media_type':'movie'}
 assert titles.compatible('Mu Zhong Wu Ren',meta,identity)
 assert titles.compatible('Other alias',meta,identity) is False
 assert calls==[('movie/983311',{'append_to_response':'alternative_titles,translations'})]


def test_manual_notice_is_once_per_unchanged_resource_and_reason():
 rid=resource('/drive/ambiguous.mkv');r=row(rid)
 assert titles.notice(r,'真实冲突') and not titles.notice(r,'真实冲突')
 with db.tx() as c:c.execute('UPDATE resources SET path=%s WHERE id=%s',('/drive/moved.mkv',rid))
 assert titles.notice(row(rid),'真实冲突')
 with db.tx() as c:assert c.execute("SELECT count(*) AS n FROM audit WHERE category='recognition_manual'").fetchone()['n']==2


def test_localized_provider_titles_can_resolve_regional_translation(monkeypatch):
 source('tmdb');calls=[]
 monkeypatch.setattr(media.TMDB,'__init__',lambda self,*a:None)
 def get(self,path,**params):
  calls.append((path,params))
  return {'alternative_titles':{'titles':[]},'translations':{'translations':[{'iso_639_1':'zh','iso_3166_1':'TW','data':{'title':'神鬼對決'}}]}}
 monkeypatch.setattr(media.TMDB,'get',get)
 meta={'_title':'网军部队','_aliases':['Troll Factory'],'release_date':'2024-03-27'}
 identity={'source':'tmdb','media_id':1007127,'media_type':'movie'}
 assert titles.compatible('神鬼对决 Troll Factory',meta,identity)
 assert not titles.compatible('神鬼对决 Avatar',meta,identity)
 assert len(calls)==1


