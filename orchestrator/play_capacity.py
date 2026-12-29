"""One account pool, foreground demand and cooperative background yielding."""
import uuid
from fastapi import HTTPException
from . import db

def limits(cfg):
    total=max(1,int(cfg.get('play_max_concurrent',2))-int(cfg.get('play_reserved_slots',0)))
    return total,min(total,max(1,int(cfg.get('playback_limit',total)))),min(total,max(1,int(cfg.get('background_limit',1))))


def probe_limit(cfg):
    total,_,background=limits(cfg)
    # An extra inspection must leave room for the first viewer on that drive.
    return min(2,max(1,total-1),background,max(0,int(cfg.get('probe_limit',1))))

def usage(c,cid):
    return c.execute("SELECT (SELECT count(*) FROM playback_leases WHERE connector_id=%s AND expires_at>now()) AS playing,(SELECT count(*) FROM account_leases WHERE connector_id=%s AND (scope='download' OR scope LIKE 'probe:%%') AND expires_at>now()) AS background,(SELECT count(*) FROM account_leases WHERE connector_id=%s AND scope LIKE 'probe:%%' AND expires_at>now()) AS probes,EXISTS(SELECT 1 FROM playback_demands WHERE connector_id=%s AND expires_at>now()) AS demand",(cid,cid,cid,cid)).fetchone()


def delivered(c,viewer,item,connector,source,mode):
    """Commit the real transport only after identity, origin and user admission."""
    row=c.execute("""UPDATE playback_leases SET delivery=%s,updated_at=now(),
        intake_hold_until=CASE WHEN delivery<>%s THEN now()+interval '45 seconds' ELSE intake_hold_until END,
        expires_at=greatest(expires_at,now()+interval '180 seconds')
        WHERE viewer=%s AND item_id=%s AND connector_id=%s AND media_source_id=%s
        AND expires_at>now() RETURNING created_at""",(mode,mode,viewer,item,connector,source)).fetchone()
    if not row:
        raise HTTPException(409,'播放预留已释放或版本已切换，请重新播放')
    return row['created_at']


def event(c,viewer,item,stop=False,*,seeking=False,position=None):
    """Emby reports either a grouped item or the owner of its selected version."""
    scope=""" WHERE viewer=%s AND (item_id=%s OR media_source_id IN
        (SELECT emby_source_id FROM resources WHERE emby_item_id=%s AND emby_source_id<>''))"""
    params=(viewer,item,item)
    if stop:
        statement="DELETE FROM playback_leases"+scope
    else:
        # Delayed progress cannot reacquire a slot after another viewer was admitted.
        # Heartbeats renew the lease without indefinitely extending startup.
        # Some clients report a seek only as a jump in PositionTicks. Use
        # the last position timestamp, not the latest proxy/URL heartbeat.
        statement="""UPDATE playback_leases SET state='playing',updated_at=now(),
            intake_hold_until=CASE WHEN state<>'playing' OR %s OR (%s::bigint IS NOT NULL AND
                last_position_ticks IS NOT NULL AND (%s::bigint<last_position_ticks-50000000
                OR %s::bigint-last_position_ticks>(2*extract(epoch FROM now()-last_position_at)+10)*10000000))
                THEN now()+interval '45 seconds' ELSE intake_hold_until END,
            last_position_ticks=coalesce(%s::bigint,last_position_ticks),
            last_position_at=CASE WHEN %s::bigint IS NOT NULL THEN now() ELSE last_position_at END,
            expires_at=now()+interval '180 seconds'"""+scope+" AND expires_at>now() AND (delivery<>'' OR state='playing')"
        params=(seeking,position,position,position,position,position,*params)
    return c.execute(statement+' RETURNING item_id,media_source_id',params).fetchall()


def renew_transfer(c,viewer,item,connector,created_at,device):
    """Only bytes on the current relay may keep a slot alive without Emby events."""
    if device:
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,56))',(str(device[0])+':'+device[1],))
        if not c.execute("""SELECT 1 FROM emby_active_devices WHERE connector_id=%s
                AND user_id=%s AND device_key=%s AND item_id=%s AND expires_at>now() FOR UPDATE""",
                (*device,item)).fetchone():
            return False
    updated=c.execute("""UPDATE playback_leases SET updated_at=now(),expires_at=now()+interval '180 seconds'
        WHERE viewer=%s AND item_id=%s AND connector_id=%s AND created_at=%s
        AND delivery='proxy' AND expires_at>now() RETURNING item_id""",(viewer,item,connector,created_at)).fetchone()
    if not updated:return False
    if device:
        c.execute("""UPDATE emby_active_devices SET expires_at=now()+interval '180 seconds'
            WHERE connector_id=%s AND user_id=%s AND device_key=%s AND item_id=%s AND expires_at>now()""",
            (*device,item))
    return True

def demand_id(cid,viewer,item):return uuid.uuid5(uuid.NAMESPACE_URL,'jianwei-play:'+str(cid)+':'+viewer+':'+item)

def demand(c,cid,viewer,item):
    key=demand_id(cid,viewer,item)
    c.execute("INSERT INTO playback_demands VALUES(%s,%s,now()+interval '8 seconds') ON CONFLICT(id) DO UPDATE SET expires_at=excluded.expires_at",(key,cid))

def clear(c,cid,viewer,item):c.execute('DELETE FROM playback_demands WHERE id=%s',(demand_id(cid,viewer,item),))

def background_allowed(cfg,used,own=False):
    total,_,limit=limits(cfg);background=used['background']-(1 if own else 0)
    if used['demand'] or used['playing']+background>=total or background>=limit:return False
    spare=max(0,int(cfg.get('background_reserved_slots',1))) if used['playing'] else 0
    return used['playing']+background<max(0,total-spare)
