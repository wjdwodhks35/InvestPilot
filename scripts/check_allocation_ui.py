"""Drive the allocation and paper-trading page with a fake Toss broker at desktop and mobile widths.
Never talks to the real Toss API; any order call fails the check."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PORT = 8017


def serve():
    import uvicorn
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.test_allocation_paper import PaperBroker
    from tests.test_strategy_paper import FakeNaver
    from app import main, real_orders, strategy_paper

    class Broker(PaperBroker):
        def price_of(self, symbol):
            return self.prices.get(symbol) or "10000"
    strategy_paper.make_naver = FakeNaver
    fake = Broker()
    fake.quote_time = None  # quotes stamped with the real clock
    owner = main.broker_accounts.get("owner")["broker"]
    owner.account = "1"

    async def trade(*args, **kwargs):
        raise AssertionError("order API reached")
    owner.read, owner.trade = fake.read, trade
    real_orders.order_window = lambda now: True  # fill paper orders outside market hours
    uvicorn.run(main.app, host="127.0.0.1", port=PORT, log_level="warning")


def main():
    if "--serve" in sys.argv:
        serve(); return
    import httpx
    from playwright.sync_api import sync_playwright
    root = Path(__file__).resolve().parents[1]
    artifacts = root / "data/ui-verification"; artifacts.mkdir(parents=True, exist_ok=True)
    origin = f"http://127.0.0.1:{PORT}"
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder)
        env = {**os.environ, "INVESTPILOT_DATABASE_URL": "", "INVESTPILOT_AUTH_ENABLED": "false",
               "INVESTPILOT_DB": str(temp / "paper.db"),
               "INVESTPILOT_AUTH_DB": str(temp / "auth.db"), "INVESTPILOT_DATA_DIR": str(temp),
               "INVESTPILOT_REAL_ORDERS": "false", "INVESTPILOT_AUTO_REBALANCE": "false", "TOSS_CLIENT_ID": "",
               "TOSS_CLIENT_SECRET": "", "TOSS_ACCOUNT_SEQ": "", "TOSS_STREAM_ENABLED": "false", "NEWS_RSS_URLS": "",
               "OPENAI_API_KEY": "", "INVESTPILOT_MCP_ENABLED": "false", "INVESTPILOT_COLLECTION_ENABLED": "false",
               "TELEGRAM_BOT_TOKEN": "", "INVESTPILOT_KEEP_AWAKE": "false"}
        with (temp / "server.log").open("w") as log:
            server = subprocess.Popen([sys.executable, "-m", "scripts.check_allocation_ui", "--serve"],
                                      cwd=root, env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    try:
                        if httpx.get(origin + "/health", trust_env=False).status_code == 200:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(.1)
                with sync_playwright() as p:
                    browser = p.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM") or None)
                    for width, height, label in [(1280, 1000, "desktop"), (390, 844, "mobile")]:
                        page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=2)
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))
                        page.on("dialog", lambda d: d.accept())
                        page.goto(origin + "/allocation")
                        page.wait_for_selector(".al-question")
                        for name, index in [("horizon", 2), ("loss", 2), ("goal", 2), ("experience", 1), ("income", 2)]:
                            page.locator(f"input[name={name}][value='{index}']").check()
                        page.get_by_role("button", name="추천 받기").click()
                        page.wait_for_selector("#al-recommendation:not([hidden])")
                        assert "중립형" in page.locator("#al-recommendation").inner_text()
                        assert page.locator("#al-total").inner_text().startswith("합계 100%")
                        page.screenshot(path=str(artifacts / f"allocation-survey-{label}.png"), full_page=True)
                        page.get_by_role("button", name="배분 저장").click()
                        page.wait_for_function("document.querySelector('#al-message').textContent.includes('저장했습니다')")
                        page.get_by_role("button", name="실계좌 리밸런싱 목표로 적용…").click()
                        page.wait_for_function("document.querySelector('#al-applied').textContent.includes('적용됨')")
                        page.get_by_role("button", name="토스 계좌 비중 점검").click()
                        page.wait_for_selector("#al-check-result:not([hidden]) .al-due")
                        assert "리밸런싱 필요" in page.locator("#al-check-result").inner_text()
                        if not page.locator("#al-start-box").evaluate("d => d.open"):
                            page.locator("#al-start-summary").click()   # second viewport: reset the paper account
                        page.locator("#al-start-button").click()
                        page.wait_for_function("document.querySelector('#al-message').textContent.includes('시작했습니다')")
                        page.wait_for_selector("#al-paper:not([hidden])")
                        page.get_by_role("button", name="모의 리밸런싱 실행").click()
                        page.wait_for_function("document.querySelector('#al-message').textContent.includes('모의 체결')")
                        assert page.locator("#al-holdings tr").count() == 3
                        page.locator("#al-options [name=use_limits]").check()
                        page.locator("#al-options [name=auto]").check()
                        page.get_by_role("button", name="설정 저장").click()
                        page.wait_for_function("document.querySelector('#al-paper-chip').textContent.includes('자동')")
                        page.locator("#al-paper-title").scroll_into_view_if_needed()
                        page.screenshot(path=str(artifacts / f"allocation-paper-{label}.png"), full_page=True)
                        # Strategy accounts: start (or reset), run in the background, wait for the result.
                        if not page.locator("#st-start-box").evaluate("d => d.open"):
                            page.locator("#st-start-summary").click()
                        page.locator("#st-start-button").click()
                        page.wait_for_selector("#st-body:not([hidden])")
                        page.locator("#st-run").click()
                        page.wait_for_function("document.querySelector('#al-message').textContent.includes('작업이 끝났습니다')", timeout=30000)
                        assert page.locator("#st-rows tr").count() == 4
                        assert "실패" not in page.locator("#st-job").inner_text()
                        page.locator("#st-details details").first.locator("summary").click()
                        page.locator("#st-title").scroll_into_view_if_needed()
                        page.screenshot(path=str(artifacts / f"strategies-{label}.png"), full_page=True)
                        page.locator("#strategies").screenshot(path=str(artifacts / f"strategies-section-{label}.png"))
                        # Strategy link on the rebalancing page: rewrites targets only.
                        page.goto(origin + "/rebalance")
                        page.wait_for_selector("#rb-link-strategy option", state="attached")
                        page.locator("#rb-link-form [name=sleeve_pct]").fill("20")
                        page.locator("#rb-link-form [name=enabled]").check()
                        page.get_by_role("button", name="연동 설정 저장").click()
                        page.wait_for_function("document.querySelector('#rb-message').textContent.includes('전략 목표를 반영했습니다')", timeout=30000)
                        page.wait_for_function("document.querySelector('#rb-settings [name=keep_untargeted]').checked")
                        assert page.locator("#rb-target-rows tr").count() >= 5   # sector ETFs, bond, world, S&P500
                        assert "10%" in page.locator("#rb-link-status").inner_text()
                        page.locator("#strategy-link").screenshot(path=str(artifacts / f"strategy-link-{label}.png"))
                        if label == "desktop":   # automatic mode that follows the link
                            form = page.locator("#rb-auto-form")
                            form.locator("[name=follow_link]").check()
                            assert page.locator("#rb-auto-allow-box").is_hidden()
                            assert form.locator("[name=days]").input_value() == "365"
                            form.locator("[name=min_cash_krw]").fill("0")
                            form.locator("[name=confirm]").check()
                            form.locator("button[type=submit]").click()
                            page.wait_for_function("document.querySelector('#rb-auto-status').textContent.includes('유효')")
                            assert "전략 연동 따라가기 (균형형 50 + S&P500 50, 계좌의 20%)" in page.locator("#rb-auto-mandate").inner_text()
                            page.locator("#rb-auto-title").scroll_into_view_if_needed()
                            page.screenshot(path=str(artifacts / "rebalance-follow-desktop.png"))
                        if label == "mobile":
                            page.locator("#rb-link-form [name=enabled]").uncheck()
                            page.get_by_role("button", name="연동 설정 저장").click()
                            page.wait_for_function("document.querySelector('#rb-link-chip').textContent.includes('꺼짐')")
                        overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
                        assert not overflow, f"{label}: page scrolls sideways"
                        assert not errors, errors
                        page.close()
                    browser.close()
                print("allocation UI check passed")
            finally:
                server.terminate()
                server.wait()
                if server.returncode not in (0, -15):
                    print((temp / "server.log").read_text())


if __name__ == "__main__":
    main()
