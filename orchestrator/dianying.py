"""TMDB navigation and normal UI; never impersonate a restricted SDK."""
import json,os,re,time
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
import httpx
from pydantic import BaseModel,Field
from . import db
from .adapters import Adapter,UpstreamError,Deferred,account_slot
from .security import unseal,seal

class CandidateChanged(UpstreamError):pass
class BrowserWaiting(Deferred):
    # The request has not reached a purchase confirmation.
    pass
class UnlockBudgetExceeded(Deferred):pass
class DailyUnlockBudgetExceeded(UnlockBudgetExceeded):pass

class Budget(BaseModel):
    allow_unlock:bool=False
    max_unlock_points:int=Field(default=0,ge=0,le=1000,strict=True)
    daily_unlocks:int=Field(default=5,ge=0,le=1000000,strict=True)
    daily_points:int=Field(default=20,ge=0,le=1000000000,strict=True)

def validate_config(cfg):
    from fastapi import HTTPException
    value=dict(cfg)
    if value.get('url','https://m.dian115.com').rstrip('/')!='https://m.dian115.com':raise HTTPException(400,'癫影网页连接只允许站方域名')
    for key,default,low,high in [('interval_seconds',30,15,3600),('poll_seconds',1800,900,86400),('max_unlock_points',0,0,1000),('daily_unlocks',5,0,1000000),('daily_points',20,0,1000000000)]:
        n=value.get(key,default)
        if type(n) is not int or not low<=n<=high:raise HTTPException(400,'癫影间隔或积分预算超出允许范围')
        value[key]=n
    for key in ('allow_unlock','auto_signin'):
        if key in value and type(value[key]) is not bool:raise HTTPException(400,'开关必须为布尔值')
    return value|{'url':'https://m.dian115.com','allow_private':False,'concurrency':1}

def cookies(secret):
    values=secret.get('cookies')
    if not values and secret.get('cookies_json'):
        try:values=json.loads(secret['cookies_json'])
        except ValueError:raise UpstreamError('授权Cookie JSON无效',permanent=True) from None
    if not values and secret.get('cookie'):
        values=[{'name':v.split('=',1)[0].strip(),'value':v.split('=',1)[1].strip(),'domain':'m.dian115.com','path':'/','secure':True} for v in secret['cookie'].split(';') if '=' in v]
    if not values:raise UpstreamError('请在癫影网页连接中加密填写登录授权，网页登录不会自动同步到服务器',permanent=True)
    from .dian_browser import normalize_cookies
    try:return normalize_cookies(values)
    except ValueError as e:raise UpstreamError(str(e),permanent=True) from None

@contextmanager
def browser_slot(row):
    entered=False
    try:
        with account_slot(row):
            entered=True
            yield
    except Deferred as error:
        if entered:raise
        raise BrowserWaiting(error.safe_message,retry_after=error.retry_after) from None


def prepare_browser():
    """Keep the collector's own hard admission check as the final authority."""
    from . import background_budget, resource_budget
    if os.getenv('JW_RESOURCE_SHARED')!='1' or os.getenv('JW_TEST_MODE')=='disposable':return
    if background_budget.playback_active():
        from . import playback_intake, queue_capacity
        if playback_intake.active.get()=='direct':
            # Never reclaim caches during a session. Leave 128 MiB in the
            # shared slice and 256 MiB on the host beyond the collector budget.
            try:playback_intake.checkpoint()
            except Deferred as error:
                # No browser request was sent. Release any reserved intent.
                raise BrowserWaiting(error.safe_message,retry_after=error.retry_after) from None
            room=resource_budget.snapshot(True,browser=True)
            if (room.get('shared_ready') and not room.get('host_cpu_busy')
                    and (room.get('shared_available_bytes') or 0)>=(416+128)*1024**2
                    and (queue_capacity.host().get('memory_available_mib') or 0)>=416+256):
                return
        raise BrowserWaiting('播放优先，癫影检索稍后继续',retry_after=45)
    budget=resource_budget.snapshot(True,browser=True)
    if not budget.get('shared_ready') or budget.get('shared_available_bytes',0)>=416*1024**2:return
    from .api import control
    from fastapi import HTTPException
    try:result=control('collector_headroom')
    except HTTPException:result={}
    if result.get('reclaimed_mib'):
        for _ in range(6):
            time.sleep(.45)
            if resource_budget.snapshot(True,browser=True).get('shared_available_bytes',0)>=416*1024**2:break
    budget=resource_budget.snapshot(True,browser=True)
    if budget.get('shared_available_bytes',0)<416*1024**2:
        raise BrowserWaiting('癫影浏览器需要 416 MiB 共享余量，当前可用 %s MiB，等待空闲后继续' %
                             (budget.get('shared_available_bytes',0)//1024**2),retry_after=90)
    if background_budget.playback_active():
        raise BrowserWaiting('播放优先，癫影检索稍后继续',retry_after=45)


def lookup_identity(identity,title='',candidate=None):
    """Carry a work's search identity through pacing and old persisted candidates."""
    card=candidate or {}
    # Older receipts contain the site's heading, or that heading plus its
    # scope. Never search by a file name or by a saved opaque detail URL.
    heading=card.get('dian_series_title') or ''
    if not heading and card.get('alt_title'):
        heading=card['alt_title'].removesuffix(card.get('dian_scope') or '').strip()
    name=str(heading or title or identity.get('title') or '').strip()
    suffix=re.search(r'\s*[(（]([0-9]{4})[)）]$',name)
    if suffix:name=name[:suffix.start()].strip()
    years={int(v) for v in (identity.get('year'),card.get('dian_year'),suffix and suffix[1])
           if re.fullmatch(r'[1-9][0-9]{3}',str(v))}
    refs={v for v in (identity.get('imdb_id'),identity.get('imdb'),card.get('dian_imdb_id'))
          if isinstance(v,str) and re.fullmatch(r'tt[0-9]{5,12}',v)}
    if len(years)>1 or len(refs)>1:
        raise CandidateChanged('作品年份或资料编号不一致，未获取分享',status=409,permanent=True)
    return identity|{'lookup_title':name,'lookup_year':next(iter(years),0),'lookup_imdb':next(iter(refs),'')}


class Dianying(Adapter):
    def browser(self,action,identity=None,**kwargs):
        from .resource_budget import browser_enabled
        if not browser_enabled():
            raise BrowserWaiting('癫影浏览器服务已关闭，可在后台的域名与维护开启',retry_after=300)
        token=os.getenv('JW_BROWSER_TOKEN','')
        if len(token)<32:raise UpstreamError('隔离采集器尚未初始化，请检查采集器健康',permanent=True)
        ident=identity or {'media_type':'tv','media_id':1}
        if ident.get('source','tmdb')!='tmdb':raise UpstreamError('癫影网页按TMDB身份定位，请使用已确认的TMDB资料身份',permanent=True)
        body={'action':action,'media_type':ident['media_type'],'media_id':int(ident['media_id']),'season':int(ident.get('season') or 0),'cookies':cookies(self.secret),**kwargs}
        if action in ('search','probe','acquire'):
            if 'lookup_title' not in ident:ident=lookup_identity(ident)
            body.update({k:ident[k] for k in ('lookup_title','lookup_year','lookup_imdb')})
            if not 1<=len(body['lookup_title'])<=400 or not (body['lookup_year'] or body['lookup_imdb']):
                raise Deferred('癫影缺少准确片名、年份或资料编号，等待复核',retry_after=600)
        with browser_slot(self.row),httpx.Client(timeout=100,trust_env=False) as client:
            prepare_browser()
            try:r=client.post('http://collector:8087/collect',headers={'Authorization':'Bearer '+token},json=body)
            except httpx.HTTPError:raise Deferred('网页采集暂未完成；未重复解锁',retry_after=120) from None
        if r.status_code==429:
            try:detail=str(r.json().get('detail') or '')
            except ValueError:detail=''
            wait=r.headers.get('Retry-After','')
            raise BrowserWaiting(detail[:180] or '网页采集器忙，已合并等待',retry_after=min(int(wait),300) if wait.isdecimal() else 30)
        if r.status_code==503:raise BrowserWaiting('癫影浏览器服务正在关闭，请稍后重试',retry_after=300)
        if r.status_code!=200:
            try:
                detail=r.json().get('detail','页面读取失败')
                if r.status_code==409 and (isinstance(detail,dict) and detail.get('code')=='candidate_changed' or detail=='目标分享已变化或存在歧义，请重新检索'):
                    raise CandidateChanged('无法唯一复核此分享，未转存；请换其他已核验来源',status=409,permanent=True)
                message=str(detail)[:180]
                if '今日解锁次数已达上限' in message or '今日解锁额度已用完' in message:
                    raise DailyUnlockBudgetExceeded('癫影站点今日新增解锁次数已达上限',retry_after=600)
            except ValueError:message='页面读取失败，请检查登录或采集器'
            if r.status_code in (502,504) and action in ('search','probe','test'):
                raise BrowserWaiting(message,status=r.status_code,retry_after=300)
            raise UpstreamError(message,status=r.status_code,retry_after=3600,permanent=r.status_code in (401,403,409))
        return r.json()

    def test(self):return self.browser('test')

    def search(self,identity,title):
        lookup=lookup_identity(identity,title)
        values=self.browser('search',lookup);out=[]
        for value in values.get('items',[])[:100]:
            if not value.get('size'):continue
            if not value.get('unlocked') and not self.cfg.get('allow_unlock'):continue
            out.append({'id':value['id'],'title':values['title']+' '+value['raw_title']+' '+value['scope']+' '+value['quality'],
                        'alt_title':values['title']+' '+value['scope'],'dian_scope':value['scope'],'dian_raw_title':value['raw_title'],'dian_series_title':values['title'],'size':value['size'],'seeders':1,'kind':'cloud_share',
                        'source':str(self.row['id']),'dian_unlocked':value['unlocked'],'dian_cost':value['cost'],
                        'dian_year':lookup['lookup_year'],'dian_imdb_id':lookup['lookup_imdb']})
        return out

    def checked_card(self,identity,key):
        """Resume a *read-only* quote after account pacing, never reuse after sending."""
        from .security import digest
        site=self.row['id']
        receipt='dian-probe:'+digest(json.dumps([str(site),self.row.get('secret'),identity.get('media_type'),
            identity.get('media_id'),identity.get('season'),key,identity.get('lookup_title'),
            identity.get('lookup_year'),identity.get('lookup_imdb')]))
        def cooldown(c):
            row=c.execute("SELECT ceil(extract(epoch FROM next_allowed-now())) AS wait FROM connectors WHERE id=%s",(site,)).fetchone()
            return max(0,int(row['wait'])) if row else 0
        with db.tx() as c:
            cached=c.execute("SELECT value FROM source_search_cache WHERE key=%s AND expires_at>now() FOR UPDATE",(receipt,)).fetchone()
            if cached:
                wait=cooldown(c)
                if wait:raise BrowserWaiting('已核实分享，等待癫影请求间隔后继续',retry_after=wait)
                c.execute("DELETE FROM source_search_cache WHERE key=%s",(receipt,))
                return unseal(cached['value'])
        proof=self.browser('probe',identity,candidate=key)
        if proof.get('candidate') not in (None,key):
            raise CandidateChanged('核对结果与分享不一致，未解锁',status=409,permanent=True)
        with db.tx() as c:
            wait=cooldown(c)
            if wait:
                c.execute("""INSERT INTO source_search_cache(key,value,expires_at) VALUES(%s,%s,now()+%s*interval '1 second')
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at,fetched_at=now()""",
                    (receipt,seal(proof),wait+600))
        if wait:raise BrowserWaiting('已核实分享，等待癫影请求间隔后继续',retry_after=wait)
        return proof

    def acquire(self,candidate,identity):
        from .security import digest
        key='dian-acquire-lease:'+digest(str(self.row['id'])+':'+str(candidate['id']))
        with db.tx() as c:
            lease=c.execute("INSERT INTO operation_leases VALUES(%s,'dian-acquire',now()+interval '5 minutes') ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at WHERE operation_leases.expires_at<now() RETURNING expires_at",(key,)).fetchone()
        if not lease:raise Deferred('同一分享正在获取，已合并等待；未重复解锁',retry_after=30)
        try:return self._acquire(candidate,identity)
        finally:
            with db.tx() as c:c.execute('DELETE FROM operation_leases WHERE key=%s AND expires_at=%s',(key,lease['expires_at']))

    def _acquire(self,candidate,identity):
        cache_key='dian-acquire:'+str(self.row['id'])+':'+str(candidate['id'])
        cached=unseal(db.setting(cache_key,''))
        if cached.get('until',0)>time.time():return cached['url']
        # A previous successful acquisition already saved the encrypted link.
        # Reuse it for another episode; the share reader validates availability.
        with db.tx() as c:
            old=c.execute("""SELECT f.secret FROM feeds f LEFT JOIN jobs j ON j.id::text=f.config->>'intake_job_id'
              OR (NOT (f.config ? 'intake_job_id') AND j.context->>'dian_feed_id'=f.id::text)
              WHERE coalesce(f.config->'dian_candidate',j.context->'candidate')->>'source'=%s
              AND coalesce(f.config->'dian_candidate',j.context->'candidate')->>'id'=%s
              AND f.config->>'deleted' IS DISTINCT FROM 'true'
              AND f.config->>'intake_scan_failure' IS DISTINCT FROM 'unavailable'
              ORDER BY f.created_at DESC LIMIT 1""",(str(self.row['id']),str(candidate['id']))).fetchone()
        if old:
            saved=unseal(old['secret'])
            if saved.get('url'):return saved['url']
        day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat();key=candidate['id'];allowed=False
        # Re-read the current card before reserving money. A cached search can
        # say "locked" after the owner already unlocked it in the browser.
        # This probe never clicks a purchase button. A definite still-locked
        # result also proves an earlier interrupted attempt did not charge.
        lookup=lookup_identity(identity,candidate=candidate)
        probe=self.checked_card(lookup,key)
        if type(probe.get('unlocked')) is not bool or (not probe['unlocked'] and
                (type(probe.get('cost')) is not int or probe['cost']<0)):
            raise Deferred('站点未返回明确的解锁状态，保留原预算凭证',retry_after=600)
        candidate=dict(candidate,dian_unlocked=probe['unlocked'],dian_cost=probe.get('cost'))
        if not probe['unlocked'] and candidate.get('kind')=='cloud_share' and identity.get('media_type') in ('tv','series'):
            from . import media
            if not media.candidate_scope(candidate).get('start'):
                raise CandidateChanged('未明确标注目标集数，未执行解锁',status=409,permanent=True)
        if candidate.get('dian_existing_only') and not probe['unlocked']:
            raise CandidateChanged('分享并未解锁，本次恢复不会扣分；继续核对其他来源',status=409,permanent=True)
        if not probe['unlocked']:
            with db.tx() as c:
                c.execute("UPDATE dian_unlocks SET state='not_charged' WHERE connector_id=%s AND candidate=%s AND state='intent'",(self.row['id'],key))
        if not candidate.get('dian_unlocked'):
            cost=int(candidate.get('dian_cost',0));limit=int(self.cfg.get('max_unlock_points',0))
            if not self.cfg.get('allow_unlock') or cost>limit:raise UnlockBudgetExceeded('自动解锁未授权或超出单次积分预算',retry_after=600)
            with db.tx() as c:
                c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,128))',(str(self.row['id']),))
                live=c.execute('SELECT config,enabled FROM connectors WHERE id=%s',(self.row['id'],)).fetchone()
                budget_cfg=live['config'] if live and live['enabled'] else {}
                if not budget_cfg.get('allow_unlock') or cost>int(budget_cfg.get('max_unlock_points',0)):
                    raise UnlockBudgetExceeded('自动解锁已关闭或超出当前单份预算',retry_after=600)
                old=c.execute('SELECT * FROM dian_unlocks WHERE connector_id=%s AND candidate=%s',(self.row['id'],key)).fetchone()
                if old and old['state']=='complete':return unseal(old['secret'])['url']
                if not old or old['state']=='not_charged':
                    used=c.execute("SELECT count(*) AS n,coalesce(sum(cost),0) AS points,count(*) FILTER(WHERE state='intent') AS pending FROM dian_unlocks WHERE connector_id=%s AND day=%s AND state IN ('intent','complete')",(self.row['id'],day)).fetchone()
                    daily_unlocks=int(budget_cfg.get('daily_unlocks',5));daily_points=int(budget_cfg.get('daily_points',20))
                    if used['n']>=daily_unlocks:
                        raise DailyUnlockBudgetExceeded('癫影每日份数预算已满：'+str(used['n'])+'/'+str(daily_unlocks)+'，含待确认 '+str(used['pending'])+' 份；已解锁合集可继续复用',retry_after=60)
                    if cost and used['points']+cost>daily_points:
                        raise DailyUnlockBudgetExceeded('癫影每日积分预算不足：已用及预留 '+str(used['points'])+'/'+str(daily_points)+'，本次需 '+str(cost)+'；与每日份数单独限制',retry_after=60)
                    c.execute("INSERT INTO dian_unlocks(connector_id,candidate,day,cost,state) VALUES(%s,%s,%s,%s,'intent') ON CONFLICT(connector_id,candidate) DO UPDATE SET day=excluded.day,cost=excluded.cost,state='intent'",(self.row['id'],key,day,cost));allowed=True
        # Uncertain prior attempts may only read, never blindly pay again.
        try:
            value=self.browser('acquire',lookup,candidate=key,allow_unlock=allowed,
                               max_points=min(int(self.cfg.get('max_unlock_points',0)),int(candidate.get('dian_cost',0))) if allowed else 0)
        except (CandidateChanged,BrowserWaiting):
            if allowed:
                with db.tx() as c:
                    c.execute("UPDATE dian_unlocks SET state='not_charged' WHERE connector_id=%s AND candidate=%s AND day=%s AND state='intent'",
                              (self.row['id'],key,day))
            raise
        from .share_intake import normalize_link
        url,provider=normalize_link(value['url'])
        if provider['provider']!='115':raise UpstreamError('此网页来源暂只接已验证的115分享转存',permanent=True)
        paid=value.get('paid_points')
        # Settle only this operation's reservation from its final confirmation.
        # Older collectors and reconciled receipts keep the original quote.
        settled=paid if allowed and type(paid) is int and 0<=paid<=candidate['dian_cost'] else None
        with db.tx() as c:
            if allowed and value.get('new_unlock') is False:
                # A different channel unlocked this share between the probe
                # and the detail read. Release only this local reservation.
                c.execute("UPDATE dian_unlocks SET state='not_charged',secret='' WHERE connector_id=%s AND candidate=%s AND state='intent'",
                          (self.row['id'],key))
            else:
                c.execute("UPDATE dian_unlocks SET state='complete',cost=coalesce(%s,cost),secret=%s WHERE connector_id=%s AND candidate=%s",
                          (settled,seal({'url':url}),self.row['id'],key))
        db.save_setting(cache_key,seal({'url':url,'until':int(time.time())+1800}))
        return url

def reconcile_one():
    """Read-only reconciliation of interrupted unlocks, one paced card/pass.

    No uncertain debit is blindly retried. Only the current site's definite
    locked state releases its reservation; unlocked details are read for reuse.
    Shares being actively acquired use the same per-candidate lease.
    """
    from .security import digest,redacted_error
    from .share_intake import normalize_link
    for row in db.connectors('dianying'):
        if time.time()-float(db.setting('dian-review-gate:'+str(row['id']),0))<60:continue
        with db.tx() as c:
            pending=c.execute("""SELECT u.*,j.identity,j.title,j.card FROM dian_unlocks u JOIN LATERAL (
              SELECT identity,title,context->'candidate' AS card FROM jobs WHERE context->'candidate'->>'source'=u.connector_id::text
              AND context->'candidate'->>'id'=u.candidate ORDER BY updated_at DESC LIMIT 1) j ON true
              WHERE u.connector_id=%s AND u.state='intent' ORDER BY u.day,u.candidate LIMIT 50""",(row['id'],)).fetchall()
        for item in pending:
            key='dian-review:'+digest(str(row['id'])+':'+item['candidate'])
            if db.setting(key,{}).get('next_run',0)>time.time():continue
            leasekey='dian-acquire-lease:'+digest(str(row['id'])+':'+item['candidate'])
            with db.tx() as c:
                lease=c.execute("INSERT INTO operation_leases VALUES(%s,'dian-review',now()+interval '5 minutes') ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at WHERE operation_leases.expires_at<now() RETURNING expires_at",(leasekey,)).fetchone()
            if not lease:continue
            try:
                lookup=lookup_identity(item['identity'],item['title'],item['card'])
                obj=Dianying(row);proof=obj.checked_card(lookup,item['candidate'])
                if type(proof.get('unlocked')) is not bool:raise Deferred('站点解锁状态未确认，保留预算',retry_after=600)
                if proof['unlocked']:
                    value=obj.browser('acquire',lookup,candidate=item['candidate'],allow_unlock=False,max_points=0)
                    url,provider=normalize_link(value['url'])
                    if provider['provider']!='115':raise Deferred('详情链接类型尚未确认，保留预算',retry_after=600)
                    patch=('complete',seal({'url':url}))
                else:patch=('not_charged','')
                with db.tx() as c:c.execute("UPDATE dian_unlocks SET state=%s,secret=%s WHERE connector_id=%s AND candidate=%s AND day=%s AND cost=%s AND state='intent'",(*patch,row['id'],item['candidate'],item['day'],item['cost']))
                db.save_setting(key,{'state':patch[0],'checked_at':int(time.time()),'next_run':int(time.time())+3600})
                db.audit('dian_budget_reconciled','已只读核对中断解锁：'+('复用已解锁详情' if proof['unlocked'] else '站点仍锁定，释放未扣分预留'),row['id'])
            except UpstreamError as error:
                wait=max(60,error.retry_after) if isinstance(error,Deferred) else 3600
                db.save_setting(key,{'state':'waiting','error':redacted_error(error),'checked_at':int(time.time()),'next_run':int(time.time())+wait})
            finally:
                with db.tx() as c:c.execute('DELETE FROM operation_leases WHERE key=%s AND expires_at=%s',(leasekey,lease['expires_at']))
                db.save_setting('dian-review-gate:'+str(row['id']),int(time.time()))
            return True
    return False

def budget(row):
    day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    with db.tx() as c:
        counts=c.execute("""SELECT count(*) FILTER(WHERE state='complete') AS completed,count(*) FILTER(WHERE state='intent') AS pending,
            count(*) FILTER(WHERE state='complete' AND cost=0) AS free_completed,
            count(*) FILTER(WHERE state='complete' AND cost>0) AS paid_completed,
            coalesce(sum(cost) FILTER(WHERE state IN ('intent','complete')),0) AS points,
            coalesce(sum(cost) FILTER(WHERE state='complete'),0) AS points_confirmed,
            coalesce(sum(cost) FILTER(WHERE state='intent'),0) AS points_reserved
            FROM dian_unlocks WHERE connector_id=%s AND day=%s""",(row['id'],day)).fetchone()
    return counts|{'day':day,'max_daily_unlocks':1000000,**{k:row['config'].get(k,f.default) for k,f in Budget.model_fields.items()}}

def signin_one():
    day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    for row in db.connectors('dianying'):
        if not row['config'].get('auto_signin'):continue
        key='dian-signin:'+str(row['id'])
        if db.setting(key,{}).get('day')==day:continue
        # A provider error waits for explicit retest/configuration, not a tight loop.
        db.save_setting(key,{'day':day,'state':'started'})
        try:
            result=Dianying(row).browser('signin');db.save_setting(key,{'day':day,'state':'completed','already':result.get('already',False)})
        except Exception:
            db.save_setting(key,{'day':day,'state':'review'})
            db.audit('dian_signin','癫影签到未完成，请检查网页授权；今日不自动重放',row['id'])
        return True
    return False
