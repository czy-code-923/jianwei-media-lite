from PIL import Image
from orchestrator import config,library_art
from test_workflow import isolated

def test_category_covers_do_not_depend_on_resources_and_keep_roles():
    from orchestrator.libraries import BASIC_LIBRARIES,CATALOG
    assert set(library_art.TITLES)=={entry[0] for entry in CATALOG+BASIC_LIBRARIES}
    signatures=set()
    for key in library_art.TITLES:
        path=library_art.cover(key)
        with Image.open(path) as image:assert image.size==(1280,720)
        assert path==library_art.cover(key)
        signatures.add(path.read_bytes())
    assert len(signatures)==len(library_art.TITLES)
    with Image.open(library_art.cover('chinese_animation',portrait=True)) as image:assert image.size==(720,1080)

def test_color_collage_uses_fixed_source_posters_and_requires_two(monkeypatch):
    from orchestrator import library_collage,artwork
    folder=config.ROOT/'metadata'/'library-covers-v2';folder.mkdir(parents=True)
    for i,color in enumerate(('red','teal','blue')):Image.new('RGB',(100,150),color).save(folder/('tmdb-'+str(i)+'.jpg'))
    calls=[]
    def samples(key,directory):calls.append(key);return [{'id':i,'poster':'https://image.tmdb.org/fixture'+str(i)} for i in range(3)]
    monkeypatch.setattr(library_collage,'samples',samples)
    monkeypatch.setattr(artwork,'fetch',lambda url,path:path.exists())
    path=library_collage.cover('chinese_movies')
    with Image.open(path) as image:assert image.size==(1280,720) and len(image.getcolors(1280*720))>10
    assert library_collage.cover('chinese_movies')==path and len(calls)==1

def test_season_preparation_does_not_inherit_another_season_metadata(monkeypatch):
    from orchestrator import artwork
    from orchestrator import db
    seen=[]
    def fetch(url,path,replace=False):
        seen.append(url);Image.new('RGB',(90,150),'blue').save(path);return True
    monkeypatch.setattr(artwork,'fetch',fetch)
    db.save_setting('automation',{'media_artwork':True})
    meta={'_title':'fixture','_season':{'season_number':1,'poster_path':'/first.jpg'},
          '_seasons':[{'season_number':'2','poster_path':'/second.jpg'}]}
    folder=artwork.prepare(meta,{'source':'tmdb','media_id':111,'media_type':'tv','season':2})
    assert seen==['https://image.tmdb.org/t/p/w780/second.jpg']
    with Image.open(folder/'season02-poster.jpg') as image:assert image.height>image.width
