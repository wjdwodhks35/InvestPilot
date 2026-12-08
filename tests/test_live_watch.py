from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.broker import TossBroker
from app.engine import Engine
from app.live_watch import KST, LiveWatch, WatchRule, save_rule

START = datetime(2026, 12, 8, 9, 0, tzinfo=KST)
SYMBOL = "103590"


def tick(watch, engine, minute, price, volume=10):
    watch.trade(engine, SYMBOL, price, volume, START + timedelta(minutes=minute))


def decision(watch, engine, minute):
    return watch.snapshot(engine, True, START + timedelta(minutes=minute))[-1]


def test_completed_bars_volume_and_no_orders(tmp_path):
    engine = Engine(tmp_path / "owner.db")
    watch = LiveWatch()
    save_rule(engine, SYMBOL, WatchRule(entry=63800), START)
    for minute, price, volume in [(0, 65000, 100), (5, 63000, 10), (10, 64000, 20)]:
        tick(watch, engine, minute, price, volume)
    assert decision(watch, engine, 10)["signal"]["action"] == "wait"
    tick(watch, engine, 15, 63900)
    buy = decision(watch, engine, 15)
    assert buy["signal"]["action"] == "buy"
    assert buy["signal"]["price"] == 64000
    assert buy["signal"]["volume"] == 20
    assert buy["signal"]["previous_volume"] == 10
    assert len(buy["history"]) == 1
    assert decision(watch, engine, 17)["signal"]["action"] == "unavailable"
    assert engine.snapshot()["orders"] == []


def test_connection_gap_and_new_configuration_invalidate_signal(tmp_path):
    engine = Engine(tmp_path / "owner.db")
    watch = LiveWatch()
    save_rule(engine, SYMBOL, WatchRule(held=True, exit=63000), START)
    for minute in (0, 5, 10, 15):
        tick(watch, engine, minute, 62900)
    assert decision(watch, engine, 15)["signal"]["action"] == "reduce"
    tick(watch, engine, 20, 62800)
    assert len(decision(watch, engine, 20)["history"]) == 1
    save_rule(engine, SYMBOL, WatchRule(held=True, exit=61000), START + timedelta(minutes=20))
    assert decision(watch, engine, 20)["signal"]["action"] == "wait"
    tick(watch, engine, 45, 60000)
    assert decision(watch, engine, 45)["signal"]["action"] == "wait"
    watch.reset()
    assert decision(watch, engine, 45)["signal"]["action"] == "unavailable"
    assert len(decision(watch, engine, 45)["history"]) == 1


def test_trade_subscription_uses_stock_volume_and_isolates_stores(tmp_path):
    owner = Engine(tmp_path / "owner.db")
    other = Engine(tmp_path / "other.db")
    broker = TossBroker(owner)
    save_rule(owner, SYMBOL, WatchRule(entry=63800), START)

    def frame(minute, price, volume):
        return {
            "topic": f"trade:kr:{SYMBOL}", "type": "message",
            "data": {"timestamp": (START + timedelta(minutes=minute)).isoformat(),
                     "currency": "KRW", "price": str(price), "volume": volume},
        }

    for minute, price, volume in ((0, 64000, "10"), (5, 63000, "10"),
                                  (10, 64000, "20"), (15, 63700, "10")):
        with patch("app.broker.datetime", wraps=datetime) as clock:
            clock.now.return_value = START + timedelta(minutes=minute)
            broker.consume(frame(minute, 99999, "NaN"))
            broker.consume(frame(minute, price, volume))
    assert decision(broker.live_watch, owner, 15)["signal"]["price"] == 64000
    assert decision(LiveWatch(), other, 15)["history"] == []
    assert decision(LiveWatch(), other, 15)["rule"]["entry"] is None
    assert owner.market_state() == []  # New observation-only symbols stay out of the paper feed.


def test_feature_routes_save_settings_and_validate_prices(tmp_path, monkeypatch):
    from app import main

    engine = Engine(tmp_path / "watch-api.db")
    broker = TossBroker(engine)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main.broker_accounts, "get", lambda account: {"broker": broker})
    with TestClient(main.app) as client:
        assert client.get("/live-watch").status_code == 200
        assert client.put("/api/live-watch/999999", json={"entry": 100}).status_code == 404
        assert client.put("/api/live-watch/103590", json={"entry": 100, "exit": 200}).status_code == 422
        assert client.put("/api/live-watch/103590", json={"entry": 63800}).status_code == 200
        items = client.get("/api/live-watch").json()["items"]
        assert items[-1]["rule"]["entry"] == 63800
        assert items[-1]["signal"]["action"] == "unavailable"
