import asyncio
import logging
from datetime import datetime

import httpx

from app import alerts
from app.engine import Engine
from app.live_watch import KST, WatchRule, save_rule

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=KST)


def holding(symbol="005930", price=71_000, review=70_000, target=80_000, **change):
    row = {"symbol": symbol, "name": "삼성전자", "group": "holding", "currency": "KRW", "price": price,
           "sell_review_price": {"price": review} if review else None,
           "sell_target_price": {"price": target} if target else None}
    return {**row, **change}


def test_evaluate_near_hit_and_target():
    assert alerts.evaluate([holding(price=75_000)], {}, {}, 2) == []
    near = alerts.evaluate([holding(price=71_000)], {}, {}, 2)
    assert [key for key, _ in near] == ["005930:exit_near:70000"]
    assert "하락 시 매도 검토선 근접" in near[0][1] and "1.4% 위" in near[0][1]
    hit = alerts.evaluate([holding()], {}, {"005930": 69_900}, 2)
    assert [key for key, _ in hit] == ["005930:exit_hit:70000"]
    saved = alerts.evaluate([holding(price=66_000)], {"005930": {"exit": 65_000}}, {}, 2)
    assert saved[0][0] == "005930:exit_near:65000" and "매도 검토 기준가" in saved[0][1]
    up = alerts.evaluate([holding(price=78_500)], {}, {}, 2)
    assert [key for key, _ in up] == ["005930:target_near:80000"]
    assert alerts.evaluate([holding(group="candidate"), holding(currency="USD")], {}, {}, 2) == []


def test_alerts_are_sent_once_per_day_and_released_on_failure(tmp_path):
    engine = Engine(tmp_path / "p.db")
    assert alerts.claim_new(engine, ["a", "b"], "2026-12-09") == ["a", "b"]
    assert alerts.claim_new(engine, ["a", "c"], "2026-12-09") == ["c"]
    alerts.release(engine, ["c"])
    assert alerts.claim_new(engine, ["c"], "2026-12-09") == ["c"]
    assert alerts.claim_new(engine, ["a"], "2026-12-10") == ["a"]


class FakeBroker:
    def __init__(self, engine, rows):
        self.engine = engine
        self.watch_data = {"items": rows, "errors": {}, "holdings_at": NOW.isoformat(), "at": NOW.isoformat()}
        self.live_watch = type("W", (), {"instruments": {}})()

    def status(self):
        return {"configured": True}


class Accounts:
    def __init__(self, broker):
        self.item = {"broker": broker, "lock": asyncio.Lock()}

    def get(self, user_id):
        assert user_id == "owner"
        return self.item


def monitor(monkeypatch, broker, **env):
    for key, value in {"TELEGRAM_BOT_TOKEN": "123:secret", "TELEGRAM_CHAT_ID": "42",
                       "RENDER_EXTERNAL_URL": "https://example.test", **env}.items():
        monkeypatch.setenv(key, value)
    return alerts.AlertMonitor(Accounts(broker))


def run_check(m, handler, now=NOW):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await m.check(client, now)
    return asyncio.run(go())


def test_check_sends_telegram_messages_once(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    save_rule(engine, "005930", WatchRule(exit=70_500, held=True), NOW)
    m = monitor(monkeypatch, FakeBroker(engine, [holding(price=71_000)]))
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    assert run_check(m, handler) == 1
    assert run_check(m, handler) == 0
    assert len(sent) == 1
    assert sent[0].url.path == "/bot123:secret/sendMessage"
    body = sent[0].read().decode()
    assert '"chat_id":"42"' in body and "https://example.test/live-watch" in body


def test_check_retries_after_send_failure_and_skips_outside_hours(tmp_path, monkeypatch, caplog):
    engine = Engine(tmp_path / "p.db")
    m = monitor(monkeypatch, FakeBroker(engine, [holding(price=71_000)]))
    with caplog.at_level(logging.INFO):
        assert run_check(m, lambda r: httpx.Response(500)) == 0
    assert "secret" not in caplog.text
    assert run_check(m, lambda r: httpx.Response(200, json={"ok": True})) == 1
    assert run_check(m, lambda r: httpx.Response(200), now=NOW.replace(hour=16)) == 0


def test_disabled_without_configuration(tmp_path, monkeypatch):
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RENDER_EXTERNAL_URL"):
        monkeypatch.delenv(key, raising=False)
    m = alerts.AlertMonitor(Accounts(FakeBroker(Engine(tmp_path / "p.db"), [])))
    assert m.status() == {"telegram": False, "keep_awake": False, "near_percent": 2.0}
    assert m.source == "unconfigured"

    async def idle_then_configure():
        task = asyncio.create_task(m.loop())
        await asyncio.sleep(0.01)
        assert not task.done()  # idles without network calls until a bot is connected
        m.configure({"bot_token": "123:saved", "chat_id": "7"})
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    monkeypatch.setattr(alerts, "CHECK_SECONDS", 3600)
    monkeypatch.setattr(alerts, "IDLE_SECONDS", 0.001)
    monkeypatch.setattr(alerts.AlertMonitor, "check", lambda self, client, now: asyncio.sleep(0, 0))
    asyncio.run(idle_then_configure())
    assert m.alerts_enabled and m.source == "saved"


def test_saved_settings_override_environment(tmp_path, monkeypatch):
    m = monitor(monkeypatch, FakeBroker(Engine(tmp_path / "p.db"), []))
    assert m.source == "environment" and m.chat_id == "42"
    m.configure({"bot_token": "999:saved", "chat_id": 555})
    assert (m.token, m.chat_id, m.source) == ("999:saved", "555", "saved")
    m.configure({"bot_token": "999:saved", "chat_id": ""})  # waiting for chat: keep env fallback
    assert (m.token, m.source) == ("123:secret", "environment")


def test_keep_awake_pings_health_every_ten_minutes(tmp_path, monkeypatch):
    m = monitor(monkeypatch, FakeBroker(Engine(tmp_path / "p.db"), []))
    urls = []

    async def go():
        transport = httpx.MockTransport(lambda r: urls.append(str(r.url)) or httpx.Response(200))
        async with httpx.AsyncClient(transport=transport) as client:
            await m.ping(client)
            await m.ping(client)
    asyncio.run(go())
    assert urls == ["https://example.test/health"]
    off = monitor(monkeypatch, FakeBroker(Engine(tmp_path / "q.db"), []), INVESTPILOT_KEEP_AWAKE="false")
    assert off.keep_awake is False
