from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.dashboard_signals import dashboard_signals
from app.live_watch import KST

NOW = datetime(2026, 12, 9, 11, tzinfo=KST)


def holding(symbol, price, **overrides):
    return {"symbol": symbol, "name": symbol, "group": "holding", "price": price,
            "currency": "KRW", "at": NOW.isoformat(), "rule": {"exit": 100},
            "sell_review_price": {"price": 95}, "sell_target_price": {"price": 108}, **overrides}


def candles(*day_prices):
    return {"candles": [{"timestamp": at.isoformat(), "currency": "KRW",
                         "lowPrice": price, "highPrice": price, "closePrice": price} for at, price in day_prices]}


def test_four_groups_use_prior_close_and_exact_review_band():
    rows = [holding("005930", 106), holding("000660", 95), holding("000020", 102),
            holding("000040", 109), holding("000050", 50, at=None), holding("000060", 50, group="candidate")]
    data = {(row["symbol"]): (NOW, candles((NOW - timedelta(days=1), 100), (NOW, 106))) for row in rows}
    signals = dashboard_signals(rows, data, NOW, 2)
    groups = signals["groups"]
    assert [r["change"] for r in groups["up"]] == [9, 6]
    assert [r["change"] for r in groups["down"]] == [-5]
    assert [(r["symbol"], r["reached"], r["lower"], r["upper"]) for r in groups["exit"]] == [
        ("000660", True, 100, 102), ("000020", False, 100, 102),
    ]
    assert [(r["symbol"], r["reached"], r["lower"], r["upper"]) for r in groups["target"]] == [
        ("000040", True, 106, 108), ("005930", False, 106, 108),
    ]
    assert signals["movement_count"] == signals["quote_count"] == 4


def test_stale_quote_and_newer_daily_bar_are_excluded():
    rows = [holding("005930", 95, at=(NOW - timedelta(days=5)).isoformat()),
            holding("000660", 95, at=(NOW - timedelta(days=2)).isoformat(), level={"as_of": "2026-12-08"}),
            holding("000020", 101, sell_target_price=None)]
    signals = dashboard_signals(rows, {}, NOW, 2)
    assert signals["movement_count"] == 0
    assert signals["review_counts"] == {"exit": 1, "target": 0}
    assert [row["symbol"] for row in signals["groups"]["exit"]] == ["000020"]


def test_dashboard_endpoint_only_uses_current_holdings_and_account_engine(monkeypatch):
    from app import main

    now = datetime.now(KST)
    rows = [holding("005930", 101, at=now.isoformat()), holding("000660", 101, group="candidate", at=now.isoformat())]
    account_engine = object()

    def snapshot(engine, connected, at, universe):
        assert engine is account_engine
        assert [row["symbol"] for row in universe] == ["005930"]
        return universe

    broker = SimpleNamespace(
        engine=account_engine, connected=False, watch_candles={}, live_watch=SimpleNamespace(snapshot=snapshot),
        status=lambda: {"configured": True},
        watch_data={"items": rows, "holdings_at": now.isoformat(), "at": now.isoformat(), "errors": {}},
    )
    monkeypatch.setattr(main.broker_accounts, "get", lambda _: {"broker": broker})
    client = TestClient(main.app)
    url = "/api/dashboard/holding-signals"
    data = client.get(url).json()
    assert data["holdings_count"] == 1
    assert data["groups"]["exit"][0]["symbol"] == "005930"
    broker.watch_data["errors"]["holdings"] = "error"
    data = client.get(url).json()
    assert data["holdings_current"] is False and not any(data["groups"].values())
    client.close()
