"""Rebalancing with mocked Toss responses shaped like the official OpenAPI spec.
No test talks to the real Toss API."""
import asyncio
import pathlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app import rebalance as rb
from app import real_orders as ro
from app.engine import Engine
from app.live_watch import KST

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=KST)          # KRX regular session
US_NOW = datetime(2026, 12, 10, 23, 40, tzinfo=KST)      # US regular session (KST)


def holding(symbol, name, currency, quantity, price):
    return {"symbol": symbol, "name": name, "marketCountry": "KR" if currency == "KRW" else "US",
            "currency": currency, "quantity": quantity, "lastPrice": price, "averagePurchasePrice": price}


class FakeBroker:
    def __init__(self, items=None, cash=None, open_orders=None, prices=None, power=None):
        self.items = items if items is not None else [
            holding("005930", "삼성전자", "KRW", "60", "70000"),      # 4,200,000
            holding("000660", "SK하이닉스", "KRW", "2", "180000"),    #   360,000
            holding("AAPL", "Apple", "USD", "3", "200.00"),          # 600 USD = 840,000
        ]
        self.cash = cash or {"KRW": "600000", "USD": "0"}
        self.open_orders = open_orders or []
        self.prices = prices or {}
        self.power = power  # overrides buying power read at send time
        self.sent = []
        self.details = {}
        self.fail_send = None
        self.account = "1"
        self.quote_time = NOW          # None -> the real clock (browser check)
        self.history = []              # today's CLOSED orders
        self.kr_calendar = None        # None -> a normal KRX day (09:00-15:30) on the quote date
        self.kr_calendar_error = None

    def price_of(self, symbol):
        if symbol in self.prices:
            return self.prices[symbol]
        return next(i["lastPrice"] for i in self.items if i["symbol"] == symbol)

    async def read(self, path, account=False, client=None, params=None):
        if path == "/api/v1/holdings":
            assert account
            return {"totalPurchaseAmount": {}, "marketValue": {}, "profitLoss": {}, "dailyProfitLoss": {},
                    "items": self.items}
        if path == "/api/v1/buying-power":
            currency = params["currency"]
            value = (self.power or self.cash)[currency]
            return {"currency": currency, "cashBuyingPower": value}
        if path == "/api/v1/orders":
            assert account
            rows = self.open_orders if params["status"] == "OPEN" else self.history
            return {"orders": rows, "nextCursor": None, "hasNext": False}
        if path == "/api/v1/commissions":
            return [{"marketCountry": "KR", "commissionRate": "0.00015", "startDate": "2026-01-01", "endDate": None},
                    {"marketCountry": "US", "commissionRate": "0.001", "startDate": None, "endDate": None}]
        if path == "/api/v1/exchange-rate":
            return {"baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1400",
                    "validFrom": "2026-12-01T00:00:00Z", "validUntil": "2027-01-01T00:00:00Z"}
        if path == "/api/v1/prices":
            out = []
            stamp = (self.quote_time or datetime.now(timezone.utc)).isoformat()
            for symbol in params["symbols"].split(","):
                currency = "KRW" if symbol.isdigit() else "USD"
                out.append({"symbol": symbol, "currency": currency, "lastPrice": self.price_of(symbol),
                            "timestamp": stamp})
            return out
        if path == "/api/v1/stocks":
            self.stock_reads = getattr(self, "stock_reads", 0) + 1
            stock_names = {"MSFT": "마이크로소프트", "360750": "TIGER 미국S&P500"}
            return [{"symbol": s, "name": stock_names[s]} for s in params["symbols"].split(",") if s in stock_names]
        if path == "/api/v1/sellable-quantity":
            return {"sellableQuantity": next(i["quantity"] for i in self.items if i["symbol"] == params["symbol"])}
        if path == "/api/v1/market-calendar/KR":
            if self.kr_calendar_error:
                raise self.kr_calendar_error
            if self.kr_calendar is not None:
                return self.kr_calendar
            day = (self.quote_time or datetime.now(timezone.utc)).astimezone(KST).date().isoformat()
            return {"today": {"date": day, "regularMarket": {"startTime": f"{day}T09:00:00+09:00",
                                                             "endTime": f"{day}T15:30:00+09:00"}},
                    "previousBusinessDay": {}, "nextBusinessDay": {}}
        if path == "/api/v1/market-calendar/US":
            return {"today": {"date": "2026-12-10", "dayMarket": None, "preMarket": None, "afterMarket": None,
                              "regularMarket": {"startTime": "2026-12-10T23:30:00+09:00",
                                                "endTime": "2026-12-11T06:00:00+09:00"}},
                    "previousBusinessDay": {}, "nextBusinessDay": {}}
        raise AssertionError(path)

    async def trade(self, method, path, body=None):
        if not ro.server_enabled():
            raise ro.OrderRefused("서버에서 실주문이 꺼져 있습니다.")
        self.sent.append((method, path, body))
        if method == "POST" and path == "/api/v1/orders":
            if self.fail_send:
                raise self.fail_send
            if body["side"] == "SELL":
                # Model an immediate fill: sale proceeds show up in buying power.
                currency = "KRW" if body["symbol"].isdigit() else "USD"
                self.cash[currency] = str(Decimal(self.cash[currency]) + Decimal(body["quantity"]) * Decimal(body["price"]))
            return {"orderId": "o-" + body["symbol"], "clientOrderId": body["clientOrderId"]}
        if method == "GET":
            return self.details[path.rsplit("/", 1)[1]]
        return {}


async def inline(fn, *args):
    return fn(*args)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    e = Engine(tmp_path / "p.db")
    ro.save_settings(e, ro.RealOrderSettings(enabled=True))
    rb.save_settings(e, rb.RebalanceSettings(targets={"005930": 50, "000660": 20, "AAPL": 20}, band_pct=2,
                                             max_plan_krw=5_000_000))
    return e


def plan_for(broker, engine, now=NOW):
    return asyncio.run(rb.create_plan(broker, engine, now, inline))


def approve(broker, engine, plan, picks=None, now=NOW, confirm=True):
    picks = picks or [{"id": o["id"], "quantity": o["quantity"]} for o in plan["orders"]]
    return asyncio.run(rb.approve(broker, engine, plan["id"], rb.Approval(orders=picks, confirm=confirm), now, inline))


def by_symbol(rows):
    return {r["symbol"]: r for r in rows}


def test_plan_compares_weights_and_previews_orders_without_sending(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    assert broker.sent == []
    # total = 4,200,000 + 360,000 + 840,000 (3 x $200 x 1,400) + 600,000 cash = 6,000,000 KRW
    assert plan["total_krw"] == "6000000" and plan["cash_target_pct"] == 10.0
    rows = by_symbol(plan["positions"])
    assert rows["005930"]["current_pct"] == 70.0 and rows["005930"]["action"] == "축소"
    assert "20.0%p 높음" in rows["005930"]["reason"]
    assert rows["000660"]["action"] == "확대" and rows["AAPL"]["action"] == "확대"
    # No USD cash and no FX conversion: the AAPL buy is explained, not ordered.
    assert "USD 현금이 부족" in rows["AAPL"]["note"]
    # Sells come first. 005930: (4,200,000 - 3,000,000) / 70,000 -> 17 shares.
    assert [(o["symbol"], o["side"], o["quantity"]) for o in plan["orders"]] == [
        ("005930", "SELL", 17), ("000660", "BUY", 4)]
    sell, buy = plan["orders"]
    assert (sell["price"], sell["amount"], sell["commission"], sell["tax"]) == ("70000", "1190000", "178", "2380")
    assert (buy["price"], buy["amount"], buy["commission"], buy["tax"]) == ("180000", "720000", "108", "0")
    assert plan["gross_krw"] == "1910000" and plan["cost"]["KRW"] == "2666"
    after = plan["after"]
    # 600,000 + 1,190,000 - 178.5 - 2,380 - 720,000 - 108
    assert after["cash"]["KRW"] == "1067334"
    weights = by_symbol(after["positions"])
    assert weights["005930"]["quantity"] == "43" and weights["005930"]["pct"] == pytest.approx(50.19)
    assert weights["000660"]["quantity"] == "6" and weights["000660"]["pct"] == pytest.approx(18.01)


def test_band_keeps_positions_close_to_target(engine):
    rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 69, "000660": 6, "AAPL": 14}, band_pct=2))
    plan = plan_for(FakeBroker(), engine)
    assert {r["action"] for r in plan["positions"]} == {"유지"} and plan["orders"] == []


def test_open_orders_excluded_and_untargeted_holdings_reduced(engine):
    broker = FakeBroker(open_orders=[{"orderId": "x", "symbol": "005930", "side": "SELL", "status": "PENDING",
                                      "quantity": "5"}])
    broker.items.append(holding("035420", "NAVER", "KRW", "2", "200000"))
    plan = plan_for(broker, engine)
    rows = by_symbol(plan["positions"])
    assert rows["005930"]["open_order"] and "미체결" in rows["005930"]["note"]
    assert "005930" not in {o["symbol"] for o in plan["orders"]}
    assert rows["035420"]["action"] == "축소" and "목표에 없는" in rows["035420"]["reason"]
    assert any(o["symbol"] == "035420" and o["side"] == "SELL" and o["quantity"] == 2 for o in plan["orders"])
    assert plan["open_orders"][0]["symbol"] == "005930"


def test_us_orders_use_usd_cash_cent_ticks_and_new_target_symbols(engine):
    rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 70, "000660": 6, "AAPL": 14, "MSFT": 5}))
    broker = FakeBroker(cash={"KRW": "600000", "USD": "300"}, prices={"MSFT": "410.123"})
    plan = plan_for(broker, engine)
    # Target 5% of 6,420,000 KRW = 321,000 KRW = $229.29 -> under one share at $410.13: explained, not ordered.
    assert "MSFT" not in {o["symbol"] for o in plan["orders"]}
    rows = by_symbol(plan["positions"])
    assert rows["MSFT"]["current_pct"] == 0.0 and rows["MSFT"]["action"] == "확대"
    assert "1주" in rows["MSFT"]["note"] and rows["MSFT"]["price"] == "410.123"


def test_us_limit_prices_follow_tick_rules():
    assert rb.limit_price(Decimal("410.123"), "BUY", "USD") == Decimal("410.13")
    assert rb.limit_price(Decimal("410.129"), "SELL", "USD") == Decimal("410.12")
    assert rb.limit_price(Decimal("0.51237"), "BUY", "USD") == Decimal("0.5124")
    assert rb.limit_price(Decimal("70050"), "BUY", "KRW") == Decimal("70100")
    assert rb.limit_price(Decimal("70050"), "SELL", "KRW") == Decimal("70000")


def test_missing_fx_blocks_usd_plans(engine):
    broker = FakeBroker()
    original = broker.read

    async def no_fx(path, **kw):
        if path == "/api/v1/exchange-rate":
            return {"baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1400",
                    "validFrom": "2026-01-01T00:00:00Z", "validUntil": "2026-01-02T00:00:00Z"}
        return await original(path, **kw)
    broker.read = no_fx
    with pytest.raises(rb.PlanError, match="환율"):
        plan_for(broker, engine)


def test_settings_validation():
    with pytest.raises(ValidationError):
        rb.RebalanceSettings(targets={"005930": 80, "AAPL": 30})
    with pytest.raises(ValidationError):
        rb.RebalanceSettings(targets={"bad symbol!": 10})
    assert rb.RebalanceSettings(targets={"aapl": 10}).targets == {"AAPL": 10.0}


@pytest.mark.parametrize("case", ["server_off", "account_off", "no_confirm", "expired", "closed",
                                  "more_quantity", "over_limit", "unknown_order"])
def test_refusals_never_send(engine, monkeypatch, case):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    picks = [{"id": o["id"], "quantity": o["quantity"]} for o in plan["orders"]]
    kwargs = {}
    if case == "server_off":
        monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "false")
    elif case == "account_off":
        ro.save_settings(engine, ro.RealOrderSettings(enabled=False))
    elif case == "no_confirm":
        kwargs["confirm"] = False
    elif case == "expired":
        kwargs["now"] = NOW + timedelta(minutes=6)
    elif case == "closed":
        kwargs["now"] = NOW.replace(hour=16)
    elif case == "more_quantity":
        picks[0]["quantity"] += 1
    elif case == "over_limit":
        rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 50, "000660": 20, "AAPL": 20},
                                                      max_plan_krw=1_000_000))
    elif case == "unknown_order":
        picks[0]["id"] = "f" * 32
    with pytest.raises(ro.OrderRefused):
        approve(broker, engine, plan, picks, **kwargs)
    assert broker.sent == []
    assert {o["status"] for o in rb.load(engine)[1][0]["orders"]} == {"planned"}


def test_approval_sends_sells_first_once_and_refuses_a_second_click(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    picks = [{"id": o["id"], "quantity": o["quantity"]} for o in reversed(plan["orders"])]
    result = approve(broker, engine, plan, picks)
    bodies = [body for method, path, body in broker.sent]
    assert [(b["symbol"], b["side"]) for b in bodies] == [("005930", "SELL"), ("000660", "BUY")]
    assert bodies[0] == {"clientOrderId": plan["orders"][0]["id"], "symbol": "005930", "side": "SELL",
                         "orderType": "LIMIT", "timeInForce": "DAY", "quantity": "17", "price": "70000"}
    assert [o["status"] for o in result["orders"]] == ["sent", "sent"] and result["status"] == "active"
    with pytest.raises(ro.OrderRefused, match="이미 처리"):
        approve(broker, engine, plan, picks)
    assert len(broker.sent) == 2


def test_partial_approval_with_smaller_quantity(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    sell = plan["orders"][0]
    result = approve(broker, engine, plan, [{"id": sell["id"], "quantity": 5}])
    assert broker.sent[0][2]["quantity"] == "5"
    assert [o["status"] for o in result["orders"]] == ["sent", "planned"]


def test_price_move_and_missing_cash_hold_orders_back(engine):
    broker = FakeBroker(power={"KRW": "100000", "USD": "0"}, prices={"005930": "71000"})
    plan_broker = FakeBroker()
    plan = plan_for(plan_broker, engine)
    result = approve(broker, engine, plan)
    states = {o["symbol"]: o for o in rb.view(result)["orders"]}
    assert states["005930"]["status"] == "price_moved" and states["005930"]["state"] == "전송 전 중단: 가격 변동"
    assert states["000660"]["status"] == "waiting_cash" and states["000660"]["state"] == "전송 전 중단: 현금 부족"
    assert {o["sent_state"] for o in states.values()} == {"not_sent"}
    assert broker.sent == []
    # Once cash is there, the waiting buy can be approved again within 30 minutes.
    broker.power = {"KRW": "1000000", "USD": "0"}
    broker.quote_time = NOW + timedelta(minutes=10)
    buy = states["000660"]
    result = approve(broker, engine, plan, [{"id": buy["id"], "quantity": buy["quantity"]}],
                     now=NOW + timedelta(minutes=10))
    assert [b["symbol"] for _, _, b in broker.sent] == ["000660"]


def test_unknown_outcome_retries_with_the_same_client_order_id(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    sell = plan["orders"][0]
    broker.fail_send = TimeoutError()
    result = approve(broker, engine, plan, [{"id": sell["id"], "quantity": 17}])
    assert result["orders"][0]["status"] == "unknown"
    broker.fail_send = None
    broker.quote_time = NOW + timedelta(minutes=7)
    result = approve(broker, engine, plan, [{"id": sell["id"], "quantity": 17}], now=NOW + timedelta(minutes=7))
    assert result["orders"][0]["status"] == "sent"
    assert {b["clientOrderId"] for _, _, b in broker.sent} == {sell["id"]}


def test_refused_order_is_final(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    broker.fail_send = ro.OrderRefused("주문 가능 시간이 아닙니다.")
    result = approve(broker, engine, plan, [{"id": plan["orders"][0]["id"], "quantity": 17}])
    assert [o["status"] for o in result["orders"]] == ["refused", "planned"]
    assert rb.view(result)["orders"][0]["state"] == "실패 (주문 안 됨)"


def test_us_orders_only_in_the_us_regular_session(engine):
    rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 70, "000660": 6, "AAPL": 24}))
    broker = FakeBroker(cash={"KRW": "600000", "USD": "1000"})
    broker.quote_time = US_NOW
    plan = plan_for(broker, engine, now=US_NOW)
    aapl = next(o for o in plan["orders"] if o["symbol"] == "AAPL")
    assert aapl["side"] == "BUY" and aapl["market"] == "US" and aapl["price"] == "200"
    with pytest.raises(ro.OrderRefused, match="미국 정규장"):
        approve(broker, engine, plan, [{"id": aapl["id"], "quantity": aapl["quantity"]}], now=US_NOW - timedelta(hours=1))
    result = approve(broker, engine, plan, [{"id": aapl["id"], "quantity": aapl["quantity"]}], now=US_NOW)
    assert broker.sent[0][2]["symbol"] == "AAPL" and broker.sent[0][2]["price"] == "200"
    assert next(o for o in result["orders"] if o["id"] == aapl["id"])["status"] == "sent"


def detail(status, filled, price=None, amount=None, commission="0", tax="0"):
    return {"orderId": "x", "status": status, "execution": {
        "filledQuantity": filled, "averageFilledPrice": price, "filledAmount": amount,
        "commission": commission, "tax": tax, "filledAt": None, "settlementDate": None}}


@pytest.mark.parametrize("status,filled,state", [
    ("FILLED", "17", "체결"), ("PARTIAL_FILLED", "9", "부분체결"), ("PENDING", "0", "미체결"),
    ("REJECTED", "0", "실패"), ("CANCELED", "0", "취소"), ("CANCELED", "3", "부분체결(종료)"),
])
def test_fill_states(engine, status, filled, state):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    sell = plan["orders"][0]
    approve(broker, engine, plan, [{"id": sell["id"], "quantity": 17}])
    broker.details["o-005930"] = detail(status, filled, "70000" if filled != "0" else None)
    result = rb.view(asyncio.run(rb.refresh(broker, engine, plan["id"], inline)))
    assert result["orders"][0]["state"] == state


def test_balance_recomputed_from_actual_fills(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    approve(broker, engine, plan)
    broker.details["o-005930"] = detail("FILLED", "17", "70100", "1191700", "178", "2383")
    broker.details["o-000660"] = detail("PARTIAL_FILLED", "1", "180000", "180000", "27", "0")
    # Toss now reports the new quantities.
    broker.items[0]["quantity"] = "43"
    broker.items[1]["quantity"] = "3"
    result = asyncio.run(rb.refresh(broker, engine, plan["id"], inline))["result"]
    weights = by_symbol(result["positions"])
    assert weights["005930"]["quantity"] == "43" and weights["000660"]["quantity"] == "3"
    # 600,000 + 1,191,700 - 178 - 2,383 - 180,000 - 27
    assert result["cash"]["KRW"] == "1609112"
    assert result["mismatches"] == []
    broker.items[1]["quantity"] = "4"
    result = asyncio.run(rb.refresh(broker, engine, plan["id"], inline))["result"]
    assert result["mismatches"] == [{"symbol": "000660", "expected": "3", "reported": "4"}]


def test_cancel_only_open_orders(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    sell = plan["orders"][0]
    approve(broker, engine, plan, [{"id": sell["id"], "quantity": 17}])
    broker.details["o-005930"] = detail("PENDING", "0")
    asyncio.run(rb.cancel(broker, engine, plan["id"], sell["id"], inline))
    assert ("POST", "/api/v1/orders/o-005930/cancel", {}) in broker.sent
    broker.details["o-005930"] = detail("CANCELED", "0")
    asyncio.run(rb.refresh(broker, engine, plan["id"], inline))
    with pytest.raises(ro.OrderRefused, match="이미 끝난"):
        asyncio.run(rb.cancel(broker, engine, plan["id"], sell["id"], inline))


def test_research_code_never_imports_rebalance():
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    for path in [*root.glob("experiments/**/*.py"), root / "engine.py", root / "collection.py",
                 root / "integrations.py", root / "mcp_server.py"]:
        assert "rebalance" not in path.read_text(encoding="utf-8"), path


def test_plan_route_never_reaches_the_order_api(engine, monkeypatch):
    """The API surface: building a plan uses reads only."""
    import inspect
    source = inspect.getsource(rb.create_plan) + inspect.getsource(rb.read_account) + inspect.getsource(rb.analyze)
    assert "trade(" not in source and "submit(" not in source


def test_api_flow_previews_then_sends_only_on_approval(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    monkeypatch.setattr(main, "engine", Engine(tmp_path / "api.db"))
    fake = FakeBroker()
    owner = main.broker_accounts.get("owner")["broker"]
    monkeypatch.setattr(owner, "read", fake.read)
    monkeypatch.setattr(owner, "trade", fake.trade)
    monkeypatch.setattr(owner, "account", "1")
    fake.quote_time = None
    monkeypatch.setattr(rb.krx_calendar, "session", lambda calendar, now: rb.krx_calendar.Session(True))
    with TestClient(main.app) as client:
        assert client.get("/rebalance").status_code == 200
        state = client.get("/api/rebalance").json()
        assert state["plan"] is None and state["account_enabled"] is False
        bad = client.put("/api/rebalance/settings", json={"targets": {"005930": 90, "AAPL": 20}})
        assert bad.status_code == 422
        saved = client.put("/api/rebalance/settings", json={"targets": {"005930": 50, "000660": 20, "AAPL": 20},
                                                            "band_pct": 2, "max_plan_krw": 5_000_000,
                                                            "kr_sell_tax_pct": 0.2})
        assert saved.status_code == 200
        plan = client.post("/api/rebalance/plan").json()
        assert [o["state"] for o in plan["orders"]] == ["승인 대기", "승인 대기"] and fake.sent == []
        picks = {"confirm": True, "orders": [{"id": o["id"], "quantity": o["quantity"]} for o in plan["orders"]]}
        refused = client.post(f"/api/rebalance/{plan['id']}/approve", json=picks)
        assert refused.status_code == 409 and "승인 모드" in refused.json()["detail"] and fake.sent == []
        client.put("/api/real-orders/settings", json={"enabled": True, "per_order_krw": 300000, "daily_buy_krw": 1000000})
        sent = client.post(f"/api/rebalance/{plan['id']}/approve", json=picks).json()
        assert [o["state"] for o in sent["orders"]] == ["미체결", "미체결"] and len(fake.sent) == 2
        fake.details.update({"o-005930": detail("FILLED", "17", "70000", "1190000", "178", "2380"),
                             "o-000660": detail("PENDING", "0")})
        refreshed = client.post(f"/api/rebalance/{plan['id']}/refresh").json()
        assert [o["state"] for o in refreshed["orders"]] == ["체결", "미체결"]
        assert client.get("/api/rebalance").json()["plan"]["result"]["positions"][0]["quantity"] == "43"


# ---------------------------------------------------------------- binding, freshness, unknown outcomes

def test_plan_is_bound_to_its_account(engine):
    broker = FakeBroker()
    plan = plan_for(broker, engine)
    assert len(plan["account_key"]) == 20  # a hash, not the accountSeq itself
    broker.account = "2"
    with pytest.raises(ro.OrderRefused, match="계좌"):
        approve(broker, engine, plan)
    assert broker.sent == []
    broker.account = ""
    with pytest.raises(rb.PlanError, match="계좌"):
        plan_for(broker, engine)


def test_stale_quotes_are_left_out_and_refused_at_send_time(engine):
    broker = FakeBroker()
    broker.quote_time = NOW - timedelta(minutes=5)
    plan = plan_for(broker, engine)
    assert plan["orders"] == []
    assert "오래되어" in by_symbol(plan["positions"])["005930"]["note"]
    broker.quote_time = NOW
    plan = plan_for(broker, engine)
    broker.quote_time = NOW - timedelta(minutes=2)
    result = rb.view(approve(broker, engine, plan))
    assert {o["status"] for o in result["orders"]} == {"stale_quote"} and broker.sent == []
    assert {o["sent_state"] for o in result["orders"]} == {"not_sent"}


def unknown_sell(engine, broker):
    plan = plan_for(broker, engine)
    sell = plan["orders"][0]
    broker.fail_send = TimeoutError()
    approve(broker, engine, plan, [{"id": sell["id"], "quantity": 17}])
    broker.fail_send = None
    return plan, sell


def test_unknown_outcome_blocks_new_approvals_until_reconciled(engine):
    broker = FakeBroker()
    plan, sell = unknown_sell(engine, broker)
    assert rb.view(rb.load(engine)[1][0])["orders"][0]["sent_state"] == "uncertain"
    other = plan_for(broker, engine)
    with pytest.raises(ro.OrderRefused, match="결과를 모르는"):
        approve(broker, engine, other)
    # One matching order in today's history -> linked; new approvals open again.
    broker.history = [{"orderId": "toss-9", "symbol": "005930", "side": "SELL", "orderType": "LIMIT",
                       "timeInForce": "DAY", "status": "FILLED", "price": "70000", "quantity": "17",
                       "currency": "KRW", "orderedAt": "2026-12-10T10:00:01+09:00",
                       "execution": {"filledQuantity": "17", "averageFilledPrice": "70000",
                                     "filledAmount": "1190000", "commission": "178", "tax": "2380"}}]
    summary = asyncio.run(rb.reconcile(broker, engine, NOW + timedelta(minutes=1), inline))
    assert "연결" in summary[0]
    linked = next(p for p in rb.load(engine)[1] if p["id"] == plan["id"])["orders"][0]
    assert linked["status"] == "sent" and linked["order_id"] == "toss-9" and linked["broker_status"] == "FILLED"
    fresh = plan_for(broker, engine)
    result = approve(broker, engine, fresh)
    assert {o["status"] for o in result["orders"]} == {"sent"}


def test_reconcile_confirms_not_sent_only_after_the_idempotency_window(engine):
    broker = FakeBroker()
    unknown_sell(engine, broker)
    summary = asyncio.run(rb.reconcile(broker, engine, NOW + timedelta(minutes=3), inline))
    assert "10분 전" in summary[0]
    assert rb.unresolved_orders(rb.load(engine)[1])
    summary = asyncio.run(rb.reconcile(broker, engine, NOW + timedelta(minutes=11), inline))
    assert "전송 안 됨" in summary[0] and not rb.unresolved_orders(rb.load(engine)[1])


def test_reconcile_holds_when_holdings_moved_or_matches_are_ambiguous(engine):
    broker = FakeBroker()
    unknown_sell(engine, broker)
    broker.items[0]["quantity"] = "43"
    summary = asyncio.run(rb.reconcile(broker, engine, NOW + timedelta(minutes=11), inline))
    assert "보유 수량 불일치" in summary[0] and rb.unresolved_orders(rb.load(engine)[1])
    row = {"symbol": "005930", "side": "SELL", "status": "FILLED", "price": "70000", "quantity": "17",
           "orderedAt": "2026-12-10T10:00:02+09:00", "execution": {}}
    broker.history = [dict(row, orderId="a"), dict(row, orderId="b")]
    summary = asyncio.run(rb.reconcile(broker, engine, NOW + timedelta(minutes=12), inline))
    assert "후보 2건" in summary[0] and rb.unresolved_orders(rb.load(engine)[1])


def test_person_can_resolve_after_checking_the_toss_app(engine):
    broker = FakeBroker()
    plan, sell = unknown_sell(engine, broker)
    resolved = rb.resolve(engine, plan["id"], sell["id"], rb.Resolution(outcome="not_sent"), NOW)
    assert resolved["orders"][0]["status"] == "not_sent_confirmed"
    with pytest.raises(ro.OrderRefused):
        rb.resolve(engine, plan["id"], sell["id"], rb.Resolution(outcome="checked"), NOW)


def test_history_trimming_keeps_plans_with_unknown_outcomes(engine):
    broker = FakeBroker()
    plan, sell = unknown_sell(engine, broker)
    for _ in range(rb.PLAN_LIMIT + 3):
        plan_for(broker, engine)
    plans = rb.load(engine)[1]
    assert len(plans) == rb.PLAN_LIMIT + 1 and plans[-1]["id"] == plan["id"]
    assert rb.unresolved_orders(plans)


def test_protected_symbols_are_never_traded_and_survive_target_saves(engine):
    broker = FakeBroker()
    broker.items.append(holding("035420", "NAVER", "KRW", "2", "200000"))
    rb.save_protected(engine, rb.ProtectedInput(symbols=["005930", " 035420 ", "aapl"]))
    # Saving targets (screen, allocation or strategy link) keeps the protected list.
    saved = rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 50, "000660": 20, "AAPL": 20}))
    assert saved["protected"] == ["005930", "035420", "AAPL"]
    plan = plan_for(broker, engine)
    rows = by_symbol(plan["positions"])
    for symbol in ("005930", "035420", "AAPL"):
        assert rows[symbol]["action"] == "유지" and "보호 종목" in rows[symbol]["reason"]
    assert {o["symbol"] for o in plan["orders"]} == {"000660"}
    # Cash target = 100 - 20 (000660) - current weights of the protected holdings.
    protected_pct = sum(rows[s]["current_pct"] for s in ("005930", "035420", "AAPL"))
    assert plan["cash_target_pct"] == pytest.approx(80 - protected_pct, abs=0.02)
    after = by_symbol(plan["after"]["positions"])
    assert after["005930"]["quantity"] == "60" and after["005930"]["target_pct"] is None
    with pytest.raises(ValueError):
        rb.ProtectedInput(symbols=["bad symbol!"])


def test_names_come_from_holdings_and_toss_stock_info(engine):
    broker = FakeBroker()
    plan_for(broker, engine)
    assert rb.known_names(engine)["005930"] == "삼성전자"
    names = asyncio.run(rb.names_for(broker, engine, {"005930", "MSFT", "360750", "ZZZZ"}, inline))
    assert names == {"005930": "삼성전자", "MSFT": "마이크로소프트", "360750": "TIGER 미국S&P500"}
    reads = broker.stock_reads
    # Remembered: a second call does not ask Toss again for the known ones.
    asyncio.run(rb.names_for(broker, engine, {"MSFT"}, inline))
    assert broker.stock_reads == reads
    # A target that is not held gets its remembered name in the plan.
    rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 70, "MSFT": 5}))
    plan = plan_for(FakeBroker(prices={"MSFT": "410"}), engine)
    assert by_symbol(plan["positions"])["MSFT"]["name"] == "마이크로소프트"
    held = asyncio.run(rb.held_symbols(FakeBroker(), engine, inline))
    assert {"symbol": "000660", "name": "SK하이닉스"} in held


def test_name_lookup_failure_falls_back_to_codes(engine):
    class Broken(FakeBroker):
        async def read(self, path, **kw):
            if path == "/api/v1/stocks":
                raise RuntimeError("toss down")
            return await super().read(path, **kw)
    assert asyncio.run(rb.names_for(Broken(), engine, {"MSFT"}, inline)) == {}


def test_decimal_target_weights_are_kept_to_two_places():
    s = rb.RebalanceSettings(targets={"148070": 8.57, "133690": 0.42, "360750": 0.2, "305080": 12.345})
    assert s.targets == {"148070": 8.57, "133690": 0.42, "360750": 0.2, "305080": 12.35}


def test_weight_inputs_accept_any_decimal():
    static = pathlib.Path(__file__).resolve().parents[1] / "app" / "static"
    assert 'pctInput.step = "any"' in (static / "rebalance.js").read_text(encoding="utf-8")
    assert 'weight.step = "any"' in (static / "allocation.js").read_text(encoding="utf-8")
