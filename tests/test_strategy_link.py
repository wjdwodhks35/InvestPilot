"""Strategy link: signals become real-account targets (sleeve of the account); orders still need approval."""
import asyncio
import inspect
from datetime import datetime, timedelta

import pytest

from app import allocation as al
from app import rebalance as rb
from app import strategies as st
from app import strategy_link as sl
from app import strategy_paper as sp
from app.engine import Engine
from app.live_watch import KST
from tests.test_rebalance import FakeBroker, holding, inline
from tests.test_strategy_paper import FakeNaver, crash_series

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=KST)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(FakeNaver, "kospi", None)
    e = Engine(tmp_path / "l.db")
    rb.save_settings(e, rb.RebalanceSettings(targets={"005930": 60}, max_plan_krw=4_000_000))
    return e


class Notes:
    base_url = "https://example.test"

    def __init__(self):
        self.sent = []

    async def __call__(self, text):
        self.sent.append(text)


def check(engine, now=NOW, notify=None, force=False):
    return asyncio.run(sl.check(engine, now, inline, notify, force))


def test_sleeve_targets_scale_and_floor():
    targets = sl.sleeve_targets({"360750": 0.5, "148070": 0.3333333, "091160": 0.00001}, 15)
    assert targets == {"360750": 7.5, "148070": 4.99}


def test_disabled_link_does_nothing(engine):
    assert check(engine) is None
    assert rb.load(engine)[0].targets == {"005930": 60}


def test_enabling_rewrites_targets_keeps_other_holdings_and_notifies(engine):
    notes = Notes()
    sl.save_settings(engine, sl.LinkSettings(enabled=True, sleeve_pct=20))
    event = check(engine, notify=notes)
    settings = rb.load(engine)[0]
    weights, _ = st.balanced_sp500(FakeNaver().history)
    assert settings.targets == sl.sleeve_targets(weights, 20) and settings.targets["360750"] == 10
    assert settings.keep_untargeted and settings.band_pct == 0 and settings.max_plan_krw == 4_000_000
    assert "월간 신호" in event["reason"]
    text = notes.sent[0]
    assert "계좌의 20%" in text and "직접 승인" in text and "https://example.test/rebalance" in text
    assert "005930: 목표에서 빠짐" in text
    # Same month, nothing changed: no rewrite and no message.
    assert check(engine, NOW + timedelta(hours=1), notes) is None and len(notes.sent) == 1


def test_plan_leaves_holdings_outside_the_strategy_alone(engine):
    sl.save_settings(engine, sl.LinkSettings(enabled=True, sleeve_pct=20))
    check(engine)
    broker = FakeBroker(items=[holding("005930", "삼성전자", "KRW", "60", "70000")],
                        cash={"KRW": "1000000", "USD": "0"}, prices={s: "10000" for s in st.NAMES})
    plan = asyncio.run(rb.create_plan(broker, engine, NOW, inline))
    samsung = next(p for p in plan["positions"] if p["symbol"] == "005930")
    assert samsung["action"] == "유지" and "전략 밖" in samsung["reason"]
    assert all(o["side"] == "BUY" for o in plan["orders"]) and broker.sent == []


def test_crash_switch_moves_domestic_part_to_bonds(engine, monkeypatch):
    notes = Notes()
    sl.save_settings(engine, sl.LinkSettings(enabled=True, sleeve_pct=10))
    check(engine, notify=notes)
    monkeypatch.setattr(FakeNaver, "kospi", crash_series(-0.09))
    tomorrow = NOW + timedelta(days=1)
    event = check(engine, tomorrow, notes)
    assert event["escaped"] and "5거래일" in event["reason"]
    assert rb.load(engine)[0].targets == {"148070": 5.0, "360750": 5.0}
    assert len(notes.sent) == 2 and "국고채" in notes.sent[1]


def test_changing_strategy_or_turning_off(engine):
    sl.save_settings(engine, sl.LinkSettings(enabled=True))
    check(engine)
    sl.save_settings(engine, sl.LinkSettings(enabled=True, strategy="balanced", sleeve_pct=30))
    check(engine)
    targets = rb.load(engine)[0].targets
    assert "360750" not in targets and sum(targets.values()) == pytest.approx(30, abs=0.1)
    sl.save_settings(engine, sl.LinkSettings(enabled=False, strategy="balanced", sleeve_pct=30))
    assert check(engine, NOW + timedelta(days=40)) is None
    assert rb.load(engine)[0].targets == targets      # turning off leaves the targets as they are


def test_applying_an_allocation_turns_the_link_off(engine):
    sl.save_settings(engine, sl.LinkSettings(enabled=True))
    al.save(engine, al.Allocation(sleeves=[{"key": "kr_equity", "weight": 50, "symbols": [{"symbol": "069500"}]},
                                           {"key": "cash", "weight": 50}]))
    assert sl.disable(engine) is True and sl.load(engine)["enabled"] is False
    assert sl.disable(engine) is False


def test_link_never_sends_orders():
    source = inspect.getsource(sl)
    for word in ("trade(", "real_orders", "approve(", "rebalance.execute", "send_one", "cancel("):
        assert word not in source, word


def test_link_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(FakeNaver, "kospi", None)
    monkeypatch.setattr(main, "engine", Engine(tmp_path / "api.db"))
    sp.JOBS.clear()
    with TestClient(main.app) as client:
        state = client.get("/api/strategy-link").json()
        assert state["link"]["enabled"] is False and len(state["link"]["catalog"]) == 3
        assert client.post("/api/strategy-link/check").status_code == 409
        assert client.put("/api/strategy-link", json={"enabled": True, "sleeve_pct": 3}).status_code == 422
        client.put("/api/strategy-link", json={"enabled": True, "sleeve_pct": 15})
        for _ in range(100):
            state = client.get("/api/strategy-link").json()
            if not state["job"]["running"]:
                break
            asyncio.run(asyncio.sleep(0.05))
        assert state["job"]["error"] is None and state["link"]["targets"][0]["pct"] == 7.5
        settings = client.get("/api/rebalance").json()["settings"]
        assert settings["keep_untargeted"] is True and settings["targets"]["360750"] == 7.5
        client.put("/api/allocation", json={"sleeves": [{"key": "kr_equity", "weight": 50, "symbols": [{"symbol": "069500"}]},
                                                        {"key": "cash", "weight": 50}]})
        assert client.post("/api/allocation/apply").json()["link_disabled"] is True
        assert client.get("/api/strategy-link").json()["link"]["enabled"] is False


def test_reenabling_after_targets_were_replaced_applies_again(engine):
    sl.save_settings(engine, sl.LinkSettings(enabled=True))
    check(engine)
    linked = rb.load(engine)[0].targets
    sl.disable(engine)
    rb.save_settings(engine, rb.RebalanceSettings(targets={"069500": 50}))
    sl.save_settings(engine, sl.LinkSettings(enabled=True))
    assert check(engine) is not None and rb.load(engine)[0].targets == linked


def test_link_keeps_protected_symbols(engine):
    rb.save_protected(engine, rb.ProtectedInput(symbols=["360750"]))
    sl.save_settings(engine, sl.LinkSettings(enabled=True, sleeve_pct=20))
    check(engine)
    settings = rb.load(engine)[0]
    assert settings.protected == ["360750"] and "360750" in settings.targets
