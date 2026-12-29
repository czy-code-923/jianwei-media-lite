from types import SimpleNamespace
import httpx
import pytest
from orchestrator import db, media_file_check as check, recognition
from orchestrator.adapters import Deferred,UpstreamError
from test_dec07_features import account,mapped
from test_workflow import isolated


def test_mismatch_confirmed_twice_cannot_complete_or_delete(monkeypatch):
    rid=mapped(account())
    with db.tx() as c:
        r=c.execute("UPDATE resources SET size=200000 WHERE id=%s RETURNING *",(rid,)).fetchone()
    ticket={'system_probe':True,'resource':str(rid)}
    ctx={}
    response=SimpleNamespace(status_code=206,headers={'content-range':'bytes 0-4095/90000'})
    for attempt in (1,2):
        assert check.relay_mismatch(ticket,r,response)
        with pytest.raises(UpstreamError,match='长度不符') as exc:check.probe_failed(ctx,r,'no tracks')
        assert exc.value.permanent==(attempt==2)
        assert not check.take_receipt(r)
    with db.tx() as c:
        row=c.execute("SELECT n.damaged,n.pending,n.mapped,n.unmatched,r.available FROM resource_search_names n JOIN resources r USING(id) WHERE id=%s",(rid,)).fetchone()
        assert row==dict(damaged=True,pending=False,mapped=False,unmatched=False,available=True)
        assert c.execute("SELECT 1 FROM resource_search_names n WHERE id=%s AND "+recognition.resource_filter('damaged')[0],(rid,)).fetchone()


def test_receipt_wrong_mapping_or_transient_wait_not_proof(monkeypatch):
    rid=mapped(account())
    with db.tx() as c:r=c.execute('SELECT * FROM resources WHERE id=%s',(rid,)).fetchone()
    ticket={'system_probe':True,'resource':str(rid)}
    assert not check.relay_mismatch(ticket,r,SimpleNamespace(status_code=429,headers={}))
    assert check.relay_mismatch(ticket,r,SimpleNamespace(status_code=200,headers={'content-length':'800001'}))
    assert not check.take_receipt(r|{'mapping_version':r['mapping_version']+1})
    ctx={}
    monkeypatch.setattr(check,'check_after_no_tracks',lambda _:False)
    for index in range(5):
        with pytest.raises(UpstreamError) as e:check.probe_failed(ctx,r,'没有轨道')
        assert e.value.permanent==(index==4)
    with pytest.raises(Deferred):check.probe_failed(ctx,r|{'mapping_version':r['mapping_version']+1},'没有轨道')
    assert ctx['codec_review']['count']==1


def test_range_wrong_length_is_not_a_zero_file():
    def transport(request):
        return httpx.Response(206,stream=httpx.ByteStream(bytes(4096)),headers={'content-range':'bytes 0-4095/40000'})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert check.range_bytes(client,dict(url='https://fake.test',headers={},diagnose_length=True),0,120000)==('length',40000)
