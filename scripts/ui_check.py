"""Run inside the optional collector against this disposable Lite instance."""
import json
import sys
from urllib.parse import parse_qs, urlsplit
from playwright.sync_api import sync_playwright
from orchestrator.resource_budget import BROWSER_ARGS

def verify_refresh(page,name,*,partial=False):
    page.wait_for_function("""name => {
        const panel=document.querySelector('#content')
        return panel.dataset.view===name && !panel.hasAttribute('aria-busy')
    }""",arg=name)
    page.locator('#refresh').click()
    page.wait_for_function("""() => !document.querySelector('#refresh').disabled &&
        !document.querySelector('#content').hasAttribute('aria-busy')""")
    expected='部分内容暂未更新' if partial else '已刷新'
    assert expected in page.locator('#toast').text_content(),name
    assert not page.locator('#content [data-panel][aria-busy=true]').count(),name


def verify_partial_refresh(page):
    def unavailable(route):
        route.fulfill(status=503,json={'detail':'临时不可用（界面测试）'})

    for endpoint,views in [('system/status',('sites','system','gateway')),('lite/emby/users',('users',))]:
        pattern='**/api/'+endpoint
        page.route(pattern,unavailable)
        try:
            for name in views:
                page.goto('http://lite:8080/#'+name)
                verify_refresh(page,name,partial=True)
                assert '临时不可用（界面测试）' in page.locator('#content [role=alert]').first.inner_text(),name
                if name=='sites':
                    assert '浏览器状态暂不可读' in page.locator('#content').inner_text()
                if name=='gateway':
                    assert not page.locator('[data-action=domain]').count()
                    page.locator('[data-action=playback-startup]').click()
                    page.locator('#cancel').click()
        finally:
            page.unroute(pattern,unavailable)
        page.locator('#content [data-action=retry-page]').click()
        page.locator('#content [data-action=retry-page]').wait_for(state='detached')
        verify_refresh(page,views[-1])


def verify_paging(page):
    """Exercise the mounted list and nested batch pager without scheduling real jobs."""
    posts=[]
    def fixture(route):
        url=urlsplit(route.request.url)
        args=parse_qs(url.query)
        number=int(args.get('page',['1'])[0])
        data={'page':number,'page_size':30,'total':1001,'items':[]}
        if url.path=='/api/jobs':
            data['items']=[dict(id=str(number),title='任务'+str(number),state='completed',progress=100)]
        elif url.path=='/api/resources':
            cases=[dict(subtitle_priority=n) for n in (-1,0,1,2)]+[
                dict(subtitle_state='completed'),dict(subtitle_state='failed'),
                dict(subtitle_state='completed',labels={'subtitles':{'a':{'source_path':'/a.srt'}}})]
            for i,case in enumerate(cases):
                key=f'{number}-{i}'
                data['items'].append(dict(id=key,path='/'+key+'.mkv',available=True,imported=True,
                    connector_id='drive',labels={},subtitle_enabled=True,subtitle_state='queued')|case)
        elif url.path=='/api/resources/automation':
            data['items']=[dict(id='example',state='completed',cursor=80,total=80)]
        elif url.path=='/api/resources/automation/example':
            data.update(result_total=80,total=80,cursor=80,items=[dict(path='结果'+str(number),state='completed')])
        elif url.path=='/api/resources/subtitles':
            posts.append(route.request.post_data_json)
            data={'ok':True}
        else:
            return route.fallback()
        route.fulfill(json=data)

    page.route('**/api/**',fixture)
    original=page.viewport_size
    try:
        # Discard the previous navigation snapshots before applying the fixture.
        page.goto('about:blank')
        page.goto('http://lite:8080/#jobs')
        pager=page.locator('#content .record-pager')
        field=pager.get_by_role('spinbutton',name='跳转页码',exact=False)
        page.locator('#query').fill('任务')
        page.locator('#state').select_option('completed')
        page.locator('#content:not([aria-busy])[data-filtered=yes] [data-row-select]').first.check()
        for invalid in ('','0','1.5','35'):
            field.fill(invalid)
            field.press('Enter')
            assert field.evaluate('el=>!el.validity.valid')
        field.fill('34')
        with page.expect_request('**/api/jobs?page=34&q=*&state=completed') as request:
            field.press('Enter')
        assert parse_qs(urlsplit(request.value.url).query)['q']==['任务']
        page.locator('#content [data-current="34"]').wait_for()
        assert pager.get_by_text('下一页').is_disabled()
        assert '已选 1 项' in page.locator('[data-selected-count]').inner_text()
        page.set_viewport_size({'width':360,'height':800})
        page.goto('http://lite:8080/#resources')
        page.locator('#content[data-view=resources] [data-current="1"]').wait_for()
        for text in ('旧记录待核对字幕索引','等待扫描字幕目录','外挂字幕已匹配，等待同步','已预约重新检查字幕',
                     '同目录索引已核对，未匹配到外挂字幕','字幕同步失败','已保存外挂字幕 1 个文件'):
            page.get_by_text(text,exact=True).wait_for()
        page.locator('[data-row-select]').first.check()
        field.fill('17')
        pager.get_by_text('跳转',exact=True).click()
        page.locator('#content [data-current="17"]').wait_for()
        page.locator('[data-row-select]').first.check()
        assert page.evaluate('document.documentElement.scrollWidth<=window.innerWidth')
        page.locator('[data-action=resource-batch-result]').first.click()
        inner=page.locator('#dialog .record-pager')
        inner.locator('input').fill('3')
        inner.locator('input').press('Enter')
        page.locator('#dialog').get_by_text('结果3',exact=True).wait_for()
        assert pager.get_attribute('data-current')=='17'
        assert inner.evaluate('el=>el.scrollWidth<=el.clientWidth')
        page.locator('#cancel').click()
        page.locator('[data-action=resource-batch]').click()
        page.locator('#editor [name=resource_action]').select_option('subtitles')
        assert page.locator('#editor [name=all_pending]').is_disabled()
        page.locator('#editor [name=confirm]').check()
        page.locator('#save').click()
        page.locator('#dialog').wait_for(state='hidden')
        assert posts==[{'ids':['1-0','17-0']}]
        page.locator('#state').select_option('imported')
        page.locator('[data-resource-scope=imported]').wait_for()
        page.locator('[data-row-select]').last.check()
        page.locator('[data-action=resource-batch]').click()
        page.locator('#editor [name=resource_action]').select_option('subtitles')
        page.locator('#editor [name=confirm]').check()
        page.locator('#save').click()
        page.locator('#dialog').wait_for(state='hidden')
        assert posts[-1]=={'ids':['1-6']}
    finally:
        page.unroute('**/api/**',fixture)
        page.set_viewport_size(original)


def verify_search_and_logout(page):
    page.route('**/api/lite/discovery?*',lambda route:route.fulfill(json={'items':[]}))
    page.goto('http://lite:8080/#search')
    form=page.locator('#title-discovery')
    form.locator('[name=q]').fill('剧集测试')
    form.locator('[name=kind]').select_option('tv')
    form.locator('button').click()
    page.locator('#title-results p').wait_for()
    page.goto('http://lite:8080/#requests')
    page.locator('#content [data-action=request]').first.wait_for()
    page.goto('http://lite:8080/#search')
    page.locator('#title-results p').wait_for()
    assert form.locator('[name=kind]').input_value()=='tv'
    page.locator('#global-search input').fill('全局测试')
    page.locator('#global-search input').press('Enter')
    assert form.locator('[name=kind]').input_value()=='all'
    assert form.locator('[name=q]').input_value()=='全局测试'
    page.route('**/api/lite/logout',lambda route:route.fulfill(status=503,json={'detail':'退出失败'}))
    page.locator('#logout').click()
    for attempt in range(2):
        if attempt:
            page.reload()
        page.get_by_role('button',name='重试退出').wait_for()
        assert page.locator('#shell').is_hidden()
        assert not page.locator('#content').text_content()


credentials=json.load(sys.stdin)
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path='/usr/bin/chromium',headless=False,chromium_sandbox=True,args=BROWSER_ARGS)
    page=browser.new_page(viewport={'width':1440,'height':1000})
    failures=[]
    page.on('pageerror',lambda e:failures.append(str(e)))
    page.goto('http://lite:8080')
    page.locator('#login-form [name=username]').fill('admin')
    page.locator('#login-form [name=password]').fill(credentials['password'])
    page.locator('#login-form button[type=submit],#login-form button.primary').click()
    page.locator('#shell').wait_for(state='visible')
    for width in (360,768,1440):
        page.set_viewport_size({'width':width,'height':1000})
        page.goto('http://lite:8080/#requests')
        page.get_by_role('button',name='提交求片',exact=True).wait_for()
        assert page.evaluate('document.documentElement.scrollWidth<=window.innerWidth'),f'horizontal overflow {width}'
        if width<=900:
            assert page.locator('#mobile-nav a:visible').count()==5
            assert not page.locator('#mobile-nav a[href="#security"]').is_visible()
            menu=page.locator('#menu-toggle')
            assert menu.get_attribute('aria-label')=='打开导航'
            menu.click()
            page.get_by_role('navigation',name='主导航').get_by_role('link',name='求片',exact=True).click()
            assert menu.get_attribute('aria-expanded')=='false'
        if width==360:
            assert page.locator('tbody .media-main-cell .media-cell').first.is_visible()
            assert page.locator('tbody td.media-main-cell').first.evaluate(
                '(cell) => cell.offsetWidth >= cell.closest("tr").clientWidth - 32'), 'mobile title must fill the row'
            assert page.locator('tbody .mobile-record-detail').first.is_visible(), 'mobile status summary must remain visible'
            assert all(not cell.is_visible() for cell in page.locator('tbody td.desktop-data').all())
            assert page.get_by_role('button',name='选择来源并执行',exact=True).first.evaluate(
                "(el) => el.scrollWidth <= el.clientWidth")
            page.set_viewport_size({'width':360,'height':430})
            page.get_by_role('button',name='详情',exact=True).first.click()
            close=page.locator('#cancel')
            assert close.evaluate('''button => {
                const b=button.getBoundingClientRect();
                const d=button.closest('dialog').getBoundingClientRect();
                return b.top>=d.top && b.bottom<d.bottom && b.bottom<=window.innerHeight;
            }'''), 'mobile drawer action must stay inside the viewport'
            close.click()
            page.set_viewport_size({'width':360,'height':1000})
        page.screenshot(path=f'/tmp/lite-requests-{width}.png',full_page=True)
    page.get_by_role('button',name='提交求片',exact=True).click()
    page.locator('#editor [name=title]').fill('界面测试电影')
    assert page.get_by_label('查找资料源').is_visible()
    page.locator('#editor .manual-identity summary').click()
    page.locator('#editor [name=media_id]').fill('456')
    page.locator('#save').click()
    page.locator('#dialog').wait_for(state='hidden')
    page.get_by_text('界面测试电影',exact=True).wait_for()
    assert page.locator('#nav a').evaluate_all('(links)=>new Set(links.map(link=>link.hash)).size===links.length && links.length===21')
    for name in ('overview','requests','sites','drives','jobs','storage','security','users','automation','emby',
                 'downloaders','feeds','subscriptions','search','resources','shares','metadata','gateway',
                 'libraries','audit','system'):
        page.goto('http://lite:8080/#'+name)
        verify_refresh(page,name)
        assert '暂未完成' not in page.locator('#content').inner_text(),name
        if name=='overview':
            page.locator('#page-title').click()
            page.keyboard.press('/')
            assert page.locator('#global-search input').evaluate("el=>el===document.activeElement")
            page.screenshot(path='/tmp/lite-overview-1440.png',full_page=True)
        if name=='requests':
            page.locator('#query').fill('工作台筛选测试')
            page.locator('#clear-filters').click()
            assert page.locator('#query').input_value()==''
        if name=='security':
            page.get_by_role('button',name='生成恢复码',exact=True).click()
            page.locator('#editor [name=password]').fill(credentials['password'])
            page.locator('#save').click()
            page.locator('#revealed-recovery-code').wait_for()
            assert page.locator('#revealed-recovery-code code').inner_text()
            page.locator('#cancel').click()
        if name=='subscriptions':
            page.get_by_role('button',name='默认下载方式',exact=True).click()
            page.get_by_text('执行方式同时应用于当前追新范围内尚未开始下载的任务；立即检查不会改变执行方式。',exact=True).wait_for()
            page.locator('#cancel').click()
    page.get_by_role('heading',name='癫影浏览器',exact=True).wait_for()
    page.get_by_role('button',name='关闭浏览器',exact=True).wait_for()
    page.screenshot(path='/tmp/lite-browser-settings-1440.png',full_page=True)
    page.get_by_role('button',name='关闭浏览器',exact=True).click()
    page.get_by_role('dialog').get_by_text('停止接收新采集。',exact=False).wait_for()
    page.locator('#cancel').click()
    verify_paging(page)
    verify_partial_refresh(page)
    verify_search_and_logout(page)
    page.unroute('**/api/lite/logout')
    page.get_by_role('button',name='重试退出').click()
    page.locator('#login-form').wait_for()
    assert not any(cookie['name'] in ('jw_admin','jw_member') for cookie in page.context.cookies())
    # Release the admin renderer and snapshots before opening the independent
    # household session in the same resource-limited collector sandbox.
    page.close()
    browser.close()
    assert not failures,failures
    browser=p.chromium.launch(executable_path='/usr/bin/chromium',headless=False,chromium_sandbox=True,args=BROWSER_ARGS)
    member=browser.new_page(viewport={'width':360,'height':900})
    member.on('pageerror',lambda e:failures.append(str(e)))
    member.goto('http://lite:8080')
    member.locator('#login-form [name=username]').fill('household')
    member.locator('#login-form [name=password]').fill('isolated-household-test-password')
    member.locator('#login-form button.primary').click()
    member.locator('.family-hero').wait_for()
    assert member.locator('#nav a').evaluate_all('(links)=>new Set(links.map(link=>link.hash)).size===5 && links.length===5')
    assert member.locator('#mobile-nav a:visible').count()==5
    assert member.locator('#mobile-nav a[href="#gateway"]').is_visible()
    assert not member.locator('#mobile-nav a[href="#jobs"]').is_visible()
    assert member.locator('#avatar').get_attribute('href')=='#security'
    for name in ('requests','search','gateway','security','overview'):
        member.goto('http://lite:8080/#'+name)
        verify_refresh(member,name)
        assert member.evaluate('document.documentElement.scrollWidth<=window.innerWidth'),name
    assert '主机预算' not in member.locator('#description').inner_text()
    assert member.locator('.family-metrics').is_visible()
    assert member.locator('.family-metric').first.get_by_text('已入库资源',exact=True).is_visible()
    assert len(set(member.locator('.family-dashboard > .card').evaluate_all('(cards) => cards.map(x => x.offsetHeight)')))==1
    member.screenshot(path='/tmp/lite-household-360.png',full_page=True)
    member.set_viewport_size({'width':1440,'height':1000})
    assert member.locator('.family-dashboard').evaluate('''grid => {
        const bottom=grid.getBoundingClientRect().bottom;
        const last=grid.closest('main').querySelector('footer').getBoundingClientRect();
        return Math.abs(last.top-bottom)<3 && last.bottom>=window.innerHeight-24;
    }'''), 'desktop panels must reach the footer'
    member.screenshot(path='/tmp/lite-household-1440.png',full_page=True)
    member.locator('#avatar').click()
    member.get_by_role('button',name='查看恢复码',exact=True).click()
    member.locator('#editor [name=password]').fill('isolated-household-test-password')
    member.locator('#save').click()
    member.locator('#revealed-recovery-code code').wait_for()
    assert member.locator('#revealed-recovery-code code').inner_text()
    member.close()
    assert not failures,failures
    browser.close()
print('UI_RESPONSIVE_AND_REQUEST_FLOW_OK')
