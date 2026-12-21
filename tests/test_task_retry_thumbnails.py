import io
from datetime import datetime, timezone

from PIL import Image

from orchestrator import config, db, media, task_retry, thumbnails
from orchestrator.adapters import Deferred, UpstreamError
from orchestrator.dianying import DailyUnlockBudgetExceeded
from orchestrator.security import digest


def test_retry_daily_budget_three_times_then_next_beijing_day(monkeypatch):
    monkeypatch.setattr(db,'setting',lambda *args:{'task_retry_minutes':10})
    job={'policy':{},'context':{},'foreground':True}
    error=DailyUnlockBudgetExceeded('每日积分不足',retry_after=60)
    now=datetime(2026,12,21,12,0,tzinfo=timezone.utc)
    assert task_retry.schedule(job,error,0,now=now)==600
    assert task_retry.schedule(job,error,0,now=now)==600
    assert task_retry.schedule(job,error,0,now=now)==4*3600+15
    assert job['context']['retry_schedule']['kind']=='daily_rollover'
    next_day=datetime(2026,12,22,0,0,tzinfo=task_retry.BEIJING)
    assert task_retry.schedule(job,error,0,now=next_day)==600
    assert job['context']['daily_unlock_retry']['count']==1


def test_retry_override_preserves_provider_floors_and_short_waits(monkeypatch):
    monkeypatch.setattr(db,'setting',lambda *args:{'task_retry_minutes':10})
    job={'policy':{'retry_minutes':2},'context':{},'foreground':True}
    assert task_retry.schedule(job,UpstreamError('timeout',retry_after=30),1)==120
    assert task_retry.schedule(job,Deferred('站点限速',retry_after=900),0)==900
    assert task_retry.schedule(job,Deferred('等待播放空闲',retry_after=30),0)==30


def test_dashboard_poster_resizes_local_art_without_writing_cache(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'ROOT',tmp_path)
    identity={'source':'tmdb','media_id':771,'media_type':'movie'}
    folder=tmp_path/'metadata'/digest(media.asset_key(identity))
    folder.mkdir(parents=True)
    original=folder/'poster.jpg'
    Image.new('RGB',(800,1200),'red').save(original)
    before=original.read_bytes()
    data=thumbnails.lookup(identity)
    assert data and len(data)<20*1024
    with Image.open(io.BytesIO(data)) as image:assert image.size==(96,144)
    assert original.read_bytes()==before and list(folder.iterdir())==[original]
