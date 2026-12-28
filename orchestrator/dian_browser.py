"""Isolated UI collector: no database, no media mounts, no public listener."""
import asyncio,base64,hashlib,hmac,json,os,re
from contextlib import asynccontextmanager
from pathlib import Path
from shutil import which
from urllib.parse import urlsplit
from fastapi import FastAPI,HTTPException,Request
from pydantic import BaseModel,Field
from .dian_codec import route,share_url
from .resource_budget import BROWSER_ARGS

app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
lock=asyncio.Lock()
ORIGIN='https://m.dian115.com'
class Query(BaseModel):
    action:str='search'
    media_type:str='tv'
    media_id:int=0
    season:int=0
    cookies:list[dict]=Field(default_factory=list,max_length=50)
    candidate:str=''
    allow_unlock:bool=False
    max_points:int=Field(default=0,ge=0,le=1000)

@app.get('/health')
def health():
    return {'ok':len(os.getenv('JW_BROWSER_TOKEN',''))>=32 and Path('/usr/bin/chromium').is_file() and bool(which('Xvfb'))}

def signature(title,scope,size,author):return hashlib.sha256('\0'.join((title,scope,str(size),author)).encode()).hexdigest()


class CandidateChanged(ValueError):pass


def selected_card(values,candidate,*,read_unlocked=False):
    matches=[(i,value) for i,value in enumerate(values) if value['id']==candidate]
    if len(matches)>1 and read_unlocked:
        # Duplicate visible cards can share the same release details. Resolve
        # only a sole already-unlocked copy; never pay on that ambiguity.
        matches=[pair for pair in matches if pair[1].get('unlocked')]
    if len(matches)!=1:raise CandidateChanged('分享已变化或无法唯一核实，未获取或扣分')
    return matches[0]

def card_scope(text):
    # The release title can contain the FIRST file's season/episode. Prefer
    # the site's standalone range, including labels wrapped over several lines.
    season=r'第\s*\d+\s*季'
    episode=r'(?:第\s*)?\d+(?:\s*[-~至到–—]\s*(?:第\s*)?\d+)?'
    parts=r'(?:'+episode+r'(?:\s*集)?\s*[/、,，;；·]\s*)*'+episode+r'\s*集'
    for separator in (r'\s*[·•・:：|]\s*',r'\s+'):
        match=re.search(r'^[^\S\n]*'+season+separator+parts+r'[^\S\n]*$',text,re.M)
        if match:return re.sub(r'\s*\n\s*',' ',match[0])
    return next((s for s in text.splitlines() if re.search(season,s)),'')


def card_value(value):
    text=value['text'];titles=[s for s in value['titles'] if s and s not in ('已解锁次数','解锁积分','VIP 免费，原解锁积分','115 网盘分享')]
    title=titles[0] if titles else ''
    scope=card_scope(text)
    if not title or title==scope or re.fullmatch(r'第\s*\d+\s*季',title):
        files={s.strip() for s in titles+text.splitlines()[1:]
               if re.search(r'(?i)\.(?:mkv|mp4|m4v|ts|m2ts|mov|avi)(?:\s+etc\.?\s*\d+\s*files?)?\s*$',s)}
        if len(files)==1:title=files.pop()
    size=re.search(r'(?<![\d,.])(\d{1,3}(?:,\d{3})+|\d{1,10})(\.\d+)?\s*([TGMK])i?B\b',text,re.I)
    amount=int(float(size[1].replace(',','')+(size[2] or ''))*1024**{'K':1,'M':2,'G':3,'T':4}[size[3].upper()]) if size else 0
    author=text.splitlines()[0] if text else ''
    quoted=re.fullmatch(r'\s*(\d+)\s*(?:积分)?\s*',value.get('cost') or '')
    cost=0 if value.get('free') else int(quoted[1]) if quoted else None
    return {'id':signature(title,scope,amount,author),'raw_title':title,'scope':scope,'size':amount,'author':author,'unlocked':value['unlocked'],'cost':cost,'quality':'2160p' if re.search(r'\b4K\b|2160',text,re.I) else '1080p' if '1080' in text else ''}

VISIBLE_CARD='li.hd-share-card:visible'
READ_CARD=r"""e=>{
      const vip=e.querySelector('[title="VIP 免费，原解锁积分"]')
      const cost=e.querySelector('[title="解锁积分"]')
      return {text:e.innerText,titles:Array.from(e.querySelectorAll('[title]')).map(n=>n.getAttribute('title')),
        cost:cost?.textContent,free:!!vip||e.innerText.split('\n').some(s=>s.trim()==='免费解锁'),
        unlocked:Array.from(e.querySelectorAll('button')).some(b=>b.textContent.trim()==='查看')}
    }"""

async def cards(page):
    raw=await page.locator(VISIBLE_CARD).evaluate_all('els=>els.slice(0,100).map('+READ_CARD+')')
    return [card_value(v) for v in raw]


def explicitly_empty(text):
    # "10 条" is a positive total. A delayed page must not overwrite the
    # search cache with an empty response or invalidate a selected share.
    empty=r'暂无(?:任何|相关|可用|匹配的)?(?:分享|资源)|(?:共有?|合计|分享|资源)?\s*0\s*条(?:分享|资源)?'
    return any(re.fullmatch(empty,line.strip()) for line in text.splitlines())


async def flat_cards(page):
    flat=page.get_by_role('button',name='逐条查看',exact=True)
    grouped=[]
    if await flat.count() and await flat.get_attribute('aria-pressed')!='true':
        grouped=await cards(page)
        await flat.click()
    # A mode change may swap the grouped DOM for a loading placeholder.
    # Do not cache a transient empty list or click a card at a stale index.
    previous=None
    for attempt in range(20):
        values=await cards(page)
        if (attempt>=4 or grouped!=values) and values==previous and any(row['size'] for row in values):return values
        previous=values
        await asyncio.sleep(.2)
    raise ValueError('分享列表尚未加载完成，请稍后重新检索')


async def open_card(page,index,expected):
    # Bind the actual button before rechecking its parent. A late re-sort
    # must never redirect a click to a different release at the same index.
    card=page.locator(VISIBLE_CARD).nth(index)
    button=await card.get_by_role('button',name='查看' if expected['unlocked'] else '获取',exact=True).element_handle()
    raw=await button.evaluate("b=>b.isConnected ? ("+READ_CARD+")(b.closest('li.hd-share-card')) : null")
    if not raw or card_value(raw)!=expected:raise CandidateChanged('选择的分享已变化，未获取或扣分')
    await button.click()


def confirmation_cost(label):
    label=' '.join(label.split())
    if label=='免费解锁并查看':return 0
    price=re.fullmatch(r'解锁并查看\s*(?:[·・]\s*)?(\d+)\s*积分',label)
    return int(price[1]) if price else None

def normalize_cookies(values):
    out=[]
    for v in values:
        if v.get('domain','').lstrip('.') not in ('m.dian115.com','dian115.com'):raise ValueError('仅接受癫影域名的授权Cookie')
        if not v.get('name') or len(v.get('value',''))>16000:raise ValueError('Cookie格式无效')
        item={k:v[k] for k in ('name','value','domain','path','expires','httpOnly','secure','sameSite') if k in v}
        item.setdefault('path','/');out.append(item)
    return out

def cached_login_identity(values):
    # This is only the site's client-side navigation cache, never authorization.
    # Server /me must confirm the real session before a connection test passes.
    try:
        token=next(v['value'] for v in values if v['name']=='portal_token')
        part=token.split('.')[1];claims=json.loads(base64.urlsafe_b64decode(part+'='*(-len(part)%4)))
        uid=next(claims[k] for k in ('uid','user_id','id','sub') if str(claims.get(k,'')).isdigit() and int(claims[k])>0)
        return {'id':int(uid),'nickname':'已授权账号'}
    except (StopIteration,KeyError,IndexError,ValueError,TypeError):raise ValueError('登录Cookie缺少导航身份，请重新授权') from None

@asynccontextmanager
async def display_for_browser():
    socket_dir=Path('/tmp/.X11-unix')
    socket_dir.mkdir(exist_ok=True)
    socket_dir.chmod(0o1777)
    display=await asyncio.create_subprocess_exec('Xvfb',':99','-screen','0','1280x900x24','-nolisten','tcp',
            stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
    try:
        for _ in range(30):
            if (socket_dir/'X99').exists():break
            if display.returncode is not None:raise RuntimeError('Browser display startup failed')
            await asyncio.sleep(.1)
        else:raise TimeoutError('Browser display startup timed out')
        yield
    finally:
        if display.returncode is None:
            display.terminate()
            try:await asyncio.wait_for(display.wait(),5)
            except asyncio.TimeoutError:
                display.kill()
                await display.wait()


async def perform(q):
    from playwright.async_api import async_playwright
    async with display_for_browser(),async_playwright() as p:
        browser=await p.chromium.launch(executable_path='/usr/bin/chromium',headless=False,chromium_sandbox=True,
            env=os.environ|{'DISPLAY':':99'},args=[*BROWSER_ARGS,'--disable-background-networking','--disable-extensions'])
        context=await browser.new_context(accept_downloads=False,viewport={'width':1280,'height':900})
        try:
            values=normalize_cookies(q.cookies);await context.add_cookies(values)
            profile=cached_login_identity(values)
            await context.add_init_script("if(location.origin==='https://m.dian115.com')localStorage.setItem('portal_user',"+json.dumps(json.dumps(profile))+")")
            async def guard(r):
                host=urlsplit(r.request.url).hostname
                if r.request.resource_type in ('image','media','font') or host not in ('m.dian115.com','challenges.cloudflare.com'):await r.abort()
                else:await r.continue_()
            await context.route('**/*',guard)
            page=await context.new_page();page.set_default_timeout(20000)
            user_response=asyncio.get_running_loop().create_future()
            async def observe(response):
                if urlsplit(response.url).path=='/api/portal/auth/browser-challenge' and response.status==403 and not user_response.done():user_response.set_result(False)
                if urlsplit(response.url).path!='/api/portal/me' or user_response.done():return
                try:
                    data=await response.json();valid=response.status==200 and isinstance(data.get('user'),dict) and bool(data['user'].get('id'))
                except Exception:valid=False
                if not user_response.done():user_response.set_result(valid)
            page.on('response',observe)
            await page.goto(ORIGIN+'/me' if q.action in ('test','signin') else route(q.media_type,q.media_id,q.season),wait_until='domcontentloaded',timeout=35000)
            await page.get_by_role('button',name='账户菜单',exact=True).wait_for(timeout=25000)
            if q.action=='test':
                # A cached account button alone does not prove server auth.
                if not await asyncio.wait_for(user_response,25):raise ValueError('站点未确认登录或拒绝此服务器浏览器校验，请在正常网页核对授权；未绕过验证')
                return {'ok':True,'message':'网页登录有效；仅通过正常页面读取，不调用未获批OpenAPI'}
            if q.action=='signin':
                await page.get_by_role('link',name='签到',exact=True).click();await page.get_by_role('main').wait_for()
                text=await page.locator('body').inner_text()
                if '今日已签到' in text or '今天已签到' in text:return {'ok':True,'already':True}
                button=page.get_by_role('button',name=re.compile(r'^普通签到'))
                if await button.count()!=1:raise ValueError('签到页面已变化，请手动检查；未尝试幸运签到')
                await button.click();await page.get_by_text(re.compile('今日已签到|签到成功|今天已签到')).first.wait_for()
                return {'ok':True}
            await page.get_by_role('heading',level=1).wait_for()
            try:await page.locator(VISIBLE_CARD).first.wait_for(timeout=10000)
            except Exception:
                text=await page.locator('main').inner_text()
                if explicitly_empty(text):
                    if q.action in ('probe','acquire'):raise CandidateChanged('页面已没有该分享，未获取或扣分') from None
                    return {'items':[],'title':await page.get_by_role('heading',level=1).inner_text()}
                raise ValueError('资源卡片未加载，请检查站点状态') from None
            values=await flat_cards(page)
            title=await page.get_by_role('heading',level=1).inner_text()
            if q.action=='search':return {'items':values,'title':title}
            if q.action not in ('acquire','probe'):raise ValueError('不支持的操作')
            index,v=selected_card(values,q.candidate,read_unlocked=q.action=='probe' or not q.allow_unlock)
            if q.action=='probe' and v['unlocked']:
                return {'candidate':v['id'],'unlocked':True,'cost':0,'title':title}
            if q.action=='acquire' and not v['unlocked'] and not q.allow_unlock:
                raise CandidateChanged('分享仍需解锁，未获准新增解锁')
            await open_card(page,index,v)
            await page.get_by_role('heading',name='核对目标资源',exact=True).wait_for()
            existing=page.get_by_role('button',name='解锁详情',exact=True)
            paid=0
            new_unlock=False
            if await existing.count():
                if q.action=='probe':return {'candidate':v['id'],'unlocked':True,'cost':0,'title':title}
                await existing.click()
            else:
                button=page.get_by_role('button',name=re.compile(r'^(?:免费)?解锁并查看'))
                await button.wait_for()
                paid=confirmation_cost(await button.inner_text())
                if paid is None:raise CandidateChanged('站点确认页的费用无法识别，未执行解锁')
                if q.action=='probe':return {'candidate':v['id'],'unlocked':False,'cost':paid,'title':title}
                if not q.allow_unlock or paid>q.max_points:raise CandidateChanged('解锁价格已变化，未执行扣分')
                await button.click()
                new_unlock=True
            dialog=page.get_by_role('dialog');await dialog.wait_for()
            text=await dialog.inner_text()
            hrefs=await dialog.locator('a[href]').evaluate_all('elements => elements.map(element => element.href)')
            return {'url':share_url(text,hrefs),'candidate':v['id'],'title':title,'paid_points':paid,'new_unlock':new_unlock}
        finally:await context.close();await browser.close()

@app.post('/collect')
async def collect(request:Request):
    expected=os.getenv('JW_BROWSER_TOKEN','')
    if len(expected)<32 or not hmac.compare_digest(request.headers.get('authorization',''),'Bearer '+expected):raise HTTPException(401,'采集器鉴权失败')
    from .resource_budget import browser_enabled,heavy_lane,ResourceBusy
    if not browser_enabled():raise HTTPException(503,'癫影浏览器服务已关闭')
    raw=await request.body()
    if len(raw)>65536:raise HTTPException(413,'请求过大')
    q=Query.model_validate_json(raw)
    if lock.locked():raise HTTPException(429,'采集器忙，请稍后重试')
    async with lock:
        if not browser_enabled():raise HTTPException(503,'癫影浏览器服务已关闭')
        try:
            with heavy_lane(416,reclaim_clean_cache=True,browser=True):
                return await asyncio.wait_for(perform(q),75)
        except ResourceBusy as error:raise HTTPException(429,str(error),headers={'Retry-After':'60'}) from None
        except CandidateChanged as error:raise HTTPException(409,{'code':'candidate_changed','message':str(error)}) from None
        except (ValueError,asyncio.TimeoutError) as e:raise HTTPException(409,str(e)[:180] or '页面等待超时，请检查登录或验证') from None
        except Exception:raise HTTPException(409,'页面读取未完成，请检查登录、验证码或站点页面变化；未绕过验证') from None

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='0.0.0.0',port=8087,access_log=False,timeout_graceful_shutdown=78)
