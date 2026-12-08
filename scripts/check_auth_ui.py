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
            'INVESTPILOT_DB':str(temp/'paper.db'),'INVESTPILOT_AI_DB':str(temp/'ai.db'),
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
            assert origin+'/login' in log and origin+'/lab/comparison' in log
            assert password not in log
            with sync_playwright() as p:
                browser=p.chromium.launch()
                page=browser.new_page(viewport={'width':1440,'height':1000})
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(origin+'/lab/comparison')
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
                page.wait_for_url('**/lab/comparison')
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
                page.route('**/api/history/*',lambda route:route.fulfill(json=[{'price':60000,'at':'2026-10-08T03:00:00+00:00'},{'price':65000,'at':'2026-10-08T06:00:00+00:00'},{'price':70000,'at':'2026-10-08T07:00:00+00:00'}]))
                page.route('**/api/market/quotes',lambda route:route.fulfill(json=[{'symbol':'005930','price':70000,'at':'2026-10-08T07:00:00+00:00'}]))
                for width,label in [(1440,'desktop'),(390,'mobile')]:
                    page.set_viewport_size({'width':width,'height':1000})
                    page.goto(origin + "/")
                    page.wait_for_function("document.getElementById('portfolio-totals').textContent.includes('70,000')")
                    assert page.locator('.workspace-menu a[aria-current="page"]').inner_text()=='내 자산'
                    assert not page.locator('#strategy-tools').is_visible()
                    assert not page.locator('#order').is_visible()
                    assert not page.locator('#real-holdings').is_visible()
                    assert not page.locator('#dividend-tax').is_visible()
                    assert not page.locator('.workspace-menu a[href="/lab"]').is_visible()

                    assert page.evaluate("document.getElementById('real-area').compareDocumentPosition(document.getElementById('paper-area')) & Node.DOCUMENT_POSITION_FOLLOWING")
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

                    page.locator('.section-nav a[href="#history-area"]').click()
                    assert page.get_by_role('heading', name='가상 주문 기록').is_visible()
                    assert not page.locator('#portfolio-section').is_visible()
                    assert not page.locator('#dividend-section').is_visible()
                    page.locator('.section-nav a[href="#news-area"]').click()
                    assert page.locator('#news').is_visible()
                    assert not page.locator('#history-area').is_visible()
                    page.locator('.section-nav a[href="#paper-area"]').click()
                    assert page.locator('#order').is_visible()
                    assert not page.locator('#news').is_visible()
                    page.go_back()
                    page.wait_for_selector('#news', state='visible')
                    page.goto(origin+'/#paper-area')
                    page.wait_for_selector('#stock-search',state='visible')
                    assert page.locator('.section-nav a[aria-current="page"]').inner_text() == '모의투자'
                    page.wait_for_function("document.getElementById('live-prices').textContent.includes('삼성전자')")
                    assert '삼성전자' in page.locator('#live-prices').inner_text()
                    assert '005930' not in page.locator('#live-prices').inner_text()
                    assert page.locator('.quote-card').count()==6
                    page.locator('#stock-search').fill('삼성')
                    assert page.locator('.quote-card').count()==1
                    page.locator('#stock-search').fill('')
                    page.locator('#theme-filter').select_option('사이버보안')
                    assert page.locator('.quote-card').count()==3
                    page.locator('#theme-filter').select_option('')
                    page.get_by_role('button',name='안랩 모의 주문 선택',exact=True).click()
                    assert page.locator('#order select[name=symbol]').input_value()=='053800'
                    page.wait_for_function("document.getElementById('selected-stock').textContent.includes('안랩')")
                    assert page.locator('#cash').inner_text()=='1,000,000원'
                    page.wait_for_function("document.querySelectorAll('#chart circle').length===3")
                    assert 'KRW' in page.locator('#chart').text_content() and '한국시간' in page.locator('#chart').text_content()
                    coords=page.locator('#chart circle').evaluate_all('(nodes)=>nodes.map(n=>Number(n.getAttribute("cx")))')
                    assert abs((coords[1]-coords[0])/(coords[2]-coords[1])-3)<.01

                    page.locator('#paper-source').select_option('toss_live')
                    page.locator('#source-save').click()
                    page.wait_for_function("document.getElementById('message').textContent.includes('소스를 저장')")
                    assert page.request.get(origin+'/api/state').json()['price_source']=='toss_live'
                    page.get_by_role('link',name='내 실제 계좌',exact=True).click()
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
                for width,label in [(1440,'desktop'),(390,'mobile')]:
                    page.unroute('**/api/experiments/ai/state')
                    page.set_viewport_size({'width':width,'height':1000})
                    page.goto(origin+'/lab')
                    assert page.locator('.lab-targets li').count() == 1
                    assert page.locator('.lab-targets').inner_text().startswith('삼성전자')
                    assert page.locator('input:visible, textarea:visible').count() == 0
                    assert page.locator('.lab-progress li').count() == 4
                    page.wait_for_function("document.getElementById('learning-status').textContent.includes('가중치 학습 미실행')")
                    page.wait_for_function("document.getElementById('lab-permission').textContent !== '확인 중…'")
                    if page.locator('#ai-pause').is_visible():
                        page.locator('#ai-pause').click()
                        page.locator('#ai-unpause').wait_for(state='visible')
                    page.locator('#ai-unpause').click()
                    page.wait_for_function("document.getElementById('ai-result').textContent.includes('정지를 해제')")
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    state=page.request.get(origin+'/api/experiments/ai/state').json()
                    state['wallet']['history']=[{'model':'qwen3:4b','at':'2026-10-08T10:10:37+00:00','source':'toss_live','decision':{'action':'hold','down_pct':100,'up_pct':0,'flat_pct':0,'reason':'가격 이력 부족','risks':'자료 없음'},'fill':{'status':'no_trade'},'context':{'indicators':{'target':{'available':False}}}}]
                    page.route('**/api/experiments/ai/state',lambda route:route.fulfill(json=state))
                    page.reload()
                    page.wait_for_function("document.getElementById('lab-probability').textContent.includes('표시하지 않습니다')")
                    assert '100%' not in page.locator('#lab-probability').inner_text()
                    assert '대기' in page.locator('#lab-latest').inner_text()
                    assert page.locator('input:visible, textarea:visible').count() == 0
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=str(artifacts/f'lab-{label}.png'),full_page=True)
                    page.goto(origin+'/lab/us')
                    page.wait_for_function("!document.getElementById('control').disabled")
                    assert page.locator('input:visible, textarea:visible').count()==0
                    assert '엔비디아' in page.locator('main').inner_text()
                    if '정지' in page.locator('#control').inner_text():
                        page.locator('#control').click()
                        page.wait_for_function("document.getElementById('status').textContent.includes('정지 중')")
                    page.locator('#control').click()
                    page.wait_for_function("document.getElementById('status').textContent.includes('준비 완료')")
                    assert page.request.get(origin+'/api/experiments/us/state').json()['wallet']['paused']==0
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=str(artifacts/f'us-lab-{label}.png'),full_page=True)
                    page.locator('#control').click()
                    page.wait_for_function("document.getElementById('status').textContent.includes('정지 중')")
                    assert not errors,errors
                browser.close()
            print('Real desktop/mobile login, error, visibility toggle, safe redirect, API protection, CSRF and logout: passed')
        finally:
            server.terminate();server.wait(timeout=10);output.close()


if __name__=='__main__':main()
