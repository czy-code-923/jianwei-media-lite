import uuid
from types import SimpleNamespace
from psycopg.types.json import Jsonb
from orchestrator import db,mappings
from test_workflow import IDENT,isolated


LIBRARY='/data/library/Films/Film.strm'
NATIVE='/media/jianwei/Films/Film.strm'


def sample(c,cid,*,anchor=None,sha='a'*40,path=LIBRARY):
    rid=uuid.uuid4()
    labels={'library_path':path}
    if anchor:labels.update(strm_anchor=str(anchor),replica_of=str(anchor))
    return c.execute("""INSERT INTO resources(id,asset_key,connector_id,path,size,identity,labels,provider_hash,
        verified_at,emby_item_id,emby_source_id) VALUES(%s,'fixture',%s,%s,100,%s,%s,%s,now(),'old','old-v')
        RETURNING *""",(rid,cid,'/drive/'+str(rid)+'/Film.mkv',Jsonb(IDENT),Jsonb(labels),sha)).fetchone()


def emby_for(rid):
    source={'Id':'new-v','Path':'http://lite:8080/media/internal/source/'+str(rid)+'/Film.mkv?sig=test','Size':100}
    return SimpleNamespace(api=lambda *a,**kw:SimpleNamespace(json=lambda:{'Items':[]}),
                           find=lambda identity:[{'Id':'new','Path':NATIVE,'MediaSources':[source]}])


def test_repair_limits_changes_to_verified_replicas_and_preserves_cached_links():
    cid=uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name) VALUES(%s,'openlist','fixture')",(cid,))
        root=sample(c,cid)
        replica=sample(c,cid,anchor=root['id'])
        unrelated=[sample(c,cid),sample(c,cid,anchor=root['id'],sha='b'*40),
                   sample(c,cid,anchor=root['id'],path='/data/library/Other/Film.strm')]
        c.execute("INSERT INTO link_cache VALUES('unrelated',%s,'fixture',now()+interval '1 minute',1)",(cid,))
    assert mappings.repair(root,emby_for(root['id']))
    with db.tx() as c:
        rows={r['id']:(r['emby_item_id'],r['emby_source_id'],r['mapping_version']) for r in c.execute('SELECT * FROM resources')}
        assert rows[root['id']]==rows[replica['id']]==('new','new-v',2)
        assert all(rows[r['id']]==('old','old-v',1) for r in unrelated)
        assert c.execute("SELECT 1 FROM link_cache WHERE cache_key='unrelated'").fetchone()


def test_repair_discards_a_concurrent_mapping_change():
    with db.tx() as c:
        row=sample(c,None)
        c.execute('UPDATE resources SET mapping_version=mapping_version+1 WHERE id=%s',(row['id'],))
    assert not mappings.repair(row,emby_for(row['id']))
    with db.tx() as c:
        actual=c.execute('SELECT * FROM resources WHERE id=%s',(row['id'],)).fetchone()
        assert actual['mapping_version']==2 and actual['emby_item_id']=='old' and actual['emby_source_id']=='old-v'
        assert not c.execute("SELECT 1 FROM audit WHERE category='mapping_repaired'").fetchone()
