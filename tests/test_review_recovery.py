"""Only admissions are exercised here. Workers must still verify identities."""
import uuid

import pytest
from psycopg.types.json import Jsonb

from orchestrator import automation, background_budget, db, recognition, review_recovery, task_priority
from test_workflow import isolated


@pytest.fixture
def drive(monkeypatch):
    monkeypatch.setattr(background_budget, 'busy', lambda: False)
    monkeypatch.setattr(background_budget, 'playback_active', lambda *args: False)
    db.save_setting('system', {'paused': False})
    db.save_setting('automation', {'auto_import': True, 'window_enabled': False, 'recognition_concurrency': 3})
    cid = uuid.uuid4()
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'openlist','fixture',true)", (cid,))
    return cid


def add(cid, num, *, path='', fresh=False, **extra):
    path = path or f'/cloud/星河之旅/S1/S1EP{num:02}.mkv'
    rid = uuid.UUID(int=num)
    labels = {} if fresh else {
        'recognition': {'state': 'manual', 'reason': '已识别剧名，但单个文件缺少明确集数；请手动指定季集',
                        'parsed': {'media_type': 'tv', 'title': '星河之旅', 'season': 1, 'episode': None}},
        'automation_snapshot': [path, 50, '', {}, recognition.RECOGNITION_VERSION], **extra,
    }
    with db.tx() as c:
        c.execute("""INSERT INTO resources(id,connector_id,path,size,asset_key,labels)
                  VALUES(%s,%s,%s,50,'unknown',%s)""", (rid, cid, path, Jsonb(labels)))
    return str(rid)


def finish():
    with db.tx() as c:
        rows = c.execute("""UPDATE resource_automation SET state='completed'
                          WHERE state='queued' RETURNING ids,options,organize""").fetchall()
    assert all(row['options']['automatic'] and row['organize'] for row in rows)
    return sorted(x for row in rows for x in row['ids'])


def test_admit_only_improved_identification_once_and_preserve_manual_status(drive):
    improved = add(drive, 2)
    add(drive, 3, path='/cloud/星河之旅/S1/S01E03.mkv')
    add(drive, 4, content_changed=True)
    add(drive, 5, intake_job_id=str(uuid.uuid4()))
    add(drive, 6, automation_retry_at=4102444800)
    add(drive, 7, library_detached=True)
    new = add(drive, 8, fresh=True)
    assert automation.one() and finish() == [new]
    assert db.setting(review_recovery.KEY) is None
    with db.tx() as c:
        c.execute("UPDATE resources SET emby_item_id='existing' WHERE id=%s", (new,))
    assert automation.one(expedite=True)
    assert not automation.one(expedite=True)
    assert finish() == [improved]
    assert not automation.one(expedite=True)
    state = db.setting(review_recovery.KEY)
    assert state['submitted'] == 1 and state['done']
    report = automation.intake_status(automation.settings(), {'stale': False})
    assert report['review'] == 6
    assert report['review_recovery'] == {k: v for k, v in state.items() if k not in ('cursor', 'trials')}
    with db.tx() as c:
        row = c.execute("SELECT recognition,snapshot_version FROM intake_readiness WHERE id=%s", (improved,)).fetchone()
        assert row == {'recognition': 'manual', 'snapshot_version': recognition.RECOGNITION_VERSION}


@pytest.mark.parametrize('confirmed', [False, True])
def test_masked_series_checks_evidence_before_admitting_remaining_items(drive, monkeypatch, confirmed):
    from orchestrator import nfo_evidence
    ids = [add(drive, num) for num in range(1, 8)]
    monkeypatch.setattr(nfo_evidence, 'candidate', lambda row: '/cloud/星***/tvshow.nfo')
    monkeypatch.setattr(nfo_evidence, 'confirmed', lambda conn, row: False)
    assert automation.one() and finish() == ids[:1]
    monkeypatch.setattr(nfo_evidence, 'confirmed', lambda conn, row: confirmed)
    assert automation.one(expedite=True)
    assert finish() == (ids[1:] if confirmed else ids[1:2])
    assert not automation.one(expedite=True)
    state = db.setting(review_recovery.KEY)
    assert state['done'] and state['nfo_submitted'] == (7 if confirmed else 2)


def test_recovery_honours_pause_priority_and_page_limits(drive, monkeypatch):
    ids = [add(drive, num) for num in range(1, 6)]
    db.save_setting('system', {'paused': True})
    assert not automation.one()
    db.save_setting('system', {'paused': False})
    with monkeypatch.context() as m:
        m.setattr(background_budget, 'playback_active', lambda *args: True)
        assert not automation.one()
    with monkeypatch.context() as m:
        m.setattr(task_priority, 'follow_active', lambda conn: True)
        assert not automation.one()
    automation.intake_wake.clear()
    assert db.setting(review_recovery.KEY) is None
    monkeypatch.setattr(review_recovery, 'BATCH', 2)
    for index in (0, 2, 4):
        assert automation.one(expedite=True)
        assert finish() == ids[index:index + 2]
    assert db.setting(review_recovery.KEY)['submitted'] == 5


def test_prior_review_does_not_repeat_but_can_admit_new_order(drive,monkeypatch):
    from orchestrator import media,naming
    db.save_setting('review_recovery_105',{'done':True})
    add(drive,1)
    path='/cloud/火影忍者(2002)/Season 2/S02E03.mp4'
    rid=add(drive,2,path=path)
    notice={'state':'manual','reason':'资料源没有该季集，保留原名并等待人工核实','parsed':naming.parse(path)}
    with db.tx() as c:
        c.execute("UPDATE resources SET labels=labels||%s WHERE id=%s",(Jsonb({'recognition':notice}),rid))
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'tmdb','tmdb',true)",(uuid.uuid4(),))
    assert automation.one(expedite=True)
    assert finish()==[rid]
    with db.tx() as c:
        resource=c.execute('SELECT * FROM resources WHERE id=%s',(rid,)).fetchone()
    meta={'id':46260,'name':'火影忍者','_title':'火影忍者','first_air_date':'2002-10-03','genres':[{'id':16}],
          '_season':{'season_number':2,'episodes':[{'episode_number':n} for n in range(53,105)]}}
    monkeypatch.setattr(media,'metadata',lambda *a,**k:meta)
    result=recognition.identify(resource)
    assert result['state']=='matched' and result['identity']['episode']==55
    assert result['identity']['season']==2 and result['identity']['media_id']==46260


def test_upgrade_admits_only_new_release_evidence(drive, monkeypatch):
    from orchestrator import media, naming, pokemon_release
    from test_pokemon_release import path
    db.save_setting('review_recovery_110', {'done': True})
    old = '/cloud/火影忍者(2002)/Season 2/S02E03.mp4'
    pending = [(1, old), (2, path(1, 94)), (3, path(4, 76)), (4, path(4, 143))]
    with db.tx() as c:
        c.execute("INSERT INTO connectors(id,kind,name,enabled) VALUES(%s,'tmdb','tmdb',true)", (uuid.uuid4(),))
    for i, name in pending:
        rid = add(drive, i, path=name)
        notice = {'state':'manual','reason':'资料源没有该季集，保留原名并等待人工核实',
                  'parsed':naming.parse(name)}
        with db.tx() as c:
            c.execute("UPDATE resources SET labels=labels||%s WHERE id=%s",
                      (Jsonb({'recognition':notice}),rid))
    assert automation.one(expedite=True)
    assert finish() == [str(uuid.UUID(int=3))]
    assert not automation.one(expedite=True)
    with db.tx() as c:
        resources = {r['id'].int:r for r in c.execute("SELECT * FROM resources").fetchall()}
    for index in (2, 4):
        held = recognition.identify(resources[index])
        assert held['state']=='manual' and held['reason']==pokemon_release.AMBIGUOUS
    assert recognition.identify(resources[3])['state']=='manual'
    add(drive, 5, path=path(4, 1), fresh=True)
    add(drive, 6, path=path(4, 144), fresh=True)
    eps = [{'id': i, 'episode_number': i} for i in range(1, 50)]
    meta = {'id':60572,'name':'宝可梦','_title':'宝可梦','first_air_date':'1997-04-01',
            'genres':[{'id':16}], '_season':{'season_number':15,'episodes':eps}}
    monkeypatch.setattr(media,'metadata',lambda *a,**kw:meta)
    # Same count alone must never authorize renumbering.
    assert recognition.identify(resources[3])['state']=='manual'
    ids = ','.join(str(x['id']) for x in eps)
    monkeypatch.setitem(pokemon_release.ORDERS, 15, pokemon_release.sha256(ids.encode()).hexdigest()[:24])
    result = recognition.identify(resources[3])
    assert result['state']=='matched'
    assert result['identity']['season']==15 and result['identity']['episode']==28


@pytest.mark.parametrize('done', [True, False])
def test_resume_after_mixed_edition_suffix_retries_only_provable_rejections(drive, done):
    from orchestrator import naming, pokemon_release
    from test_pokemon_release import path
    prior = {'cursor': str(uuid.UUID(int=10)), 'done':done, 'trials':{}, 'submitted':7}
    db.save_setting('review_recovery_112', prior)
    db.save_setting('review_recovery_110', {'done':True})
    ordinary = '资料源没有该季集，保留原名并等待人工核实'
    prev = review_recovery.MISSING_SIBLING
    def insert(num, name, reason):
        notice = {'state':'manual','reason':reason,'parsed':naming.parse(name)}
        return add(drive, num, path=name, recognition=notice)

    def plain(n):
        return path(2, n).replace('\x7f', '')

    insert(1, path(2, 1), '手工保留')
    insert(2, plain(188), '手工保留')
    key = insert(3, plain(175), prev)
    other = insert(4, path(2, 69), prev)
    insert(5, path(2, 167), prev)  # split episode
    insert(6, path(2, 66), ordinary)  # previously reviewed
    insert(7, plain(35), prev)
    insert(8, path(2, 35), prev)  # two valid paths for this number
    insert(9, path(3, 88), prev)  # missing its own witnesses
    unseen = insert(11, path(2, 100), ordinary)
    assert automation.one(expedite=True)
    assert finish() == sorted([key, other] + ([] if done else [unseen]))
    assert not automation.one(expedite=True)
    assert db.setting('review_recovery_112') == prior
    with db.tx() as c:
        row = c.execute("SELECT * FROM resources WHERE id=%s", (other,)).fetchone()
        assert row['path'] == path(2, 69)
        proof = pokemon_release.candidate(row['path'], naming.parse(row['path']))
        assert proof.corroborated(row, connection=c)
        c.execute("UPDATE resources SET available=false WHERE path=%s", (plain(188),))
        assert not proof.corroborated(row, connection=c)


def test_paced_review_does_not_skip_remainder_or_bypass_cooldown(drive, monkeypatch):
    from orchestrator import naming,playback_intake
    from test_pokemon_release import path
    db.save_setting('review_recovery_110', {'done':True})
    monkeypatch.setattr(playback_intake,'decision',lambda *a,**kw:playback_intake._state('direct',retry=20))
    ids=[]
    for num in range(1,7):
        name=path(3,num)
        ids.append(add(drive,num,path=name,recognition={'state':'manual',
            'reason':'资料源没有该季集，保留原名并等待人工核实','parsed':naming.parse(name)}))
    assert automation.one()
    assert not recognition.one()
    assert finish()==ids[:4]
    assert not db.setting(review_recovery.KEY)['done']
    assert automation.one(expedite=True)
    assert finish()==ids[4:]
    assert db.setting(review_recovery.KEY)['done']


def test_filename_upgrade_reopens_only_unverified_region_pair_and_bumper(drive):
    from orchestrator import naming,title_identity
    previous={'done':True,'submitted':15,'cursor':str(uuid.UUID(int=30))}
    db.save_setting('review_recovery_113',previous)
    db.save_setting('review_recovery_110',{'done':True})
    path='/drive/Show.2016.S01/Show.US.S01E03.1080p.mkv'
    notice={'state':'manual','reason':title_identity.CONFLICT,'parsed':naming.parse(path)}
    pack={'state':'manual','reason':recognition.PACK_REVIEW}
    regional=add(drive,1,path=path,recognition=notice)
    pair=add(drive,2,path=path.replace('E03','E01E02'),recognition=pack)
    ad=add(drive,3,path='/drive/【更多电视剧集下载请访问 www.DDHDTV.com】.MKV',recognition=notice)
    add(drive,4,path=path.replace('E03','E01-E02'),recognition=pack)
    add(drive,5,path=path.replace('E03','E01E03'),recognition=pack)
    add(drive,6,path=path.replace('/drive/','/other/'),recognition=notice,content_changed=True)
    add(drive,7,path=path.replace('E03','E04'),recognition=notice)
    add(drive,8,path=path.replace('.US.','.'),recognition=notice)
    add(drive,9,path=path.replace('/drive/','/held/'),recognition=notice,mapping_quarantine=True)
    assert automation.one(expedite=True)
    assert finish()==[regional,pair,ad]
    assert db.setting('review_recovery_113')==previous
    assert not automation.one(expedite=True)
    assert db.setting(review_recovery.KEY)['done']
