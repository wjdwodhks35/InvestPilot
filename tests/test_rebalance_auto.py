"""Automatic rebalancing under a pre-approved mandate, with a fake Toss broker only."""
import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from app import rebalance as rb
from app import rebalance_auto as auto
from app import krx_calendar as krx
from app import real_orders as ro
from app.engine import Engine
from test_rebalance import NOW, FakeBroker, inline, holding

TARGETS = {"005930": 50, "000660": 20, "AAPL": 20}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "true")
    e = Engine(tmp_path / "p.db")
    ro.save_settings(e, ro.RealOrderSettings(enabled=True))
    rb.save_settings(e, rb.RebalanceSettings(targets=TARGETS, max_plan_krw=5_000_000))
    auto.save_confirm(e, False)   # most tests cover sending; Telegram approval has its own tests
    return e


def mandate(engine, broker, now=NOW, **change):
    data = dict(allowlist=list(TARGETS), per_run_krw=3_000_000, daily_krw=5_000_000,
                min_cash_krw=0, min_cash_usd=0, days=7, confirm=True)
    data.update(change)
    settings, _ = rb.load(engine)
    return auto.create_mandate(engine, auto.MandateInput(**data), settings, rb.account_key(broker), now)


def run(broker, engine, now=NOW):
    return asyncio.run(auto.run_once(broker, engine, now, inline))


def test_full_run_sends_sells_then_buys_and_records(engine):
    broker = FakeBroker()
    mandate(engine, broker)
    entry = run(broker, engine)
    assert entry["outcome"] == "sent"
    assert [(b["symbol"], b["side"], b["quantity"]) for _, _, b in broker.sent] == [
        ("005930", "SELL", "17"), ("000660", "BUY", "4")]
    plan = rb.load(engine)[1][0]
    assert plan["source"] == "auto" and plan["mandate_id"]
    assert auto.load(engine)[1][0]["id"] == entry["id"]


@pytest.mark.parametrize("case,reason", [
    ("server_orders_off", "실주문이 꺼져"), ("auto_off", "자동 승인 모드가 꺼져"), ("account_off", "실주문 승인 모드"),
    ("no_mandate", "위임이 없습니다"), ("expired", "만료"), ("stopped", "정지"),
    ("other_account", "계좌가 다릅니다"), ("targets_changed", "바뀌었습니다"),
])
def test_nothing_is_sent_without_every_permission(engine, monkeypatch, case, reason):
    broker = FakeBroker()
    now = NOW
    if case != "no_mandate":
        mandate(engine, broker)
    if case == "server_orders_off":
        monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "false")
    elif case == "auto_off":
        monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "false")
    elif case == "account_off":
        ro.save_settings(engine, ro.RealOrderSettings(enabled=False))
    elif case == "expired":
        now = NOW + timedelta(days=8)
        broker.quote_time = now
    elif case == "stopped":
        auto.stop(engine, NOW)
    elif case == "other_account":
        broker.account = "2"
    elif case == "targets_changed":
        rb.save_settings(engine, rb.RebalanceSettings(targets={**TARGETS, "AAPL": 25}, max_plan_krw=5_000_000))
    entry = run(broker, engine, now)
    assert entry["outcome"] == "skipped" and reason in entry["reason"]
    assert broker.sent == []


def test_mandate_validation(engine):
    broker = FakeBroker()
    with pytest.raises(ro.OrderRefused, match="목표 종목 중에서"):
        mandate(engine, broker, allowlist=["TSLA"])
    with pytest.raises(ro.OrderRefused, match="확인"):
        mandate(engine, broker, confirm=False)
    with pytest.raises(ValueError):
        auto.MandateInput(allowlist=["005930"], per_run_krw=1_000_000, daily_krw=500_000, confirm=True)
    with pytest.raises(ValueError):
        auto.MandateInput(allowlist=["005930"], days=31, confirm=True)


def test_allowlist_limits_which_symbols_trade(engine):
    broker = FakeBroker()
    mandate(engine, broker, allowlist=["000660"])
    entry = run(broker, engine)
    # The sell of 005930 is outside the allowlist; without its proceeds the buy is capped by cash.
    assert [s["symbol"] for s in entry["skipped"]] == ["005930"] and "허용 목록" in entry["skipped"][0]["reason"]
    assert [(b["symbol"], b["side"]) for _, _, b in broker.sent] == [("000660", "BUY")]
    assert rb.load(engine)[1][0]["orders"][0]["status"] == "skipped"


def test_per_run_limit_and_minimum_cash(engine):
    broker = FakeBroker()
    mandate(engine, broker, per_run_krw=500_000, min_cash_krw=400_000)
    entry = run(broker, engine)
    sell, = [b for _, _, b in broker.sent]
    # Budget 500,000: 7 shares of 005930 at 70,000 (490,000). Then no budget left for the buy.
    assert (sell["symbol"], sell["quantity"]) == ("005930", "7")
    assert [s["symbol"] for s in entry["skipped"]] == ["000660"]

    broker2 = FakeBroker(cash={"KRW": "600000", "USD": "0"})
    engine2 = engine
    rb.save_settings(engine2, rb.RebalanceSettings(targets={"005930": 70, "000660": 16, "AAPL": 14},
                                                   max_plan_krw=5_000_000))
    mandate(engine2, broker2, min_cash_krw=400_000)
    plan = asyncio.run(rb.create_plan(broker2, engine2, NOW, inline))
    picks, skipped = auto.select(plan, auto.load(engine2)[0], rb.load(engine2)[0], Decimal(3_000_000), NOW, False,
                                   krx.Session(True))
    # 600,000 cash - 400,000 floor = 200,000 -> one share of 000660 at 180,000 (+fee).
    assert [(o["symbol"], q) for o, q in picks] == [("000660", 1)]


def test_daily_limit_counts_earlier_automatic_orders(engine):
    broker = FakeBroker()
    mandate(engine, broker, per_run_krw=500_000, daily_krw=700_000)
    run(broker, engine)
    assert [b["quantity"] for _, _, b in broker.sent] == ["7"]          # 490,000 used
    broker.history = []
    entry = run(broker, engine, NOW + timedelta(minutes=1))
    # 210,000 left today: 3 more shares of 005930 at 70,000.
    assert entry["outcome"] == "sent" and [b["quantity"] for _, _, b in broker.sent] == ["7", "3"]
    broker.quote_time = NOW + timedelta(minutes=2)
    entry = run(broker, engine, NOW + timedelta(minutes=2))
    assert entry["outcome"] == "skipped" and "일일 한도" in entry["reason"]
    assert len(broker.sent) == 2


def test_open_orders_halt_automatic_runs(engine):
    broker = FakeBroker(open_orders=[{"orderId": "x", "symbol": "035420", "side": "BUY", "status": "PENDING",
                                      "quantity": "1"}])
    mandate(engine, broker)
    entry = run(broker, engine)
    assert entry["outcome"] == "halted" and "미체결" in entry["reason"] and broker.sent == []
    broker.open_orders = []
    assert run(broker, engine)["outcome"] == "sent"


def test_unknown_outcome_halts_until_reconciled(engine):
    broker = FakeBroker()
    mandate(engine, broker)
    broker.fail_send = TimeoutError()
    entry = run(broker, engine)
    assert entry["outcome"] == "sent" and "대사" in entry["reason"]
    # The sell's outcome is unknown, so the buy after it must not have gone out either.
    statuses = [o["status"] for o in rb.load(engine)[1][0]["orders"]]
    assert statuses == ["unknown", "held"] and len(broker.sent) == 1  # only the sell was attempted
    broker.fail_send = None
    sent_before = len(broker.sent)
    later = NOW + timedelta(minutes=3)
    broker.quote_time = later
    entry = run(broker, engine, later)
    assert entry["outcome"] == "halted" and len(broker.sent) == sent_before
    # After the idempotency window, no such order at Toss and unchanged holdings -> resumes.
    later = NOW + timedelta(minutes=11)
    broker.quote_time = later
    entry = run(broker, engine, later)
    assert "전송 안 됨" in entry["reconcile"][0]
    assert entry["outcome"] == "sent" and len(broker.sent) > sent_before


def test_status_reports_problems(engine):
    broker = FakeBroker()
    created = mandate(engine, broker)
    settings, _ = rb.load(engine)
    state = auto.status(created, [], settings, rb.account_key(broker), NOW)
    assert state["active"] and state["problem"] is None and state["server_enabled"]
    state = auto.status(created, [], settings, "other", NOW)
    assert not state["active"] and "계좌" in state["problem"]


def test_research_code_never_imports_auto_rebalance():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    for path in [*root.glob("experiments/**/*.py"), root / "engine.py", root / "collection.py",
                 root / "integrations.py", root / "mcp_server.py"]:
        assert "rebalance_auto" not in path.read_text(encoding="utf-8"), path


def test_api_mandate_stop_run_and_reconcile(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "false")   # production default
    monkeypatch.setattr(main, "engine", Engine(tmp_path / "api.db"))
    fake = FakeBroker()
    fake.quote_time = None
    owner = main.broker_accounts.get("owner")["broker"]
    monkeypatch.setattr(owner, "read", fake.read)
    monkeypatch.setattr(owner, "trade", fake.trade)
    monkeypatch.setattr(owner, "account", "1")
    monkeypatch.setattr(krx, "session", lambda calendar, now: krx.Session(True))
    with TestClient(main.app) as client:
        client.put("/api/real-orders/settings", json={"enabled": True, "per_order_krw": 300000, "daily_buy_krw": 1000000})
        client.put("/api/rebalance/settings", json={"targets": TARGETS, "band_pct": 2, "max_plan_krw": 5_000_000,
                                                    "kr_sell_tax_pct": 0.2})
        state = client.get("/api/rebalance").json()
        assert state["auto"]["server_enabled"] is False and state["auto"]["mandate"] is None
        assert state["unresolved"] == []
        bad = client.post("/api/rebalance/auto/mandate", json={"allowlist": ["005930"], "confirm": False})
        assert bad.status_code == 409
        ok = client.post("/api/rebalance/auto/mandate", json={"allowlist": ["005930", "000660"], "confirm": True})
        assert ok.status_code == 200 and ok.json()["status"] == "active"
        assert client.get("/api/rebalance").json()["auto"]["active"] is True
        light = client.get("/api/rebalance/auto/overview").json()
        assert light["on"] is False and "INVESTPILOT_AUTO_REBALANCE" in light["reason"]
        # The server switch is off: a direct run records the refusal and sends nothing.
        entry = client.post("/api/rebalance/auto/run").json()
        assert entry["outcome"] == "skipped" and "INVESTPILOT_AUTO_REBALANCE" in entry["reason"] and fake.sent == []
        monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "true")
        assert client.get("/api/rebalance/auto/overview").json()["on"] is True
        # Telegram approval is on by default; without a connected bot nothing is sent.
        assert client.get("/api/rebalance").json()["auto"]["confirm"] is True
        entry = client.post("/api/rebalance/auto/run").json()
        assert entry["outcome"] == "halted" and "텔레그램" in entry["reason"] and fake.sent == []
        assert client.post("/api/rebalance/auto/confirm", json={"telegram": False}).json() == {"confirm": False}
        entry = client.post("/api/rebalance/auto/run").json()
        # Default 1회 한도 ₩500,000: 7 shares of 005930 at ₩70,000; nothing left for the buy.
        assert entry["outcome"] == "sent" and [b["quantity"] for _, _, b in fake.sent] == ["7"]
        assert client.post("/api/rebalance/reconcile").json()["summary"] == ["결과를 모르는 주문이 없습니다."]
        assert client.post("/api/rebalance/auto/stop").json()["status"] == "stopped"
        entry = client.post("/api/rebalance/auto/run").json()
        assert entry["outcome"] == "skipped" and "정지" in entry["reason"] and len(fake.sent) == 1
        assert [r["outcome"] for r in client.get("/api/rebalance").json()["auto"]["runs"]] == ["skipped", "sent", "halted", "skipped"]


def test_protected_symbols_need_a_new_mandate_and_are_not_traded(engine):
    broker = FakeBroker()
    mandate(engine, broker)
    rb.save_protected(engine, rb.ProtectedInput(symbols=["005930"]))
    entry = run(broker, engine)
    assert entry["outcome"] != "sent" and "바뀌었습니다" in entry["reason"] and broker.sent == []
    mandate(engine, broker)
    entry = run(broker, engine)
    assert entry["outcome"] == "sent" and "005930" not in {b["symbol"] for _, _, b in broker.sent}


def test_overview_is_green_only_when_everything_allows_orders(engine, monkeypatch):
    broker = FakeBroker()
    key = rb.account_key(broker)

    def view(now=NOW, owner=True, k=key):
        settings, _ = rb.load(engine)
        mandate_, runs = auto.load(engine)
        return auto.overview(ro.load(engine)[0]["enabled"], mandate_, runs, settings, k, now, owner=owner)

    off = view()
    assert off["on"] is False and "위임이 없습니다" in off["reason"]
    mandate(engine, broker)
    on = view()
    assert on["on"] is True and on["reason"] is None and on["expires_at"] and on["last_run"] is None
    # The strategy link is recommended, not required: a fixed-target mandate is green without it.
    assert [c["id"] for c in on["checks"] if not c["ok"]] == ["link"]
    assert not next(c for c in on["checks"] if c["id"] == "link")["required"]
    assert "만료" in view(now=NOW + timedelta(days=8))["reason"]
    assert view(owner=False)["reason"] == "자동 매매는 소유자 계정에서만 돌아갑니다."
    assert "연결되지 않았습니다" in view(k=None)["reason"]
    run(broker, engine)
    assert view()["last_run"]["outcome"] == "sent"
    monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "false")
    assert "INVESTPILOT_AUTO_REBALANCE" in view()["reason"]
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "false")
    off = view()
    assert "INVESTPILOT_REAL_ORDERS" in off["reason"] and off["expires_at"] is None
    ro.save_settings(engine, ro.RealOrderSettings(enabled=False, per_order_krw=200_000))
    off = view()
    assert "실주문 승인 모드" in off["reason"]
    assert [c["id"] for c in off["checks"] if not c["ok"]] == ["account", "link", "server_orders", "server_auto"]
    auto.stop(engine, NOW)
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "true")
    ro.save_settings(engine, ro.RealOrderSettings(enabled=True))
    assert "정지" in view()["reason"]


def test_open_orders_halt_names_the_orders_and_ignores_finished_ones(engine):
    broker = FakeBroker(open_orders=[
        {"orderId": "a", "symbol": "360750", "side": "BUY", "status": "PENDING", "quantity": "3"},
        {"orderId": "b", "symbol": "005930", "side": "SELL", "status": "FILLED", "quantity": "1"}])
    mandate(engine, broker)
    entry = run(broker, engine)
    assert entry["outcome"] == "halted"
    assert "1건" in entry["reason"] and "TIGER 미국S&P500(360750) 매수 3주 (PENDING)" in entry["reason"]
    broker.open_orders = [{"orderId": "b", "symbol": "005930", "side": "SELL", "status": "CANCELED", "quantity": "1"}]
    assert run(broker, engine)["outcome"] == "sent"


def test_open_orders_outside_the_strategy_do_not_halt(engine):
    rb.save_settings(engine, rb.RebalanceSettings(targets=TARGETS, max_plan_krw=5_000_000, keep_untargeted=True))
    target = next(iter(TARGETS))
    broker = FakeBroker(open_orders=[{"orderId": "u", "symbol": "TSLA", "side": "BUY", "status": "PENDING",
                                      "quantity": "1"}])
    mandate(engine, broker)
    assert run(broker, engine)["outcome"] == "sent"
    broker.open_orders = [{"orderId": "t", "symbol": target, "side": "BUY", "status": "PENDING", "quantity": "1"}]
    entry = run(broker, engine, NOW + timedelta(minutes=20))
    assert entry["outcome"] == "halted" and target in entry["reason"]


def test_loop_checks_soon_after_start_then_every_interval(monkeypatch):
    """A deploy restarts the server; the first check must not wait a whole interval."""
    sleeps, calls = [], []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 2:
            raise asyncio.CancelledError

    async def fake_run_once(*args, **kwargs):
        calls.append(1)
        return dict(outcome="nothing", reason=None)

    class Lock:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class User:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "true")
    monkeypatch.setattr(auto.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(auto, "run_once", fake_run_once)
    monkeypatch.setattr(auto, "load", lambda engine: (None, []))
    looper = auto.AutoRebalancer({"owner": {"broker": object(), "lock": Lock()}}, lambda user: object(),
                                 lambda user: User())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(looper.loop())
    assert sleeps == [auto.STARTUP_DELAY_SECONDS, auto.interval_minutes() * 60, auto.interval_minutes() * 60]
    assert len(calls) == 2


class Asks:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def __call__(self, text, proposal_id):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append((text, proposal_id))


def run_asking(broker, engine, ask, now=NOW):
    return asyncio.run(auto.run_once(broker, engine, now, inline, ask=ask))


def test_telegram_approval_asks_first_then_sends_only_after_approve(engine):
    auto.save_confirm(engine, True)
    broker, ask = FakeBroker(), Asks()
    mandate(engine, broker)
    entry = run_asking(broker, engine, ask)
    assert entry["outcome"] == "proposed" and broker.sent == [] and len(ask.sent) == 1
    text, pid = ask.sent[0]
    assert "승인 요청" in text and "005930" in text and "매도 17주" in text and "000660" in text
    # The next check waits instead of asking again.
    later = NOW + timedelta(minutes=15)
    broker.quote_time = later
    assert run_asking(broker, engine, ask, later)["outcome"] == "waiting" and len(ask.sent) == 1
    reply = asyncio.run(auto.decide(broker, engine, pid, "approve", later, inline, ask))
    assert "주문을 보냈습니다" in reply
    assert [(b["symbol"], b["side"]) for _, _, b in broker.sent] == [("005930", "SELL"), ("000660", "BUY")]
    assert auto.load_proposal(engine)["status"] == "approved"
    # A second press is refused.
    assert "이미 승인한" in asyncio.run(auto.decide(broker, engine, pid, "approve", later, inline, ask))


def test_hold_and_unanswered_requests_skip_the_day_and_ask_next_day(engine):
    auto.save_confirm(engine, True)
    broker, ask = FakeBroker(), Asks()
    mandate(engine, broker)
    run_asking(broker, engine, ask)
    pid = ask.sent[0][1]
    assert "보류했습니다" in asyncio.run(auto.decide(broker, engine, pid, "hold", NOW, inline, ask))
    later = NOW + timedelta(minutes=30)
    broker.quote_time = later
    entry = run_asking(broker, engine, ask, later)
    assert entry["outcome"] == "held" and broker.sent == [] and len(ask.sent) == 1
    # Unanswered past the deadline: also skipped for the day, and a late press is refused.
    auto.save_proposal(engine, {**auto.load_proposal(engine), "status": "pending"})
    late = NOW + timedelta(minutes=auto.PROPOSAL_MINUTES + 1)
    assert "만료" in asyncio.run(auto.decide(broker, engine, pid, "approve", late, inline, ask))
    broker.quote_time = late
    assert run_asking(broker, engine, ask, late)["outcome"] == "held" and broker.sent == []
    # Next trading day: ask again.
    stored = auto.load_proposal(engine)
    auto.save_proposal(engine, {**stored, "date": "2000-01-01"})
    assert run_asking(broker, engine, ask, late)["outcome"] == "proposed" and len(ask.sent) == 2


def test_approval_needed_but_telegram_unavailable_sends_nothing(engine):
    auto.save_confirm(engine, True)
    broker = FakeBroker()
    mandate(engine, broker)
    for ask in (None, Asks(fail=True)):
        entry = run_asking(broker, engine, ask)
        assert entry["outcome"] == "halted" and "텔레그램" in entry["reason"] and broker.sent == []
    assert auto.load_proposal(engine) is None
    assert auto.report(entry) and "텔레그램" in auto.report(entry)


def test_unknown_request_id_is_refused(engine):
    broker = FakeBroker()
    assert "유효하지 않습니다" in asyncio.run(auto.decide(broker, engine, "0" * 32, "approve", NOW, inline))
    assert broker.sent == []


def test_daily_note_says_no_buys_once_per_trading_day(engine):
    nothing = dict(outcome="nothing", skipped=[])
    note = auto.daily_note(engine, nothing, NOW, 0.5)
    assert "오늘의 구매 종목 없음" in note and "±0.5%p" in note
    assert auto.daily_note(engine, nothing, NOW + timedelta(minutes=15), 0.5) is None   # once a day
    tomorrow = NOW + timedelta(days=1)   # Friday
    limited = dict(outcome="nothing", skipped=[dict(name="SK하이닉스", side="BUY", reason="한도 또는 최소 현금 때문에 1주도 살 수 없음")])
    note = auto.daily_note(engine, limited, tomorrow, 0.5)
    assert "구매 종목 없음" in note and "SK하이닉스 매수: 한도" in note


def test_daily_note_skips_when_orders_were_listed_or_outside_the_session(engine):
    # An approval request already lists today's buys: only mark the day.
    assert auto.daily_note(engine, dict(outcome="proposed", skipped=[]), NOW) is None
    assert auto.daily_note(engine, dict(outcome="nothing", skipped=[]), NOW + timedelta(minutes=15)) is None
    other = NOW + timedelta(days=1)
    # Halts and refusals keep their own messages and leave the day open.
    assert auto.daily_note(engine, dict(outcome="halted", skipped=[]), other) is None
    assert auto.daily_note(engine, dict(outcome="nothing", skipped=[]), other) is not None
    # Night, weekend: nothing.
    assert auto.daily_note(engine, dict(outcome="nothing", skipped=[]), NOW.replace(hour=20) + timedelta(days=2)) is None
    assert auto.daily_note(engine, dict(outcome="nothing", skipped=[]), NOW + timedelta(days=3)) is None
