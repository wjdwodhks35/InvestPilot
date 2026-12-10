"""Exercise owner settings at desktop/mobile sizes with synthetic credentials."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import httpx
from cryptography.fernet import Fernet
from playwright.sync_api import sync_playwright
from app.auth import AuthStore


def check_telegram(page,artifacts,label):
    """Token -> one bot message -> chat found, with the Telegram API mocked at our routes."""
    base={'source':'unconfigured','enabled':False,'storage_ready':True,'storage_error':None,'token_saved':False,
          'chat_saved':False,'waiting_for_message':False,'bot_username':'','bot_link':'','chat_label':''}
    waiting={**base,'token_saved':True,'waiting_for_message':True,'bot_username':'synthetic_bot','bot_link':'https://t.me/synthetic_bot'}
    connected={**waiting,'source':'saved','enabled':True,'chat_saved':True,'waiting_for_message':False,'chat_label':'테스트 사용자'}
    state={'status':base,'detects':0,'sent':[]}
    def handle(route):
        request=route.request;state['sent'].append(request.post_data or '')
        if request.method=='PUT': state['status']=waiting
        elif request.method=='DELETE': state['status']=base
        route.fulfill(json=state['status'])
    def detect(route):
        state['detects']+=1
        if state['detects']>=2: state['status']=connected
        route.fulfill(json={'found':state['status'] is connected,**state['status']})
    page.route('**/api/settings/telegram',handle)
    page.route('**/api/settings/telegram/detect',detect)
    page.route('**/api/settings/telegram/test',lambda route:route.fulfill(json={'ok':True,'message':'테스트 메시지를 보냈습니다.'}))
    page.reload()
    page.wait_for_function("document.getElementById('tg-status').textContent.includes('연결 안 됨')")
    assert page.locator('#telegram').is_visible() and page.locator('#tg-test').is_disabled()
    page.locator('#tg-token').fill('123456789:synthetic-token-synthetic-token-xx')
    page.get_by_role('button',name='토큰 저장',exact=True).click()
    page.wait_for_function("document.getElementById('tg-message').textContent.includes('메시지를 한 번 보내세요')")
    assert page.locator('#tg-token').input_value()==''
    assert page.locator('#tg-bot-link').get_attribute('href')=='https://t.me/synthetic_bot'
    assert page.locator('#tg-wait').is_visible()
    page.screenshot(path=str(artifacts/f'settings-telegram-waiting-{label}.png'),full_page=True)
    page.wait_for_function("document.getElementById('tg-message').textContent.includes('채팅을 연결했습니다')",timeout=15000)
    assert page.locator('#tg-status').inner_text().startswith('알림 연결됨 · 테스트 사용자')
    assert not page.locator('#tg-wait').is_visible() and page.locator('#tg-test').is_enabled()
    page.get_by_role('button',name='테스트 메시지',exact=True).click()
    page.wait_for_function("document.getElementById('tg-message').textContent.includes('테스트 메시지를 보냈습니다')")
    assert 'synthetic-token' not in page.locator('body').inner_text()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(artifacts/f'settings-telegram-{label}.png'),full_page=True)
    page.once('dialog',lambda dialog:dialog.accept())
    page.get_by_role('button',name='텔레그램 연결 해제',exact=True).click()
    page.wait_for_function("document.getElementById('tg-message').textContent.includes('해제했습니다')")
    page.unroute('**/api/settings/telegram');page.unroute('**/api/settings/telegram/detect');page.unroute('**/api/settings/telegram/test')


def check_market_data(page,artifacts,label):
    """Save KRX/KIS keys through the real API; the provider test is mocked."""
    page.reload();page.wait_for_function("document.getElementById('md-status').textContent.includes('키 3개')")
    assert page.locator('#md-test').is_disabled() and page.locator('#md-disconnect').is_disabled()
    assert page.locator('#md-krx-link').get_attribute('href')=='https://openapi.krx.co.kr/'
    assert page.locator('#md-kis-link').get_attribute('href')=='https://apiportal.koreainvestment.com/'
    assert page.locator('#md-krx-link').is_visible() and page.locator('#md-kis-link').is_visible()
    page.locator('#md-krx').fill('synthetic-krx');page.locator('#md-kis-key').fill('synthetic-kis')
    page.locator('#md-kis-secret').fill('synthetic-kis-secret')
    page.get_by_role('button',name='키 저장',exact=True).click()
    page.wait_for_function("document.getElementById('md-message').textContent.includes('저장했습니다')")
    page.wait_for_function("document.getElementById('md-status').textContent.includes('수급 기반 후보 켜짐')")
    assert page.locator('#md-krx').input_value()=='' and 'synthetic-kis-secret' not in page.locator('body').inner_text()
    assert '화면에 저장됨' in page.locator('#md-kis-secret').get_attribute('placeholder')
    page.route('**/api/settings/market-data/test',lambda route:route.fulfill(json={
        'results':{'krx':{'ok':True,'message':'KRX 일별매매정보 2026-12-09 조회 성공'},'kis':{'ok':True,'message':'한국투자증권 접근 토큰 발급 성공'}},
        'storage_ready':True,'storage_error':None,'keys':{'krx_api_key':'settings','kis_app_key':'settings','kis_app_secret':'settings'},
        'configured':True,'source':'settings','scan_at':None,'candidates':None,'scan_running':False,'scan_error':None}))
    page.get_by_role('button',name='수급 키 테스트',exact=True).click()
    page.wait_for_function("document.getElementById('md-message').textContent.includes('토큰 발급 성공')")
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#market-data').screenshot(path=str(artifacts/f'settings-market-data-{label}.png'))
    page.unroute('**/api/settings/market-data/test')
    page.once('dialog',lambda dialog:dialog.accept())
    page.get_by_role('button',name='저장한 키 삭제',exact=True).click()
    page.wait_for_function("document.getElementById('md-message').textContent.includes('삭제했습니다')")
    assert page.locator('#md-disconnect').is_disabled()


def main():
    root=Path(__file__).resolve().parents[1]
    artifacts=root/'data/ui-verification';artifacts.mkdir(parents=True,exist_ok=True)
    origin='http://127.0.0.1:8012'
    with tempfile.TemporaryDirectory() as folder:
        temp=Path(folder);password='browser-settings-test-123'
        AuthStore(temp/'auth.db',database_url='').configure('owner',password)
        env={**os.environ,'INVESTPILOT_DATABASE_URL':'','INVESTPILOT_AUTH_ENABLED':'true',
            'INVESTPILOT_AUTH_SECURE_COOKIE':'false','INVESTPILOT_PUBLIC_ORIGIN':origin,
            'INVESTPILOT_AUTH_DB':str(temp/'auth.db'),'INVESTPILOT_DB':str(temp/'paper.db'),
            'INVESTPILOT_AI_DB':str(temp/'ai.db'),'INVESTPILOT_DATA_DIR':str(temp),
            'INVESTPILOT_SETTINGS_KEY':Fernet.generate_key().decode(),
            'TOSS_CLIENT_ID':'','TOSS_CLIENT_SECRET':'','KRX_API_KEY':'','KIS_APP_KEY':'','KIS_APP_SECRET':'','TOSS_STREAM_ENABLED':'false','NEWS_RSS_URLS':''}
        with (temp/'server.log').open('w') as log:
            server=subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--port','8012'],cwd=root,env=env,stdout=log,stderr=log)
            try:
                for _ in range(100):
                    try:
                        if httpx.get(origin+'/health',trust_env=False).status_code==200: break
                    except httpx.ConnectError: pass
                    time.sleep(.1)
                with sync_playwright() as p:
                    browser=p.chromium.launch();page=browser.new_page()
                    errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                    page.goto(origin+'/settings');page.wait_for_url('**/login?next=*')
                    page.locator('#username').fill('owner');page.locator('#password').fill(password)
                    page.get_by_role('button',name='로그인 →').click();page.wait_for_url('**/settings')
                    for width,height,label in [(1440,1000,'desktop'),(390,844,'mobile')]:
                        page.set_viewport_size({'width':width,'height':height})
                        page.route('**/api/settings/outbound-ip',lambda route:route.fulfill(json={'ip':'74.220.50.12','checked_at':1700000000,'fixed':False}))
                        page.get_by_role('button',name='서버 발신 IP 확인',exact=True).click()
                        page.wait_for_function("document.getElementById('ip-result').textContent.includes('74.220.50.12')")
                        assert page.locator('#copy-ip').is_visible()
                        page.locator('#client-id').fill('synthetic-client')
                        page.locator('#client-secret').fill('synthetic-secret')
                        page.locator('#account-seq').fill('synthetic-account')
                        page.get_by_role('button',name='저장',exact=True).click()
                        page.wait_for_function("document.getElementById('message').textContent.includes('저장했습니다')")
                        assert page.locator('#client-secret').input_value()==''
                        assert page.locator('#account-seq').input_value()==''
                        assert 'synthetic-secret' not in page.locator('body').inner_text()
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        page.route('**/api/broker/accounts',lambda route:route.fulfill(json=[{'account_seq':'synthetic-selected','account_type':'test'}]))
                        page.get_by_role('button',name='계좌 불러오기',exact=True).click()
                        page.wait_for_function("document.getElementById('accounts').options.length===2")
                        page.locator('#accounts').select_option('synthetic-selected')
                        assert page.locator('#account-seq').input_value()=='synthetic-selected'
                        page.locator('#client-id').fill('')
                        page.get_by_role('button',name='저장',exact=True).click()
                        page.wait_for_function("document.getElementById('account-seq').value===''")
                        page.route('**/api/settings/toss/test',lambda route:route.fulfill(json={'ok':True,'message':'테스트 인증 성공'}))
                        page.get_by_role('button',name='연결 테스트',exact=True).click()
                        page.wait_for_function("document.getElementById('message').textContent==='테스트 인증 성공'")
                        page.screenshot(path=str(artifacts/f'settings-{label}.png'),full_page=True)
                        page.once('dialog',lambda dialog:dialog.accept())
                        page.get_by_role('button',name='연결 해제',exact=True).click()
                        page.wait_for_function("document.getElementById('message').textContent.includes('해제했습니다')")
                        page.reload();page.wait_for_function("document.getElementById('status').textContent.includes('인증정보 미설정')")
                        page.locator('main section details > summary').click()
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        page.route('**/api/settings/toss',lambda route:route.fulfill(json={'configured':True,'config_source':'environment','storage_ready':False,'storage_error':None,'client_id_set':True,'client_secret_set':True,'account_set':False,'stream_enabled':False,'connected':False}))
                        page.reload()
                        page.wait_for_function("document.getElementById('status').textContent.includes('서버 환경설정')")
                        page.wait_for_function("document.getElementById('accounts').options.length===2")
                        assert page.locator('#save').is_disabled()
                        assert page.locator('#test').is_enabled()
                        assert page.locator('#load-accounts').is_enabled()
                        assert page.locator('#client-id').input_value()=='' and page.locator('#client-secret').input_value()==''
                        page.locator('#test').click()
                        page.wait_for_function("document.getElementById('message').textContent==='테스트 인증 성공'")
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        page.screenshot(path=str(artifacts/f'settings-env-{label}.png'),full_page=True)
                        page.unroute('**/api/settings/toss')
                        page.reload()
                        page.wait_for_function("document.getElementById('status').textContent.includes('인증정보 미설정')")
                    for width,height,label in [(1440,1000,'desktop'),(390,844,'mobile')]:
                        page.set_viewport_size({'width':width,'height':height})
                        check_telegram(page,artifacts,label)
                        check_market_data(page,artifacts,label)
                    page.locator('#new-username').fill('second-ui')
                    page.locator('#new-password').fill('synthetic-second-password-123')
                    page.get_by_role('button',name='계정 추가',exact=True).click()
                    page.wait_for_function("document.getElementById('user-message').textContent.includes('추가했습니다')")
                    assert page.locator('#new-password').input_value()==''
                    assert not errors,errors
                    browser.close()
                print('Settings desktop/mobile interactions passed (synthetic broker test).')
            finally:
                server.terminate();server.wait(timeout=10)


if __name__=='__main__': main()
