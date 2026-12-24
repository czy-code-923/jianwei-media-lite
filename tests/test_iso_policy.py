from pathlib import Path
import uuid

import pytest

from orchestrator import artwork, config, db, disc_policy, emby_streams, resource_delete
from orchestrator.adapters import CloudObjectMissing, UpstreamError
from test_sources_and_retention import source
from test_workflow import isolated


def add_file(account, path, item, version, *, available=True, labels='{}'):
    resource=uuid.uuid4()
    with db.tx() as conn:
        conn.execute("""INSERT INTO resources(id,connector_id,path,asset_key,size,emby_item_id,emby_source_id,
            provider_file_id,provider_hash,verified_at,available,labels)
            VALUES(%s,%s,%s,'movie',100,%s,%s,'12345',%s,now(),%s,%s::jsonb)""",
            (resource,account,path,item,version,'a'*40,available,labels))
    return resource


def test_stale_version_is_filtered_without_hiding_an_otherwise_playable_item(isolated):
    connector=source('openlist')
    add_file(connector,'/drive/deleted.mkv','81','removed',available=False)
    add_file(connector,'/drive/replacement.mkv','81','kept')
    add_file(connector,'/drive/dead.mkv','82','alone',available=False)
    add_file(connector,'/drive/restored.mkv','83','same')
    add_file(connector,'/drive/offline.mkv','83','same',available=False)
    reply={'Items':[{'Id':'81','MediaSources':[{'Id':'removed'},{'Id':'kept'}],'MediaSourceCount':2},
                    {'Id':'82'}, {'Id':'83','MediaSources':[{'Id':'same'}]}, {'Id':'local'}], 'TotalRecordCount':4}
    updated=emby_streams.remove_unavailable(reply)
    assert [row['Id'] for row in updated['Items']]==['81','83','local']
    assert updated['Items'][0]['MediaSources']==[{'Id':'kept'}] and updated['Items'][0]['MediaSourceCount']==1
    assert updated['TotalRecordCount']==3
    assert emby_streams.remove_unavailable({'MediaSources':[{'Id':'alone'}]},'82') is None


def test_iso_policy_only_deletes_verified_cloud_iso_and_leaves_normal_media(isolated,monkeypatch):
    connector=source('openlist',root='/drive')
    iso_id=add_file(connector,'/drive/movie.ISO','91','disc',labels='{"disc_image":true}')
    normal=add_file(connector,'/drive/movie.mkv','92','normal')
    db.save_setting('system',{'paused':False})
    monkeypatch.setattr('orchestrator.background_budget.playback_active',lambda *args:False)
    calls=[]

    class Cloud:
        def __init__(self, account):self.account=account
        def path(self, path):return path
        def stat(self, path):
            assert path=='/drive/movie.ISO'
            if calls:raise CloudObjectMissing()
            return {'size':100,'id':'12345','sha1':'a'*40}
        def call(self, operation, body, before_send):
            before_send()
            calls.append((operation,body))
        def list(self, parent, *, refresh):
            assert parent=='/drive' and refresh
            return {'total':1,'content':[{'name':'movie.mkv'}]}

    monkeypatch.setattr(resource_delete,'OpenList',Cloud)
    disc_policy.save(disc_policy.Settings(mode='keep'))
    assert not disc_policy.one()
    assert emby_streams.remove_unavailable({'Id':'91'}) is None
    with pytest.raises(Exception,match='确认'):disc_policy.save(disc_policy.Settings(mode='delete'))
    disc_policy.save(disc_policy.Settings(mode='delete',confirm=True))
    assert disc_policy.one() and not disc_policy.one()
    assert resource_delete.one()
    assert calls==[('remove',{'dir':'/drive','names':['movie.ISO'],'follow_seed':False})]
    with db.tx() as conn:
        assert not conn.execute('SELECT 1 FROM resources WHERE id=%s',(iso_id,)).fetchone()
        assert conn.execute('SELECT available FROM resources WHERE id=%s',(normal,)).fetchone()['available']
    assert disc_policy.status()['queue']=={'completed':1}
    assert emby_streams.remove_unavailable({'Id':'91'}) is None


def test_iso_delete_stops_before_touching_replacement(monkeypatch):
    class Cloud:
        def __init__(self, account):pass
        def path(self, path):return path
        def stat(self, path):return {'size':100,'id':'different','sha1':'b'*40}
        def call(self, *args, **kwargs):pytest.fail('Replacement must be preserved')

    monkeypatch.setattr(resource_delete,'OpenList',Cloud)
    with pytest.raises(UpstreamError,match='已替换'):
        resource_delete.remove_iso({'id':uuid.uuid4()}, {'id':uuid.uuid4(),'path':'/drive/movie.iso','size':100,
            'provider_file_id':'12345','provider_hash':'a'*40}, {})


def test_movie_has_one_poster_and_landscape_with_single_artwork_fallback(tmp_path,monkeypatch):
    from PIL import Image
    from orchestrator import automation
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(automation,'settings',lambda:{'media_artwork':True})
    monkeypatch.setattr(db,'setting',lambda key,default=None:default)
    downloads=[]

    def fetch(url,path,replace=False):
        downloads.append(url.rsplit('/',1)[-1])
        size=(72,108) if 'poster' in url else (128,72)
        Image.new('RGB',size,(50,80,100)).save(path,'JPEG')
        return True

    monkeypatch.setattr(artwork,'fetch',fetch)
    title={'source':'tmdb','media_type':'movie','media_id':22}
    poster=artwork.prepare({'poster_path':'/poster.jpg','backdrop_path':'/wide.jpg'},title)
    assert downloads==['poster.jpg','wide.jpg']
    assert {key:Path(path).name for key,path in artwork.presentation_roles(poster,title).items()}=={
        'Primary':'poster.jpg','Thumb':'backdrop.jpg','Backdrop':'backdrop.jpg'}
    fallback=artwork.prepare({'backdrop_path':'/wide.jpg'},title|{'media_id':23})
    assert downloads[-1]=='wide.jpg'
    assert {key:Path(path).name for key,path in artwork.presentation_roles(fallback,title).items()}=={'Primary':'poster.jpg','Thumb':'backdrop.jpg'}
    tv={'source':'tmdb','media_type':'tv','media_id':24}
    tv_meta={'poster_path':'/poster.jpg','backdrop_path':'/show-wide.jpg',
             '_season':{'season_number':1,'episodes':[{'episode_number':7,'still_path':'/episode-wide.jpg'}]}}
    series=artwork.prepare(tv_meta,tv)
    episode=artwork.prepare(tv_meta,tv|{'season':1,'episode':7})
    assert set(artwork.presentation_roles(series,tv))=={'Primary','Backdrop'}
    assert artwork.presentation_roles(series,tv)['Backdrop'].is_file()
    assert downloads.count('show-wide.jpg')==1 and (episode/'S01E0007.jpg').is_file()
    assert not (episode/'backdrop.jpg').is_file()


def test_movie_landscape_replaces_placeholder_and_uses_next_provider_image(tmp_path,monkeypatch):
    import json
    from PIL import Image
    from orchestrator import automation
    monkeypatch.setattr(config,'ROOT',tmp_path)
    monkeypatch.setattr(automation,'settings',lambda:{'media_artwork':True})
    identity={'source':'tmdb','media_type':'movie','media_id':25}
    downloaded=[]

    def fetch(url,path,replace=False):
        downloaded.append(url)
        size=(128,72) if url=='https://static.tvmaze.com/wide.jpg' else (72,108)
        Image.new('RGB',size,(90,75,65)).save(path,'JPEG')
        return True

    monkeypatch.setattr(artwork,'fetch',fetch)
    directory=artwork.prepare({'poster_path':'/poster.jpg'},identity)
    manifest=directory/'artwork.json'
    assert json.loads(manifest.read_text())['backdrop']['source']=='placeholder'
    artwork.prepare({'poster_path':'/poster.jpg','backdrop_path':'/wide.jpg','_backdrop_url':'https://static.tvmaze.com/wide.jpg'},identity)
    assert downloaded[-3:]==['https://image.tmdb.org/t/p/w780/wide.jpg','https://image.tmdb.org/t/p/w1280/wide.jpg','https://static.tvmaze.com/wide.jpg']
    assert json.loads(manifest.read_text())['backdrop']['url']==downloaded[-1]
    with Image.open(directory/'backdrop.jpg') as image:assert image.size==(128,72)
