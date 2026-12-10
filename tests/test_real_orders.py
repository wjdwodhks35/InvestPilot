import asyncio
import pathlib
from datetime import datetime, timedelta

import pytest

from app import real_orders as ro
from app.broker import TossBroker
from app.engine import Engine
from app.live_watch import KST

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=KST)


def item(**change):
    row = {"symbol": "005930", "name": "삼성전자", "group": "candidate", "currency": "KRW", "price": 70_050,
           "quantity": None, "fresh": True,
           "signal": {"action": "buy", "reason": "돌파", "at": "2026-12-09T00:55:00+00:00"}}
    return {**row, **change}


class FakeBroker:
    def __init__(self, price=70_100, sellable="10", power="10000000"):
        self.price, self.sellable, self.power = price, sellable, power
        self.sent = []

    async def read(self, path, account=False, client=None, params=None):
        if path == "/api/v1/prices":
            return [{"symbol": params["symbols"], "currency": "KRW", "lastPrice": str(self.price)}]
        if path == "/api/v1/sellable-quantity":
            return {"sellableQuantity": self.sellable}
        if path == "/api/v1/buying-power":
            return {"currency": "KRW", "cashBuyingPower": self.power}
        if path == "/api/v1/market-calendar/KR":
            day = NOW.date().isoformat()
            return {"today": {"date": day, "regularMarket": {"startTime": f"{day}T09:00:00+09:00",
                                                             "endTime": f"{day}T15:30:00+09:00"}}}
        raise AssertionError(path)

    async def trade(self, method, path, body=None):
        self.sent.append((method, path, body))
        if path == "/api/v1/orders":
            return {"orderId": "order-1", "clientOrderId": body["clientOrderId"]}
        return {"status": "PENDING", "execution": {"filledQuantity": "0", "averageFilledPrice": None}}


async def inline(fn, *args):
    return fn(*args)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    e = Engine(tmp_path / "p.db")
    ro.save_settings(e, ro.RealOrderSettings(enabled=True, per_order_krw=300_000, daily_buy_krw=500_000))
    return e


def approve(broker, engine, record, quantity=None, now=NOW, confirm=True):
    approval = ro.Approval(quantity=quantity or record["quantity"], confirm=confirm)
    return asyncio.run(ro.approve(broker, engine, record["id"], approval, now, inline))


def test_tick_size_and_marketable_limit_price():
    assert ro.limit_price(70_050, "BUY") == 70_100
    assert ro.limit_price(70_050, "SELL") == 70_000
    assert ro.limit_price(1_999, "BUY") == 1_999
    assert ro.limit_price(4_998, "BUY") == 5_000
    assert ro.limit_price(612_345, "SELL") == 612_000


def test_signals_become_single_proposals_within_limits(engine):
    records = ro.propose(engine, [item()], NOW)
    assert len(records) == 1
    proposal = records[0]
    assert proposal["side"] == "BUY" and proposal["price"] == 70_100 and proposal["quantity"] == 4
    assert ro.propose(engine, [item()], NOW + timedelta(seconds=4)) == records
    sell = item(symbol="000660", group="holding", quantity="3", price=180_050,
                signal={"action": "reduce", "reason": "이탈", "at": "2026-12-09T00:55:00+00:00"})
    records = ro.propose(engine, [sell], NOW)
    assert records[0]["side"] == "SELL" and records[0]["quantity"] == 3 and records[0]["price"] == 180_000


@pytest.mark.parametrize("change", [
    {"fresh": False}, {"currency": "USD"}, {"signal": {"action": "hold", "at": "x"}},
    {"group": "holding"}, {"price": 400_000},
])
def test_no_proposal_for_unusable_signals(engine, change):
    assert ro.propose(engine, [item(**change)], NOW) == []


def test_no_proposals_when_switched_off(engine, monkeypatch):
    assert ro.propose(engine, [item()], NOW.replace(hour=15, minute=25)) == []
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "false")
    assert ro.propose(engine, [item()], NOW) == []
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    ro.save_settings(engine, ro.RealOrderSettings(enabled=False))
    assert ro.propose(engine, [item()], NOW) == []


def test_approval_sends_one_limit_order_and_blocks_repeat(engine):
    record = ro.propose(engine, [item()], NOW)[0]
    broker = FakeBroker()
    result = approve(broker, engine, record, quantity=2)
    assert result["status"] == "sent" and result["order_id"] == "order-1"
    method, path, body = broker.sent[0]
    assert (method, path) == ("POST", "/api/v1/orders")
    assert body == {"clientOrderId": record["id"], "symbol": "005930", "side": "BUY", "orderType": "LIMIT",
                    "timeInForce": "DAY", "quantity": "2", "price": "70100"}
    with pytest.raises(ro.OrderRefused, match="이미 처리"):
        approve(broker, engine, record, quantity=2)
    assert len(broker.sent) == 1
    # A later signal for the same symbol and side does not propose again the same day.
    later = item(signal={"action": "buy", "reason": "돌파", "at": "2026-12-09T01:30:00+00:00"})
    assert len(ro.propose(engine, [later], NOW + timedelta(minutes=35))) == 1


@pytest.mark.parametrize("kwargs, broker, message", [
    ({"confirm": False}, FakeBroker(), "확인하고"),
    ({"quantity": 5}, FakeBroker(), "제안 수량"),
    ({"now": NOW + timedelta(minutes=6)}, FakeBroker(), "승인 시간"),
    ({}, FakeBroker(price=71_000), "1%"),
    ({}, FakeBroker(power="100000"), "매수 가능 금액"),
])
def test_approval_refusals_send_nothing(engine, kwargs, broker, message):
    record = ro.propose(engine, [item()], NOW)[0]
    with pytest.raises(ro.OrderRefused, match=message):
        approve(broker, engine, record, **kwargs)
    assert broker.sent == []


def test_approval_refused_after_regular_session(engine):
    record = ro.propose(engine, [item()], NOW.replace(hour=15, minute=18))[0]
    broker = FakeBroker()
    with pytest.raises(ro.OrderRefused, match="정규장"):
        approve(broker, engine, record, now=NOW.replace(hour=15, minute=21))
    assert broker.sent == []


def test_daily_buy_limit_and_sellable_quantity(engine):
    first = ro.propose(engine, [item()], NOW)[0]
    approve(FakeBroker(), engine, first)
    other = item(symbol="035420", price=70_050)
    second = ro.propose(engine, [other], NOW)[0]
    with pytest.raises(ro.OrderRefused, match="오늘 매수 한도"):
        approve(FakeBroker(), engine, second)
    sell = item(symbol="000660", group="holding", quantity="3", price=70_050,
                signal={"action": "reduce", "reason": "이탈", "at": "2026-12-09T00:55:00+00:00"})
    record = ro.propose(engine, [sell], NOW)[0]
    with pytest.raises(ro.OrderRefused, match="매도 가능 수량"):
        approve(FakeBroker(sellable="1"), engine, record)


def test_unknown_outcome_can_be_retried_with_same_client_order_id(engine):
    record = ro.propose(engine, [item()], NOW)[0]

    class Flaky(FakeBroker):
        async def trade(self, method, path, body=None):
            self.sent.append((method, path, body))
            if len(self.sent) == 1:
                raise TimeoutError()
            return {"orderId": "order-1", "clientOrderId": body["clientOrderId"]}

    broker = Flaky()
    assert approve(broker, engine, record)["status"] == "unknown"
    assert approve(broker, engine, record, now=NOW + timedelta(minutes=2))["status"] == "sent"
    assert broker.sent[0][2]["clientOrderId"] == broker.sent[1][2]["clientOrderId"] == record["id"]


def test_refresh_cancel_and_dismiss(engine):
    record = ro.propose(engine, [item()], NOW)[0]
    broker = FakeBroker()
    approve(broker, engine, record)
    stored = asyncio.run(ro.cancel(broker, engine, record["id"], inline))
    assert broker.sent[1][:2] == ("POST", "/api/v1/orders/order-1/cancel")
    assert stored["broker_status"] == "PENDING"
    other = ro.propose(engine, [item(symbol="035420")], NOW)[0]
    assert ro.dismiss(engine, other["id"])["status"] == "dismissed"
    with pytest.raises(ro.OrderRefused):
        ro.dismiss(engine, other["id"])


def test_broker_trade_requires_server_switch_and_allowlist(monkeypatch):
    broker = TossBroker(None)
    broker.account = "1"
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "false")
    with pytest.raises(ro.OrderRefused):
        asyncio.run(broker.trade("POST", "/api/v1/orders", {}))
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    for method, path in [("GET", "/api/v1/orders"), ("POST", "/api/v1/orders/x/modify"),
                         ("DELETE", "/api/v1/orders/x"), ("POST", "/api/v1/conditional-orders")]:
        with pytest.raises(ValueError, match="허용 경로"):
            asyncio.run(broker.trade(method, path, {}))


def test_research_code_never_imports_real_orders():
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    for path in [*root.glob("experiments/**/*.py"), root / "engine.py", root / "collection.py",
                 root / "integrations.py", root / "mcp_server.py"]:
        assert "real_orders" not in path.read_text(encoding="utf-8"), path
