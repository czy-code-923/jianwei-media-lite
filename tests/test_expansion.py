import json, time, uuid
from datetime import datetime, timezone
from pathlib import Path
import pytest
from psycopg.types.json import Jsonb
from fastapi.testclient import TestClient
from orchestrator import db, config, media, workflow, libraries, replicas, reconcile
from orchestrator.security import seal, digest
from test_workflow import isolated

def connector(root):
    cid = uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled,config) VALUES(%s,'openlist',%s,true,%s)", (cid, root, Jsonb({'root': root, 'redirect_compatible': True})))
    return cid

def replica_fixture():
    main = connector('/main')
    secondary = connector('/secondary')
    source, target, task = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    path = '/secondary/见微副本/' + str(task) + '/payload.mp4'
    with db.tx() as c:
        c.execute("INSERT INTO resources(id,asset_key,connector_id,path,size,emby_item_id,emby_source_id,verified_at) VALUES(%s,'one',%s,'/main/payload.mp4',10,'native','version',now())", (source, main))
        c.execute("INSERT INTO resources(id,asset_key,connector_id,path,size,emby_item_id,emby_source_id,verified_at,labels,expires_at) VALUES(%s,'one',%s,%s,10,'native','version',now(),%s,now()-interval '1 day')", (target, secondary, path, Jsonb({'owned_replica': True})))
        c.execute("INSERT INTO replica_tasks(id,source_id,target_id,state,context) VALUES(%s,%s,%s,'completed',%s)", (task, source, secondary, Jsonb({'resource_id': str(target), 'retention_days': 3})))
    return (main, secondary, source, target, task, path)
