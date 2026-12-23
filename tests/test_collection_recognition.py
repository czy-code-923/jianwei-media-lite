import pytest

from orchestrator import catalog,media,metadata_policy,naming,title_identity


@pytest.mark.parametrize('folder,name,titles,year,episode',[
    ('网飞中外剧集75部(NF web) 中文字幕  2.9T','Twinkle Twinkle Lucky Star NF WEB-DL 1080p.mkv',
     ['Twinkle Twinkle Lucky Star'],None,None),
    ('奈飞 网飞源 NF web 电影','黄飞鸿之王者之风【DIY国语 简体中字】Once.Upon.a.Time.in.China.IV.1993.1080p.mkv',
     ['黄飞鸿之王者之风','Once Upon a Time in China IV'],1993,None),
    ('奈飞 网飞源 NF web 电影','Qin.Empire.II.2013.E21.NF.WEB-DL.1080p.mkv',['Qin Empire II'],2013,21),
    ('网飞中外剧集75部(NF web)','映画『覚悟はいいかそこの女子。』.2018.1080p.mkv',['覚悟はいいかそこの女子。'],2018,None),
    ('奈飞 网飞源 NF web 电影','永生守卫(特效中英双字幕).The.Old.Guard.2020.1080p.mkv',['永生守卫','The Old Guard'],2020,None),
    ('奈飞 网飞源 NF web 电影','侍神令（网飞版）The.Yin.Yang.Master.2021.1080p.NF.WEB-DL.mkv',
     ['侍神令','The Yin Yang Master'],2021,None),
    ('奈飞 网飞源 NF web 电影','黄飞鸿之五：龙城歼霸 *Netflix尝鲜版，CC即将发行蓝光* [粤国双语] [DIY LD国语] [简繁字幕] Once Upon a Time in China V 1994 NF WEB-DL 1080p.mkv',
     ['黄飞鸿之五:龙城歼霸','Once Upon a Time in China V'],1994,None),
    ('奈飞 网飞源 NF web 电影','碟中谍8：最终清算[精调轴][粤语音轨+简体字幕][4特效字幕].Mission.Impossible.The.Final.Reckoning.2025.2160p.mkv',
     ['碟中谍8:最终清算','Mission Impossible The Final Reckoning'],2025,None),
])
def test_collection_label_and_release_notes_are_not_title_evidence(folder,name,titles,year,episode):
    path=f'/115-nz/Netflix 资源合集【21.91T】/{folder}/{name}'
    parsed=naming.parse(path)
    assert title_identity.parts(parsed['title_evidence'])==titles
    assert title_identity.parts(parsed['file_evidence'])==titles
    assert (parsed['year'],parsed['episode'])==(year,episode)


def test_language_variants_require_all_title_parts():
    assert title_identity.matches_names('终极对弈 승부',['终极对弈','승부'])
    assert title_identity.matches_names('极寒潜袭 Кракен',['极寒潜袭','Кракен'])
    assert not title_identity.matches_names('极寒潜袭 Мороз',['极寒潜袭','Кракен'])
    assert not title_identity.matches_names('我们能成英雄 We Are Heroes',['我们能成英雄','We Can Be Heroes'])
    assert not naming.collection_folder('网飞之夜')
    assert naming.parse('/drive/Alien NF.mkv')['title']=='Alien NF'


def test_auxiliary_resolution_tries_the_next_provider_after_unrelated_first_hit(monkeypatch):
    from orchestrator import db,providers

    class Provider:
        def __init__(self,_account):pass
        def metadata(self,identity):return {'title':'原名','_aliases':['Local Title'],'first_air_date':'2025-01-12'}

    monkeypatch.setattr(db,'connectors',lambda *args:[{'kind':'bangumi' if args else 'tmdb'},{'kind':'tvdb'}])
    monkeypatch.setattr(metadata_policy,'order',lambda:['tmdb','tvdb'])
    monkeypatch.setitem(providers.REGISTRY,'bangumi',Provider)
    seen=[]

    def search(query,kind,source):
        seen.append(source)
        return {'items':[{'id':15,'name':'Unrelated Work','first_air_date':'2025-01-12'}] if source=='tmdb' else [
            {'id':42,'name':'Local Title','first_air_date':'2025-01-12'},{'id':78,'name':'Local Title','first_air_date':'2015-01-12'}]}

    monkeypatch.setattr(catalog,'search',search)
    selected=catalog.resolve_aux('bangumi',12,'tv')
    assert seen==['tmdb','tvdb']
    assert [(x['source'],x['id'],x['metadata_links']) for x in selected['items']]==[('tvdb',42,{'bangumi':'12'})]
    seen.clear()
    assert catalog.resolve_aux('bangumi',12,'tv',canonical_source='tmdb')['items']==[]
    assert set(seen)=={'tmdb'}


@pytest.mark.parametrize('ambiguous',[False,True])
def test_year_filtered_english_search_keeps_exact_match_and_tie_guard(monkeypatch,ambiguous):
    monkeypatch.setattr(catalog,'available',lambda:[{'id':'tmdb','configured':True}])
    monkeypatch.setattr(metadata_policy,'order',lambda:['tmdb'])
    monkeypatch.setattr(media,'metadata',lambda *_:{'_title':'Different Movie'})
    monkeypatch.setattr(title_identity,'alternative_aliases',lambda *_:None)
    calls=[]

    def search(query,kind,source,**kwargs):
        calls.append((query,kind,source,kwargs))
        if not kwargs:return {'items':[{'id':8,'title':'Dragon Gate','release_date':'2010-09-01'}]}
        works=[{'id':31,'title':'Dragon Fight','release_date':'1989-09-01'}]
        if ambiguous:works.append({'id':32,'title':'Dragon Fight','release_date':'1989-02-01'})
        return {'items':works}

    monkeypatch.setattr(catalog,'search',search)
    result,reason=metadata_policy.match({'title':'Dragon Fight','media_type':'movie','year':1989})
    assert calls==[('Dragon Fight','movie','tmdb',{}),('Dragon Fight','movie','tmdb',{'language':'en-US','year':1989})]
    assert (result is None and '同名多部' in reason) if ambiguous else result=={'source':'tmdb','media_id':31}
