"""Check real login/navigation/logout on isolated temporary databases."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import httpx
from playwright.sync_api import sync_playwright
from app.auth import AuthStore
from app.engine import Engine
from app.portfolio import breakdown


def main():
    root=Path(__file__).resolve().parents[1]
    artifacts=root/'data/ui-verification';artifacts.mkdir(parents=True,exist_ok=True)
    password='browser-test-password-123'
    origin='http://127.0.0.1:8010'
    with tempfile.TemporaryDirectory() as directory:
        temp=Path(directory)
        AuthStore(temp/'auth.db').configure('test-owner',password)
        environment={**os.environ,'INVESTPILOT_AUTH_ENABLED':'true','INVESTPILOT_AUTH_SECURE_COOKIE':'false',
            'INVESTPILOT_PUBLIC_ORIGIN':origin,'INVESTPILOT_AUTH_DB':str(temp/'auth.db'),
            'INVESTPILOT_DB':str(temp/'paper.db'),
            'NEWS_RSS_URLS':'','TOSS_STREAM_ENABLED':'false'}
        output=(temp/'launcher.log').open('w')
        server=subprocess.Popen([sys.executable,'-m','scripts.start','--no-browser','--port','8010'],
            cwd=root,env=environment,stdout=output,stderr=output)
        try:
            for _ in range(100):
                try:
                    if httpx.get(origin+'/health',trust_env=False).status_code==200:break
                except httpx.ConnectError:pass
                time.sleep(.1)
            for _ in range(50):
                if '플랫폼 준비 완료' in (temp/'launcher.log').read_text():break
                time.sleep(.1)
            log=(temp/'launcher.log').read_text()
            assert origin+'/login' in log and origin+'/allocation' in log
            assert password not in log
            with sync_playwright() as p:
                browser=p.chromium.launch()
                page=browser.new_page(viewport={'width':1440,'height':1000})
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(origin+'/allocation')
                page.wait_for_url('**/login?next=*')
                assert page.request.get(origin+'/api/state').status==401
                page.locator('#username').fill('test-owner');page.locator('#password').fill('wrong')
                page.get_by_role('button',name='로그인 →').click()
                page.wait_for_function("document.getElementById('message').textContent.includes('비밀번호를 확인')")
                page.screenshot(path=str(artifacts/'login-desktop.png'),full_page=True)
                page.set_viewport_size({'width':390,'height':844})
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                page.locator('#show-password').check();assert page.locator('#password').get_attribute('type')=='text'
                page.locator('#show-password').uncheck()
                page.screenshot(path=str(artifacts/'login-mobile.png'),full_page=True)
                page.locator('#password').fill(password);page.get_by_role('button',name='로그인 →').click()
                page.wait_for_url('**/allocation')
                page.wait_for_function("document.querySelector('.auth-bar span')?.textContent==='test-owner'")
                assert page.request.get(origin+'/api/state').status==200
                assert page.request.post(origin+'/api/auth/logout',headers={'Origin':'https://attacker.example'}).status==403
                page.get_by_role('button',name='로그아웃',exact=True).click();page.wait_for_url('**/login')
                assert page.request.get(origin+'/api/state').status==401
                page.goto(origin+'/login?next=https://attacker.example')
                page.locator('#username').fill('test-owner');page.locator('#password').fill(password)
                page.get_by_role('button',name='로그인 →').click();page.wait_for_url(origin+'/')
                page.route('**/api/broker/holdings',lambda route:route.fulfill(json={'items':[{'symbol':'005930','name':'삼성전자','quantity':'1','averagePurchasePrice':'60000','lastPrice':'70000','currency':'KRW','profitLoss':{'rate':'0.1667'}}]}))
                page.route('**/api/broker/breakdown',lambda route:route.fulfill(json=breakdown({'items':[{'symbol':'005930','name':'삼성전자','quantity':'1','averagePurchasePrice':'60000','lastPrice':'70000','currency':'KRW'}]},Engine(temp/'paper.db').categories())))
                for width,label in [(1440,'desktop'),(390,'mobile')]:
                    page.set_viewport_size({'width':width,'height':1000})
                    page.goto(origin + "/")
                    page.wait_for_function("document.getElementById('portfolio-totals').textContent.includes('70,000')")
                    assert page.locator('.workspace-menu a[aria-current="page"]').inner_text()=='내 자산'
                    assert page.locator('#strategy-tools, #paper-area, #history-area, #order').count()==0
                    assert not page.locator('#real-holdings').is_visible()
                    assert not page.locator('#dividend-tax').is_visible()
                    assert page.locator('.workspace-menu a[href^="/lab"]').count()==0
                    assert [a.inner_text() for a in page.locator('.section-nav a').all()]==['내 실제 계좌','배당','뉴스·일정']
                    if width < 961:
                        assert page.locator('.mobile-dock').is_visible()
                        page.locator('.mobile-dock a[href="/#dividend-section"]').click()
                        page.wait_for_function("document.querySelector('.mobile-dock a[aria-current=\"page\"]')?.textContent==='배당'")
                        assert page.locator('.mobile-dock a[aria-current="page"]').inner_text()=='배당'
                        toggle=page.locator('#workspace-toggle')
                        assert not page.locator('#workspace-rail').is_visible()
                        toggle.click()
                        assert toggle.get_attribute('aria-expanded')=='true'
                        assert page.locator('#workspace-rail').is_visible()
                        page.keyboard.press('Shift+Tab')
                        assert page.locator('.workspace-menu a').last.evaluate('(node)=>node===document.activeElement')
                        page.keyboard.press('Escape')
                        assert toggle.get_attribute('aria-expanded')=='false'
                        assert toggle.evaluate('(node)=>node===document.activeElement')
                        toggle.click()
                        page.locator('.workspace-menu a[href="/#dividend-section"]').click()
                        assert toggle.get_attribute('aria-expanded')=='false'
                        assert not page.locator('#workspace-rail').is_visible()
                    else:
                        assert page.locator('#workspace-rail').is_visible()
                        assert not page.locator('#workspace-toggle').is_visible()
                        assert not page.locator('.mobile-dock').is_visible()
                    page.evaluate("window.scrollTo({top:0,behavior:'instant'})")
                    assert page.locator('.workspace-top').bounding_box()['y']==0
                    page.screenshot(path=str(artifacts/f'workspace-{label}.png'),full_page=False)

                    page.locator('.section-nav a[href="#news-area"]').click()
                    assert page.locator('#newslist').is_visible() and page.locator('#market-events-title').is_visible()
                    assert not page.locator('#portfolio-section').is_visible()
                    page.get_by_role('link',name='내 실제 계좌',exact=True).click()
                    page.wait_for_selector('#portfolio-section', state='visible')
                    page.locator('#holdings-detail > summary').click()
                    assert page.locator('#real-holdings').is_visible()
                    page.locator('#portfolio-editor summary').click()
                    page.locator('#category-symbols input[value=\"005930\"]').check()
                    page.locator('#category-name').fill('반도체 테스트')
                    page.locator('#category-save').click()
                    page.wait_for_function("document.getElementById('portfolio-message').textContent.includes('저장했습니다')")
                    assert Engine(temp/'paper.db').categories()['005930']=='반도체 테스트'
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=str(artifacts/f'portfolio-{label}.png'),full_page=True)
                for path in ('/lab','/lab/us','/lab/comparison'):
                    assert page.request.get(origin+path).status==404
                assert not errors,errors
                browser.close()
            print('Real desktop/mobile login, error, visibility toggle, safe redirect, API protection, CSRF and logout: passed')
        finally:
            server.terminate();server.wait(timeout=10);output.close()


if __name__=='__main__':main()
