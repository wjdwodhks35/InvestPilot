import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.broker import PAPER_SYMBOLS, TossBroker
from app.engine import Engine
from app.live_watch import KST, LiveWatch, WatchRule, save_rule
from app.watch_market import holding_assessment, refresh_watch

START = datetime(2026, 12, 8, 9, 0, tzinfo=KST)
SYMBOL = "103590"
ROW = {"symbol": SYMBOL, "name": "일진전기", "group": "candidate", "currency": "KRW",
       "price": None, "quote_at": None, "average": None, "level": None}


def tick(watch, engine, minute, price, held=False):
    watch.trade(engine, SYMBOL, price, START + timedelta(minutes=minute), held=held)


def decision(watch, engine, minute, held=False):
    row = {**ROW, "group": "holding" if held else "candidate"}
    return watch.snapshot(engine, True, START + timedelta(minutes=minute), [row])[0]


def test_completed_bars_and_no_orders(tmp_path):
    engine = Engine(tmp_path / "owner.db")
    watch = LiveWatch()
    save_rule(engine, SYMBOL, WatchRule(entry=63800), START)
    for minute, price in [(0, 65000), (5, 63000), (10, 64000)]:
        tick(watch, engine, minute, price)
    assert decision(watch, engine, 10)["signal"]["action"] == "wait"
    tick(watch, engine, 15, 63900)
    buy = decision(watch, engine, 15)
    assert buy["signal"]["action"] == "buy"
    assert buy["signal"]["price"] == 64000
    assert len(buy["history"]) == 1
    assert decision(watch, engine, 15, held=True)["signal"]["action"] == "wait"
    assert decision(watch, engine, 17)["signal"]["action"] == "unavailable"
    assert engine.snapshot()["orders"] == []


def test_connection_gap_and_new_configuration_invalidate_signal(tmp_path):
    engine = Engine(tmp_path / "owner.db")
    watch = LiveWatch()
    save_rule(engine, SYMBOL, WatchRule(exit=63000), START)
    for minute in (0, 5, 10, 15):
        tick(watch, engine, minute, 62900, held=True)
    assert decision(watch, engine, 15, True)["signal"]["action"] == "reduce"
    tick(watch, engine, 20, 62800, held=True)
    assert len(decision(watch, engine, 20, True)["history"]) == 1
    save_rule(engine, SYMBOL, WatchRule(exit=61000), START + timedelta(minutes=20))
    assert decision(watch, engine, 20, True)["signal"]["action"] == "wait"
    tick(watch, engine, 45, 60000, held=True)
    assert decision(watch, engine, 45, True)["signal"]["action"] == "wait"
    watch.reset()
    assert decision(watch, engine, 45, True)["signal"]["action"] == "unavailable"
    assert len(decision(watch, engine, 45, True)["history"]) == 1


def test_subscription_replaces_symbols_and_keeps_paper_feed(tmp_path):
    engine = Engine(tmp_path / "owner.db")
    broker = TossBroker(engine)

    async def scenario():
        messages = asyncio.Queue()

        class Socket:
            async def send(self, value):
                messages.put_nowait(json.loads(value)[0]["codes"])

        worker = asyncio.create_task(broker.send_subscriptions(Socket()))
        try:
            assert set(await asyncio.wait_for(messages.get(), 1)) == PAPER_SYMBOLS
            broker.set_watch_symbols({SYMBOL})
            assert set(await asyncio.wait_for(messages.get(), 1)) == PAPER_SYMBOLS | {SYMBOL}
            with patch("app.broker.datetime", wraps=datetime) as clock:
                clock.now.return_value = START
                broker.consume({
                    "topic": f"trade:kr:{SYMBOL}", "type": "message",
                    "data": {"timestamp": START.isoformat(), "currency": "KRW", "price": "64000"},
                })
            assert SYMBOL in broker.live_watch.instruments
            assert engine.market_state() == []
            broker.set_watch_symbols(set())
            assert set(await asyncio.wait_for(messages.get(), 1)) == PAPER_SYMBOLS
            assert SYMBOL not in broker.live_watch.instruments
            broker.set_watch_symbols(f"{n:06}" for n in range(200))
            assert len(await asyncio.wait_for(messages.get(), 1)) == 100
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


def mock_read(path, *, account=False, client=None, params=None):
    if path == "/api/v1/holdings":
        assert account is True
        return {"items": [
            {"symbol": SYMBOL, "quantity": "2", "name": "일진전기", "currency": "KRW",
             "lastPrice": "64000", "averagePurchasePrice": "60000"},
            {"symbol": "AAPL", "quantity": "1.5", "name": "애플", "currency": "USD",
             "lastPrice": "200", "averagePurchasePrice": "185"},
        ]}
    if path == "/api/v1/rankings":
        return {"rankedAt": (START + timedelta(seconds=1)).isoformat(),
                "rankings": [{"symbol": s, "currency": "KRW"} for s in (SYMBOL, "005930", "069500")]}
    if path == "/api/v1/stocks":
        assert SYMBOL not in params["symbols"]
        return [{"symbol": s, "name": name, "market": "KOSPI", "status": "ACTIVE",
                 "isCommonShare": True, "currency": "KRW", "securityType": security}
                for s, name, security in (("005930", "삼성전자", "STOCK"), ("069500", "ETF", "ETF"))]
    if path == "/api/v1/prices":
        return [{"symbol": code, "timestamp": START.isoformat(),
                 "currency": "USD" if code == "AAPL" else "KRW",
                 "lastPrice": {"AAPL": "204", SYMBOL: "64100", "005930": "218"}[code]}
                for code in params["symbols"].split(",")]
    assert path == "/api/v1/candles"
    assert params["interval"] == "1d"
    currency = "USD" if params["symbol"] == "AAPL" else "KRW"
    return {"candles": [{"timestamp": (START - timedelta(days=20 - i)).isoformat(),
                         "closePrice": str(200 + i), "lowPrice": str(190 + i),
                         "highPrice": str(210 + i), "currency": currency}
                        for i in range(-1, 21)]}


def test_refresh_uses_account_and_real_ranking_with_read_only_requests(tmp_path):
    broker = TossBroker(Engine(tmp_path / "owner.db"))

    async def read(*args, **kwargs):
        return mock_read(*args, **kwargs)

    broker.read = read
    data = asyncio.run(refresh_watch(broker, START))
    assert [(row["symbol"], row["group"]) for row in data["items"]] == [
        (SYMBOL, "holding"), ("AAPL", "holding"), ("005930", "candidate"),
    ]
    assert data["items"][0]["return_pct"] == 6.83
    assert data["items"][1]["price"] == 204
    assert data["items"][2]["level"]["as_of"] == "2026-12-07"
    assert data["items"][2]["level"]["sessions"] == 21
    assert data["items"][2]["buy_review_range"] == {"lower": 210, "upper": 230}
    assert all("buy_review_range" not in row for row in data["items"][:2])
    assert all("sell_review_price" in row and "sell_target_price" in row for row in data["items"][:2])
    assert "sell_review_price" not in data["items"][2] and "sell_target_price" not in data["items"][2]
    assert broker.watch_symbols == {SYMBOL, "005930"}
    assert data["items"][2]["market"] == "KOSPI"
    assert data["scan"]["pool"] == 15 and data["scan"]["passed"] == 1
    assert data["scan"]["eligible"] >= 1 and data["scan"]["ranked"] >= data["scan"]["eligible"]
    assert broker.engine.snapshot()["orders"] == []


def test_feature_routes_use_current_scoped_universe(tmp_path, monkeypatch):
    from app import main

    engine = Engine(tmp_path / "watch-api.db")
    broker = TossBroker(engine)
    broker.watch_data["items"] = [ROW]
    broker.set_watch_symbols({SYMBOL})
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main.broker_accounts, "get", lambda account: {"broker": broker})
    with TestClient(main.app) as client:
        assert client.get("/live-watch").status_code == 200
        assert client.put("/api/live-watch/005930", json={"entry": 100}).status_code == 404
        assert client.put(f"/api/live-watch/{SYMBOL}", json={"entry": 100, "exit": 200}).status_code == 422
        assert client.put(f"/api/live-watch/{SYMBOL}", json={"entry": 63800}).status_code == 200
        items = client.get("/api/live-watch").json()["items"]
        assert len(items) == 1
        assert items[0]["rule"]["entry"] == 63800
        assert items[0]["signal"]["action"] == "unavailable"
        assert "holding_assessment" not in items[0]
        broker.watch_data["items"] = [{**ROW, "group": "holding"}]
        holding = client.get("/api/live-watch").json()["items"][0]
        assert holding["holding_assessment"]["status"] == "unavailable"
        assert "보유내역" in holding["holding_assessment"]["reason"]


@pytest.mark.parametrize("price,distance,trend,exit_price,action,expected", [
    (105, 5, 4, None, "wait", "favorable"),
    (95, -5, -4, None, "wait", "risk"),
    (85, -15, 4, None, "wait", "risk"),
    (105, 5, -4, None, "wait", "neutral"),
    (110, 10, 4, None, "wait", "caution"),
    (102, 2, 4, 100, "wait", "caution"),
    (100, 0, 4, 100, "wait", "caution"),
    (105, 5, 4, 100, "reduce", "risk"),
    (105, 5, None, None, "wait", "unavailable"),
])
def test_holding_assessment(price, distance, trend, exit_price, action, expected):
    row = {
        "currency": "USD", "price": price, "at": START.isoformat(),
        "rule": {"exit": exit_price}, "signal": {"action": action},
        "level": {"as_of": "2026-12-07", "sessions": 60, "low": 90,
                  "ma20": 100, "distance20": distance, "return20": trend},
    }
    assert holding_assessment(row, START, holdings_current=True)["status"] == expected
    assert holding_assessment(row, START, holdings_current=False)["status"] == "unavailable"


def test_holding_assessment_rejects_snapshot_price_and_old_quotes():
    row = {
        "currency": "KRW", "price": 105, "at": None,
        "rule": {"exit": None}, "signal": {"action": "wait"},
        "level": {"as_of": "2026-12-07", "sessions": 60, "low": 90,
                  "ma20": 100, "distance20": 5, "return20": 4},
    }
    assert holding_assessment(row, START, holdings_current=True)["status"] == "unavailable"
    row["at"] = (START - timedelta(days=2)).isoformat()
    assert holding_assessment(row, START, holdings_current=True)["status"] == "unavailable"
    row["at"] = START.isoformat()
    row["level"]["as_of"] = "2026-11-26"
    assert holding_assessment(row, START, holdings_current=True)["status"] == "unavailable"


def test_snapshot_batches_rules_and_handles_empty_universe(tmp_path, monkeypatch):
    from contextlib import contextmanager

    monkeypatch.delenv("INVESTPILOT_DATABASE_URL", raising=False)
    engine = Engine(tmp_path / "watch-query-count.db")
    original_db = engine.db
    statements = []

    @contextmanager
    def traced_db():
        with original_db() as connection:
            connection.connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(engine, "db", traced_db)
    watch = LiveWatch()
    assert watch.snapshot(engine, False, START, []) == []
    assert statements == []

    universe = [{**ROW, "symbol": f"{index:06}"} for index in range(251)]
    save_rule(engine, universe[-1]["symbol"], WatchRule(entry=100, exit=90), START)
    statements.clear()

    rows = watch.snapshot(engine, False, START, universe)
    assert len(rows) == 251
    assert rows[0]["rule"]["entry"] is None
    assert rows[-1]["rule"]["entry"] == 100
    assert sum(statement.startswith("SELECT key, value") for statement in statements) == 2


def test_sell_review_price_uses_ma20_then_recent_low():
    from datetime import timezone as tz
    from app.watch_market import sell_review_price

    now = datetime(2026, 12, 9, 2, 0, tzinfo=tz.utc)
    level = {"as_of": "2026-12-08", "sessions": 60, "low": 50000.0, "high": 80000.0, "ma20": 65432.7, "close": 70000}
    above = sell_review_price({"price": 70000.0, "level": level}, now)
    assert above == {"price": 65432, "basis": "20일선 이탈 확인", "as_of": "2026-12-08"}
    assert sell_review_price({"price": 60000.0, "level": level}, now) == above
    below = sell_review_price({"price": 60000.0, "level": {**level, "close": 60000}}, now)
    assert below["price"] == 50000 and "60거래일 저점" in below["basis"]
    assert sell_review_price({"price": 49000.0, "level": {**level, "close": 60000}}, now) == below
    assert sell_review_price({"price": 70000.0, "level": None}, now) is None
    stale = {**level, "as_of": "2026-11-20"}
    assert sell_review_price({"price": 70000.0, "level": stale}, now) is None
    no_average = {**level, "ma20": None}
    assert sell_review_price({"price": 70000.0, "level": no_average}, now)["price"] == 50000


def test_sell_target_price_keeps_recent_high_when_near_or_crossed():
    from datetime import timezone as tz
    from app.watch_market import sell_target_price

    now = datetime(2026, 12, 9, 2, 0, tzinfo=tz.utc)
    level = {"as_of": "2026-12-08", "sessions": 60, "low": 50000.0, "high": 80000.9, "ma20": 65432.7}
    target = sell_target_price({"price": 70000.0, "level": level}, now)
    assert target == {"price": 80000, "basis": "최근 60거래일 고점", "as_of": "2026-12-08"}
    assert sell_target_price({"price": 79000.0, "level": level}, now) == target
    assert sell_target_price({"price": 81000.0, "level": level}, now) == target
    assert sell_target_price({"price": 70000.0, "level": {**level, "as_of": "2026-11-20"}}, now) is None
    assert sell_target_price({"price": 70000.0, "level": None}, now) is None
