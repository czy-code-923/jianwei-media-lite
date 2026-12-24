import uuid

from psycopg.types.json import Jsonb

from orchestrator import artwork_refresh, automation, background_budget, db
from test_workflow import isolated


def test_quality_queue_preserves_cursor_across_pause_and_resume(monkeypatch):
    db.save_setting('system',{'paused':True})
    with db.tx() as c:
        for key,age in (('artA',15),('artB',0)):
            c.execute("""INSERT INTO resources(id,asset_key,path,size,identity,emby_item_id,verified_at)
                VALUES(%s,%s,%s,128,%s,%s,now()-%s*interval '1 second')""",
                (uuid.uuid4(),key,'/fixture/'+key,Jsonb({'media_type':'movie'}),key,age))
    monkeypatch.setattr(db,'connectors',lambda kind:[{}])
    monkeypatch.setattr(artwork_refresh,'Emby',lambda row:None)
    monkeypatch.setattr(automation,'settings',lambda:{'media_artwork':True})
    monkeypatch.setattr(background_budget,'playback_active',lambda:False)
    monkeypatch.setattr(background_budget,'busy',lambda **kwargs:False)
    seen=[]
    monkeypatch.setattr(artwork_refresh,'refresh_asset',
                        lambda client,rows,profile,**kwargs:seen.append((rows[0]['asset_key'],profile)) or True)
    artwork_refresh.configure('tv',True)
    assert artwork_refresh.one()
    assert seen==[('artB','tv')]
    artwork_refresh.configure('tv',False)
    assert not artwork_refresh.one()
    artwork_refresh.configure('tv',True)
    assert artwork_refresh.one() and not artwork_refresh.one()
    assert seen==[('artB','tv'),('artA','tv')]
    state=db.setting('artwork_refresh')
    assert (state['status'],state['checked'],state['updated'])==('completed',2,2)
    assert db.system()['paused']
    artwork_refresh.configure('compact',True,compress_existing=True)
    assert db.setting('artwork_refresh')['compress_existing'] is True
    assert artwork_refresh.one() and seen[-1]==('artB','compact')
