"""Run inside the optional collector against this disposable Lite instance."""
import json
import sys
from playwright.sync_api import sync_playwright
from orchestrator.resource_budget import BROWSER_ARGS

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
        page.screenshot(path=f'/tmp/lite-requests-{width}.png',full_page=True)
    page.get_by_role('button',name='提交求片',exact=True).click()
    page.locator('#editor [name=title]').fill('界面测试电影')
    page.locator('#editor [name=media_id]').fill('456')
    page.locator('#save').click()
    page.locator('#dialog').wait_for(state='hidden')
    page.get_by_text('界面测试电影',exact=True).wait_for()
    for name in ('overview','sites','drives','jobs','storage','security','users','automation'):
        page.goto('http://lite:8080/#'+name)
        page.locator('#content[aria-busy=true]').wait_for(state='detached')
        assert '操作未完成，请查看告警' not in page.locator('#content').inner_text()
    assert not failures,failures
    browser.close()
print('UI_RESPONSIVE_AND_REQUEST_FLOW_OK')
