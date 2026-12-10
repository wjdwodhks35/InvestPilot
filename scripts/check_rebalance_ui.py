"""Drive the rebalancing page with a fake Toss broker at desktop and mobile widths.
Never talks to the real Toss API: reads and orders go to tests/test_rebalance.FakeBroker."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PORT = 8016


def serve():
    import uvicorn
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    from test_rebalance import FakeBroker, detail
    from app import main, real_orders
    fake = FakeBroker()
    fake.details.update({"o-005930": detail("FILLED", "17", "70000", "1190000", "178", "2380"),
                         "o-000660": detail("PARTIAL_FILLED", "1", "180000", "180000", "27", "0")})
    owner = main.broker_accounts.get("owner")["broker"]
    owner.read, owner.trade = fake.read, fake.trade
    real_orders.order_window = lambda now: True  # exercise approval outside market hours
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
               "INVESTPILOT_DB": str(temp / "paper.db"), "INVESTPILOT_AI_DB": str(temp / "ai.db"),
               "INVESTPILOT_AUTH_DB": str(temp / "auth.db"), "INVESTPILOT_DATA_DIR": str(temp),
               "INVESTPILOT_REAL_ORDERS": "true", "TOSS_CLIENT_ID": "", "TOSS_CLIENT_SECRET": "",
               "TOSS_ACCOUNT_SEQ": "", "TOSS_STREAM_ENABLED": "false", "NEWS_RSS_URLS": "",
               "OPENAI_API_KEY": "", "INVESTPILOT_MCP_ENABLED": "false", "INVESTPILOT_COLLECTION_ENABLED": "false",
               "TELEGRAM_BOT_TOKEN": "", "INVESTPILOT_KEEP_AWAKE": "false"}
        with (temp / "server.log").open("w") as log:
            server = subprocess.Popen([sys.executable, "-m", "scripts.check_rebalance_ui", "--serve"],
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
                        page.goto(origin + "/rebalance")
                        page.wait_for_function("document.querySelector('#rb-server').textContent.includes('허용')")
                        # Targets: three rows, cash remainder shown.
                        # Start from an empty target list (the second viewport sees the saved one).
                        while page.locator("#rb-target-rows tr").count():
                            page.locator("#rb-target-rows tr").first.get_by_role("button", name="삭제").click()
                        for symbol, weight in [("005930", "50"), ("000660", "20"), ("aapl", "20")]:
                            page.locator("#rb-add").click()
                            row = page.locator("#rb-target-rows tr").last
                            row.locator("[name=symbol]").fill(symbol); row.locator("[name=weight]").fill(weight)
                        assert "현금 목표 10.0%" in page.locator("#rb-cash-target").inner_text()
                        page.locator("#rb-settings button[type=submit]").click()
                        page.wait_for_function("document.querySelector('#rb-message').textContent.includes('저장')")
                        page.locator("#rb-plan").click()
                        page.wait_for_function("document.querySelectorAll('#rb-orders > li').length === 2")
                        assert "축소" in page.locator("#rb-positions").inner_text()
                        assert "USD 현금이 부족" in page.locator("#rb-positions").inner_text()
                        page.screenshot(path=str(artifacts / f"rebalance-plan-{label}.png"), full_page=True)
                        # Account switch off -> refused, nothing sent.
                        page.locator("#rb-approve").click()
                        page.locator("#rb-dialog-check").check()
                        page.locator("#rb-dialog-send").click()
                        page.wait_for_function("document.querySelector('#rb-message').textContent.includes('승인 모드')")
                        httpx.put(origin + "/api/real-orders/settings", trust_env=False,
                                  json={"enabled": True, "per_order_krw": 300000, "daily_buy_krw": 1000000})
                        # Send only the sell, one share fewer than planned.
                        buy = page.locator('#rb-orders > li[data-side="BUY"]')
                        buy.locator('[data-o="pick"]').uncheck()
                        sell_qty = page.locator('#rb-orders > li[data-side="SELL"] [data-o="qty"]')
                        sell_qty.fill(str(int(sell_qty.get_attribute("max")) - 1))
                        page.locator("#rb-approve").click()
                        assert page.locator("#rb-dialog-list li").count() == 1
                        page.screenshot(path=str(artifacts / f"rebalance-confirm-{label}.png"))
                        page.locator("#rb-dialog-check").check()
                        page.locator("#rb-dialog-send").click()
                        page.wait_for_function("document.querySelector('#rb-message').textContent.includes('처리')")
                        page.locator("#rb-refresh").click()
                        page.wait_for_function("document.querySelector('#rb-result') && !document.querySelector('#rb-result').hidden")
                        assert "체결" in page.locator('#rb-orders > li[data-side="SELL"] [data-o="state"]').inner_text()
                        assert "실제 체결 기준" in page.locator("#rb-result").inner_text()
                        page.screenshot(path=str(artifacts / f"rebalance-result-{label}.png"), full_page=True)
                        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
                        assert overflow <= 1, f"{label} horizontal overflow {overflow}px"
                        assert not errors, errors
                        page.close()
                        # Reset for the next viewport: new plan from the original account state.
                        httpx.put(origin + "/api/real-orders/settings", trust_env=False,
                                  json={"enabled": False, "per_order_krw": 300000, "daily_buy_krw": 1000000})
                    browser.close()
                print("rebalance UI ok:", artifacts)
            finally:
                server.terminate(); server.wait(5)


if __name__ == "__main__":
    main()
