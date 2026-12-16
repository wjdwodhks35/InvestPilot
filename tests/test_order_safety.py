"""Real-order safety gates, reproduced with the fake Toss broker and a test DB only.

1. Protected symbols added after a plan was built never reach the broker (manual and automatic).
2. Stopping, replacing or invalidating the mandate during an automatic run blocks the remaining orders.
3. KRX holidays, special session hours and an unreadable calendar block domestic orders and paper fills.
"""
import asyncio
from datetime import datetime, timedelta

import pytest

from app import krx_calendar as krx
from app import rebalance as rb
from app import rebalance_auto as auto
from app import real_orders as ro
from app import strategy_link as sl
from app import strategies as st
from app.engine import Engine
from app.live_watch import KST
from test_rebalance import NOW, FakeBroker, holding, inline

TARGETS = {"005930": 50, "000660": 20, "AAPL": 20}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    monkeypatch.setenv("INVESTPILOT_AUTO_REBALANCE", "true")
    e = Engine(tmp_path / "s.db")
    ro.save_settings(e, ro.RealOrderSettings(enabled=True))
    rb.save_settings(e, rb.RebalanceSettings(targets=TARGETS, max_plan_krw=5_000_000))
    auto.save_confirm(e, False)   # sending paths; Telegram approval: test_rebalance_auto
    return e


def posts(broker):
    return [b for method, path, b in broker.sent if method == "POST" and path == "/api/v1/orders"]


def protect(engine, *symbols):
    rb.save_protected(engine, rb.ProtectedInput(symbols=list(symbols)))


def mandate(engine, broker, **change):
    data = dict(allowlist=list(TARGETS), per_run_krw=3_000_000, daily_krw=5_000_000,
                min_cash_krw=0, min_cash_usd=0, days=7, confirm=True)
    data.update(change)
    settings, _ = rb.load(engine)
    return auto.create_mandate(engine, auto.MandateInput(**data), settings, rb.account_key(broker), NOW)


def manual_plan(broker, engine):
    return asyncio.run(rb.create_plan(broker, engine, NOW, inline))


def approve_all(broker, engine, plan):
    picks = [{"id": o["id"], "quantity": o["quantity"]} for o in plan["orders"]]
    return asyncio.run(rb.approve(broker, engine, plan["id"], rb.Approval(orders=picks, confirm=True), NOW, inline))


def auto_run(broker, engine, now=NOW):
    return asyncio.run(auto.run_once(broker, engine, now, inline))


# ---------------------------------------------------------------- 1. protected symbols

@pytest.mark.parametrize("symbol,side", [("005930", "SELL"), ("000660", "BUY")])
def test_manual_approval_refuses_a_plan_with_a_symbol_protected_after_it_was_built(engine, symbol, side):
    broker = FakeBroker()
    plan = manual_plan(broker, engine)
    assert (symbol, side) in {(o["symbol"], o["side"]) for o in plan["orders"]}
    protect(engine, symbol)
    with pytest.raises(ro.OrderRefused, match="보호 종목.*새 계획"):
        approve_all(broker, engine, plan)
    assert posts(broker) == []
    # The other order alone (one share, so cash suffices without the sell) still goes out.
    other = next(o for o in plan["orders"] if o["symbol"] != symbol)
    asyncio.run(rb.approve(broker, engine, plan["id"],
                           rb.Approval(orders=[{"id": other["id"], "quantity": 1}], confirm=True), NOW, inline))
    assert [b["symbol"] for b in posts(broker)] == [other["symbol"]]


def test_symbol_protected_between_claim_and_send_is_not_sent(engine):
    """Protection saved while the first order is being sent stops the next one right before submit."""
    broker = FakeBroker()
    plan = manual_plan(broker, engine)
    original = broker.trade

    async def trade(method, path, body=None):
        result = await original(method, path, body)
        if method == "POST" and body["symbol"] == "005930":
            protect(engine, "000660")
        return result
    broker.trade = trade
    result = approve_all(broker, engine, plan)
    assert [b["symbol"] for b in posts(broker)] == ["005930"]
    buy = next(o for o in result["orders"] if o["symbol"] == "000660")
    assert buy["status"] == "protected" and rb.sent_state(buy) == "not_sent" and "보호 종목" in buy["error"]


@pytest.mark.parametrize("symbol", ["005930", "000660"])   # the planned sell and the planned buy
def test_automatic_run_never_sends_a_symbol_protected_after_the_plan(engine, monkeypatch, symbol):
    broker = FakeBroker()
    mandate(engine, broker)
    original = rb.create_plan

    async def create_then_protect(*args, **kwargs):
        plan = await original(*args, **kwargs)
        protect(engine, symbol)
        return plan
    monkeypatch.setattr(rb, "create_plan", create_then_protect)
    entry = auto_run(broker, engine)
    assert symbol not in {b["symbol"] for b in posts(broker)}
    assert posts(broker) == []                      # the plan holds a protected symbol: nothing goes out
    assert entry["outcome"] == "skipped" and "보호 종목" in entry["reason"]


def test_automatic_run_holds_back_a_symbol_protected_right_before_its_send(engine):
    broker = FakeBroker()
    mandate(engine, broker)
    original = broker.trade

    async def trade(method, path, body=None):
        result = await original(method, path, body)
        if method == "POST":
            protect(engine, "000660")              # the planned buy
        return result
    broker.trade = trade
    entry = auto_run(broker, engine)
    assert [b["symbol"] for b in posts(broker)] == ["005930"]
    assert [(o["symbol"], o["status"]) for o in entry["not_sent"]] == [("000660", "protected")]


# ---------------------------------------------------------------- 2. stopping during a run

def stop_on_open_order_read(broker, engine):
    """Stop the mandate while the run reads Toss's open orders (after its mandate check)."""
    original = broker.read

    async def read(path, account=False, client=None, params=None):
        if path == "/api/v1/orders" and params.get("status") == "OPEN":
            auto.stop(engine, NOW)
        return await original(path, account=account, client=client, params=params)
    broker.read = read


def test_stop_before_the_first_order_sends_nothing(engine):
    broker = FakeBroker()
    mandate(engine, broker)
    stop_on_open_order_read(broker, engine)
    entry = auto_run(broker, engine)
    assert auto.load(engine)[0]["status"] == "stopped"
    assert posts(broker) == [] and entry["sent"] == []
    assert entry["outcome"] == "halted" and "정지" in entry["reason"]
    assert entry["not_sent"] == [] or all("정지" in o["reason"] for o in entry["not_sent"])


def test_stop_after_the_first_order_sends_no_more(engine):
    broker = FakeBroker()
    mandate(engine, broker)
    original = broker.trade

    async def trade(method, path, body=None):
        result = await original(method, path, body)
        if method == "POST":
            auto.stop(engine, NOW)
        return result
    broker.trade = trade
    entry = auto_run(broker, engine)
    assert [(b["symbol"], b["side"]) for b in posts(broker)] == [("005930", "SELL")]
    assert [o["symbol"] for o in entry["sent"]] == ["005930"]
    assert [(o["symbol"], o["status"]) for o in entry["not_sent"]] == [("000660", "stopped")]
    assert "정지" in entry["not_sent"][0]["reason"] and "1건" in entry["reason"]
    stored = {o["symbol"]: o for o in rb.load(engine)[1][0]["orders"]}
    assert rb.sent_state(stored["005930"]) == "sent" and rb.sent_state(stored["000660"]) == "not_sent"
    assert "보내지 않은 주문 1건" in auto.report(entry)


@pytest.mark.parametrize("change,reason", [
    ("replaced", "새로 위임"), ("expired", "만료"), ("account", "계좌"), ("protected", "바뀌었습니다"),
    ("orders_off", "실주문"),
])
def test_mandate_change_during_a_run_blocks_the_remaining_orders(engine, monkeypatch, change, reason):
    broker = FakeBroker()
    mandate(engine, broker)
    original = broker.trade
    later = NOW + timedelta(days=8)

    async def trade(method, path, body=None):
        result = await original(method, path, body)
        if method == "POST":
            if change == "replaced":
                mandate(engine, broker)
            elif change == "expired":
                monkeypatch.setattr(auto, "clock", lambda: later)
            elif change == "account":
                broker.account = "2"
            elif change == "protected":
                protect(engine, "035420")
            elif change == "orders_off":
                ro.save_settings(engine, ro.RealOrderSettings(enabled=False))
        return result
    broker.trade = trade
    entry = auto_run(broker, engine)
    assert len(posts(broker)) == 1
    assert entry["not_sent"] and reason in entry["not_sent"][0]["reason"]


def test_link_sleeve_change_during_a_run_blocks_the_remaining_orders(engine, monkeypatch):
    from test_strategy_paper import FakeNaver
    from app import strategy_paper as sp
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(FakeNaver, "kospi", None)
    sl.save_settings(engine, sl.LinkSettings(enabled=True, sleeve_pct=20))
    asyncio.run(sl.check(engine, NOW, inline))
    broker = FakeBroker(items=[holding("005930", "삼성전자", "KRW", "60", "70000")],
                        cash={"KRW": "6000000", "USD": "0"}, prices={s: "10000" for s in st.NAMES})
    settings, _ = rb.load(engine)
    auto.create_mandate(engine, auto.MandateInput(follow_link=True, per_run_krw=5_000_000, daily_krw=5_000_000,
                                                  min_cash_krw=0, days=365, confirm=True),
                        settings, rb.account_key(broker), NOW, sl.load(engine))
    original = broker.trade

    async def trade(method, path, body=None):
        result = await original(method, path, body)
        if method == "POST":
            sl.save_settings(engine, sl.LinkSettings(enabled=True, sleeve_pct=30))
        return result
    broker.trade = trade
    entry = auto_run(broker, engine)
    assert len(posts(broker)) == 1 and entry["not_sent"]
    assert all("비중이 바뀌었" in o["reason"] for o in entry["not_sent"])


def test_valid_mandate_keeps_limits_and_order(engine):
    broker = FakeBroker()
    mandate(engine, broker, per_run_krw=500_000, min_cash_krw=400_000)
    entry = auto_run(broker, engine)
    assert [(b["symbol"], b["side"], b["quantity"]) for b in posts(broker)] == [("005930", "SELL", "7")]
    assert entry["outcome"] == "sent" and entry["not_sent"] == []
    broker2 = FakeBroker()
    rb.save_settings(engine, rb.RebalanceSettings(targets=TARGETS, max_plan_krw=5_000_000))
    mandate(engine, broker2)
    entry = auto_run(broker2, engine, NOW + timedelta(minutes=1))
    assert [(b["symbol"], b["side"], b["quantity"]) for b in posts(broker2)] == [
        ("005930", "SELL", "17"), ("000660", "BUY", "4")]


# ---------------------------------------------------------------- 3. KRX trading days and sessions

def kr_calendar(day, start="09:00", end="15:30"):
    if start is None:
        today = None
    else:
        # Toss KR shape: sessions under the KRX+NXT `integrated` hours.
        today = {"date": day, "integrated": {"regularMarket": {"startTime": f"{day}T{start}:00+09:00",
                                                               "endTime": f"{day}T{end}:00+09:00"}}}
    return {"today": today, "previousBusinessDay": {}, "nextBusinessDay": {}}


def at(day, hour, minute=0):
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+09:00")


def test_regular_trading_day_is_open_inside_the_session_only():
    day = "2026-12-10"
    assert krx.session(kr_calendar(day), at(day, 10)).open
    assert not krx.session(kr_calendar(day), at(day, 8, 59)).open
    closed = krx.session(kr_calendar(day), at(day, 15, 20))     # closing auction is left out
    assert not closed.open and "15:20" in closed.reason


def test_weekday_holiday_is_closed_even_if_the_clock_says_otherwise():
    day = "2026-12-25"
    # Old check: weekday + 10:00 -> open.
    assert at(day, 10).weekday() < 5
    for calendar in (kr_calendar(day), kr_calendar(day, None), None):
        state = krx.session(calendar, at(day, 10))
        assert not state.open and state.reason
    assert "휴장" in krx.session(kr_calendar(day), at(day, 10)).reason
    assert not krx.session(kr_calendar("2026-12-31"), at("2026-12-31", 10)).open


def test_special_session_hours_are_respected():
    # 2026 수능 day (Nov 19): KRX opens 10:00 and closes 16:30.
    day = "2026-11-19"
    calendar = kr_calendar(day, "10:00", "16:30")
    assert not krx.session(calendar, at(day, 9, 30)).open
    assert krx.session(calendar, at(day, 10)).open
    assert krx.session(calendar, at(day, 16, 10)).open
    assert not krx.session(calendar, at(day, 16, 20)).open
    # Even if Toss reports normal hours, the built-in special day keeps the late open.
    assert not krx.session(kr_calendar(day), at(day, 9, 30)).open
    # And if Toss reports a later open than KRX's own table, the later one wins.
    assert not krx.session(kr_calendar("2026-12-10", "10:00", "15:30"), at("2026-12-10", 9, 30)).open


def test_unreadable_calendar_blocks():
    day = "2026-12-10"
    for broken in (None, {}, {"today": {"date": "2026-12-09", "integrated": {"regularMarket": {
            "startTime": "2026-12-09T09:00:00+09:00", "endTime": "2026-12-09T15:30:00+09:00"}}}},
            {"today": {"date": day, "integrated": {"regularMarket": {"startTime": "bad"}}}},
            {"today": {"date": day, "integrated": "bad"}}):
        state = krx.session(broken, at(day, 10))
        assert not state.open and "확인" in state.reason


def toss_kr_response(day, prev, nxt, integrated=True):
    """A full GET /api/v1/market-calendar/KR result as Toss sends it (KRX+NXT integrated hours)."""
    def market_day(d):
        return {"date": d, "integrated": {
            "preMarket": {"startTime": f"{d}T08:00:00+09:00", "singlePriceAuctionStartTime": None,
                          "endTime": f"{d}T08:50:00+09:00"},
            "regularMarket": {"startTime": f"{d}T09:00:00+09:00",
                              "singlePriceAuctionStartTime": f"{d}T15:20:00+09:00",
                              "endTime": f"{d}T15:30:00+09:00"},
            "afterMarket": {"startTime": f"{d}T15:40:00+09:00", "singlePriceAuctionStartTime": None,
                            "endTime": f"{d}T20:00:00+09:00"}}}
    today = market_day(day) if integrated else {"date": day, "integrated": None}
    return {"previousBusinessDay": market_day(prev), "today": today, "nextBusinessDay": market_day(nxt)}


def test_real_toss_kr_response_on_a_weekday_is_open():
    # 2026-12-16 (Wed) 09:09: the daily message said "토스 장 운영 일정상 오늘은 국내 휴장" because the
    # sessions were read from `today.regularMarket` instead of `today.integrated.regularMarket`.
    day = "2026-12-16"
    calendar = toss_kr_response(day, "2026-12-15", "2026-12-17")
    assert krx.session(calendar, at(day, 9, 9)) == krx.Session(True)
    assert krx.session(calendar, at(day, 15, 19)).open
    assert not krx.session(calendar, at(day, 15, 20)).open
    for weekday in ("2026-12-11", "2026-12-14", "2026-12-15", "2026-12-17", "2026-12-18"):
        assert krx.session(toss_kr_response(weekday, "2026-12-01", "2026-12-30"), at(weekday, 10)).open


def test_toss_full_holiday_and_us_style_shape():
    day = "2026-12-16"
    holiday = krx.session(toss_kr_response(day, "2026-12-15", "2026-12-17", integrated=False), at(day, 10))
    assert not holiday.open and "휴장" in holiday.reason
    no_regular = toss_kr_response(day, "2026-12-15", "2026-12-17")
    no_regular["today"]["integrated"]["regularMarket"] = None
    assert "휴장" in krx.session(no_regular, at(day, 10)).reason
    # A flat US-style `regularMarket` is not the KR shape: unreadable, never silently "closed".
    flat = {"today": {"date": day, "regularMarket": None}}
    state = krx.session(flat, at(day, 10))
    assert not state.open and state.reason.startswith(krx.UNREADABLE)


def test_unknown_year_without_table_is_blocked():
    day = "2031-03-04"
    state = krx.session(kr_calendar(day), at(day, 10))
    assert not state.open and "휴장일" in state.reason


def test_holiday_blocks_real_order_send_and_records_why(engine):
    day = "2026-12-25"
    now = at(day, 10)
    broker = FakeBroker()
    broker.quote_time = now
    plan = asyncio.run(rb.create_plan(broker, engine, now, inline))
    picks = [{"id": o["id"], "quantity": o["quantity"]} for o in plan["orders"]]
    with pytest.raises(ro.OrderRefused, match="휴장"):
        asyncio.run(rb.approve(broker, engine, plan["id"], rb.Approval(orders=picks, confirm=True), now, inline))
    assert posts(broker) == []
    mandate(engine, broker, days=30)
    entry = auto_run(broker, engine, now)
    assert posts(broker) == [] and any("휴장" in s["reason"] for s in entry["skipped"]), entry


def test_calendar_failure_blocks_real_orders(engine):
    broker = FakeBroker()
    broker.kr_calendar_error = TimeoutError()
    plan = manual_plan(broker, engine)
    picks = [{"id": o["id"], "quantity": o["quantity"]} for o in plan["orders"]]
    with pytest.raises(ro.OrderRefused, match="확인하지 못"):
        asyncio.run(rb.approve(broker, engine, plan["id"], rb.Approval(orders=picks, confirm=True), NOW, inline))
    mandate(engine, broker)
    entry = auto_run(broker, engine)
    assert posts(broker) == [] and any("확인하지 못" in s["reason"] for s in entry["skipped"])
    # Unlike a holiday, an unreadable calendar is reported (Telegram) as a halt.
    assert entry["outcome"] == "halted" and "확인하지 못" in auto.report(entry)


def test_live_watch_approval_checks_the_calendar(engine):
    day = "2026-12-25"
    now = at(day, 10)
    broker = FakeBroker()
    record = dict(id="p1", symbol="005930", name="삼성전자", side="SELL", quantity=1, price=70000,
                  reason="", signal_at=now.isoformat(), created_at=now.isoformat(),
                  expires_at=(now + timedelta(minutes=5)).isoformat(), status="proposed")
    with engine.db() as connection:
        ro.write_setting(connection, ro.ORDERS_KEY, [record])
    with pytest.raises(ro.OrderRefused, match="휴장"):
        asyncio.run(ro.approve(broker, engine, "p1", ro.Approval(quantity=1, confirm=True), now, inline))
    assert posts(broker) == []


@pytest.mark.parametrize("case", ["holiday", "calendar_error", "special_hours"])
def test_strategy_paper_fills_follow_the_krx_calendar(tmp_path, monkeypatch, case):
    from app import strategy_paper as sp
    from test_strategy_paper import FakeNaver, broker_at
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(FakeNaver, "kospi", None)
    engine = Engine(tmp_path / "paper.db")
    now = {"holiday": at("2026-12-25", 10), "calendar_error": NOW, "special_hours": at("2026-11-19", 9, 30)}[case]
    sp.start(engine, sp.StrategyStart(start_krw=10_000_000), now)
    broker = broker_at(now)
    if case == "calendar_error":
        broker.kr_calendar_error = TimeoutError()
    results = asyncio.run(sp.run_all(broker, engine, now, inline))
    assert {r["outcome"] for r in results.values()} == {"skipped"}
    reasons = {s["reason"] for r in results.values() for s in r["skipped"]}
    expected = {"holiday": "휴장", "calendar_error": "확인하지 못", "special_hours": "10:00"}[case]
    assert reasons and all(expected in r for r in reasons), reasons
    state = sp.load(engine)
    assert all(a["month_done"] is None and not a["holdings"] for a in state["accounts"].values())
    if case == "special_hours":       # same day after the late open: fills go through
        later = at("2026-11-19", 10, 5)
        results = asyncio.run(sp.run_all(broker_at(later), engine, later, inline))
        assert {r["outcome"] for r in results.values()} == {"filled"}


def test_allocation_paper_fills_are_blocked_on_a_holiday(tmp_path, monkeypatch):
    from app import allocation as al
    from app import paper_rebalance as pr
    from test_allocation_paper import PaperBroker, balanced
    engine = Engine(tmp_path / "alloc.db")
    al.save(engine, balanced())
    now = at("2026-12-25", 10)
    pr.start(engine, pr.PaperStart(start_krw=10_000_000), now)
    broker = PaperBroker()
    broker.quote_time = now
    entry = asyncio.run(pr.run_once(broker, engine, now, inline))
    assert entry["trades"] == [] and "휴장" in entry["reason"]
