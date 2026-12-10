"""Target allocation and paper rebalancing with mocked Toss reads. Nothing reaches the order API."""
import asyncio
import inspect
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from app import allocation as al
from app import paper_rebalance as pr
from app import rebalance as rb
from app import real_orders as ro
from app.engine import Engine
from app.live_watch import KST
from tests.test_rebalance import FakeBroker, holding, inline

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=KST)          # KRX regular session
NIGHT = datetime(2026, 12, 10, 20, 0, tzinfo=KST)        # KRX closed, US not open yet

PRICES = {"069500": "40000", "360750": "20000", "148070": "100000", "005930": "70000"}


class PaperBroker(FakeBroker):
    def __init__(self, **kw):
        super().__init__(items=[holding("005930", "삼성전자", "KRW", "10", "70000")], prices=dict(PRICES), **kw)

    async def trade(self, *args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("paper trading reached the order API")


@pytest.fixture
def engine(tmp_path):
    return Engine(tmp_path / "a.db")


def answers(**kw):
    base = dict(horizon=2, loss=2, goal=2, experience=1, income=2)
    base.update(kw)
    return al.SurveyAnswers(**base)


def balanced():
    rec = al.recommend(answers())
    return al.Allocation(profile=rec["profile"], answers=answers(), sleeves=rec["sleeves"])


# ---------------------------------------------------------------- survey and allocation

def test_survey_scores_to_profiles_with_safety_caps():
    assert al.recommend(answers(horizon=0, loss=0, goal=0, experience=0, income=0))["profile"] == "stable"
    assert al.recommend(answers())["profile"] == "balanced"
    assert al.recommend(answers(horizon=3, loss=3, goal=3, experience=3, income=3))["profile"] == "growth"
    short = al.recommend(answers(horizon=0, loss=3, goal=3, experience=3, income=3))
    assert short["profile"] == "stable" and short["reasons"]
    needs_money = al.recommend(answers(horizon=3, loss=3, goal=3, experience=3, income=0))
    assert needs_money["profile"] == "balanced"
    rec = al.recommend(answers())
    assert sum(s["weight"] for s in rec["sleeves"]) == 100


def test_allocation_validation():
    with pytest.raises(ValidationError, match="100%"):
        al.Allocation(sleeves=[{"key": "cash", "weight": 90}])
    with pytest.raises(ValidationError, match="종목을 하나 이상"):
        al.Allocation(sleeves=[{"key": "bond", "weight": 50}, {"key": "cash", "weight": 50}])
    with pytest.raises(ValidationError, match="두 자산군"):
        al.Allocation(sleeves=[{"key": "kr_equity", "weight": 50, "symbols": [{"symbol": "069500"}]},
                               {"key": "us_equity", "weight": 50, "symbols": [{"symbol": "069500"}]}])


def test_targets_split_class_weight_and_leave_cash():
    allocation = al.Allocation(sleeves=[
        {"key": "kr_equity", "weight": 25, "symbols": [{"symbol": "069500"}, {"symbol": "005930"}]},
        {"key": "us_equity", "weight": 35, "symbols": [{"symbol": "360750"}]},
        {"key": "bond", "weight": 30, "symbols": [{"symbol": "148070"}]},
        {"key": "cash", "weight": 10}], drift_band_pct=5)
    assert al.targets(allocation) == {"069500": 12.5, "005930": 12.5, "360750": 35.0, "148070": 30.0}


def test_apply_copies_targets_into_rebalancing_and_invalidates_mandate(engine):
    from app import rebalance_auto as ra
    rb.save_settings(engine, rb.RebalanceSettings(targets={"005930": 50}, max_plan_krw=2_000_000))
    before = ra.fingerprint(rb.load(engine)[0])
    with pytest.raises(ValueError):
        al.apply(engine, NOW)
    al.save(engine, balanced())
    saved, applied = al.load(engine)
    assert applied is None and not al.applied_matches(saved, rb.load(engine)[0])
    settings = al.apply(engine, NOW)
    assert settings.targets == {"069500": 25.0, "360750": 35.0, "148070": 30.0}
    assert settings.band_pct == 5 and settings.max_plan_krw == 2_000_000
    assert al.load(engine)[1] == NOW.isoformat() and al.applied_matches(saved, rb.load(engine)[0])
    assert ra.fingerprint(rb.load(engine)[0]) != before


def test_drift_flags_classes_beyond_band_and_periodic_review():
    allocation = balanced()
    positions = [{"symbol": "069500", "current_pct": "27"}, {"symbol": "360750", "current_pct": "33"},
                 {"symbol": "148070", "current_pct": "31"}]
    calm = al.drift(allocation, positions, "9", NOW.isoformat(), NOW)
    assert not calm["due"]
    moved = [{"symbol": "069500", "current_pct": "32"}, {"symbol": "360750", "current_pct": "28"},
             {"symbol": "148070", "current_pct": "31"}]
    result = al.drift(allocation, moved, "9", NOW.isoformat(), NOW)
    assert result["due"] and any("국내주식" in r for r in result["reasons"])
    late = al.drift(allocation, positions, "9", (NOW - timedelta(days=95)).isoformat(), NOW)
    assert late["due"] and "3개월" in late["reasons"][0]
    other = al.drift(allocation, positions + [{"symbol": "AAPL", "current_pct": "6"}], "3", None, NOW)
    assert other["due"] and other["classes"][-1]["name"] == "기타"


# ---------------------------------------------------------------- paper trading

def run(broker, engine, now=NOW):
    return asyncio.run(pr.run_once(broker, engine, now, inline))


def test_paper_buys_toward_allocation_and_tracks_value(engine):
    al.save(engine, balanced())
    pr.start(engine, pr.PaperStart(start_krw=10_000_000), NOW)
    broker = PaperBroker()
    result = run(broker, engine)
    assert result["outcome"] == "filled" and broker.sent == []
    state = pr.load(engine)
    held = {s: int(h["quantity"]) for s, h in state["holdings"].items()}
    # 25% / 35% / 30% of 10,000,000 at the quoted price (already on the tick grid)
    assert held == {"069500": 62, "360750": 175, "148070": 30}
    assert state["cash"]["KRW"] != "10000000" and state["start_nav"] and state["benchmark_start"] == "40000"
    view = pr.view(state, balanced(), NOW)
    assert view["performance"]["days"] == 1 and not view["drift"]["due"]
    # Prices move: KR equity up 30% -> its class drifts beyond the band, and the next run sells it back.
    broker.prices["069500"] = "52000"
    asyncio.run(pr.refresh_value(broker, engine, NOW + timedelta(days=1), inline))
    view = pr.view(pr.load(engine), balanced(), NOW + timedelta(days=1))
    assert float(view["performance"]["return_pct"]) > 0 and float(view["performance"]["benchmark_return_pct"]) == 30
    assert view["drift"]["due"]
    broker.quote_time = NOW + timedelta(days=1)
    second = run(broker, engine, NOW + timedelta(days=1))
    assert any(t["symbol"] == "069500" and t["side"] == "SELL" for t in second["trades"])
    broker.prices["069500"] = "30000"
    asyncio.run(pr.refresh_value(broker, engine, NOW + timedelta(days=2), inline))
    perf = pr.view(pr.load(engine))["performance"]
    assert float(perf["max_drawdown_pct"]) < 0


def test_paper_waits_for_market_hours_and_respects_limits(engine):
    al.save(engine, balanced())
    pr.start(engine, pr.PaperStart(start_krw=10_000_000), NOW)
    night = PaperBroker()
    night.quote_time = NIGHT
    closed = run(night, engine, NIGHT)
    assert closed["outcome"] == "skipped" and "정규장" in closed["reason"]
    pr.set_options(engine, pr.PaperOptions(auto=True, limits=pr.Limits(per_run_krw=1_000_000, daily_krw=1_500_000,
                                                                      min_cash_krw=0)))
    first = run(PaperBroker(), engine)
    spent = sum(t["quantity"] * int(t["price"]) for t in pr.load(engine)["trades"])
    assert first["outcome"] == "filled" and spent <= 1_000_000
    assert first["trades"][0]["name"] == "TIGER 미국S&P500" and not first["warnings"]
    run(PaperBroker(), engine)
    spent = sum(t["quantity"] * int(t["price"]) for t in pr.load(engine)["trades"])
    assert spent <= 1_500_000
    third = run(PaperBroker(), engine)
    assert third["outcome"] == "skipped"


def test_paper_needs_an_account_and_targets(engine):
    with pytest.raises(rb.PlanError, match="모의투자 계좌"):
        run(PaperBroker(), engine)
    pr.start(engine, pr.PaperStart(), NOW)
    with pytest.raises(rb.PlanError, match="목표"):
        run(PaperBroker(), engine)


def test_paper_falls_back_to_rebalancing_targets(engine):
    rb.save_settings(engine, rb.RebalanceSettings(targets={"069500": 50}))
    pr.start(engine, pr.PaperStart(start_krw=1_000_000), NOW)
    run(PaperBroker(), engine)
    assert int(pr.load(engine)["holdings"]["069500"]["quantity"]) == 12


def test_paper_code_never_sends_orders():
    source = inspect.getsource(pr) + inspect.getsource(al)
    for word in ("trade(", "real_orders", "approve(", "rebalance.execute", "send_one", "cancel("):
        assert word not in source, word


def test_paper_api_never_reaches_the_order_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setenv("INVESTPILOT_REAL_ORDERS", "true")
    monkeypatch.setattr(main, "engine", Engine(tmp_path / "api.db"))
    fake = PaperBroker()
    fake.quote_time = None
    owner = main.broker_accounts.get("owner")["broker"]
    monkeypatch.setattr(owner, "read", fake.read)
    monkeypatch.setattr(owner, "trade", fake.trade)
    monkeypatch.setattr(owner, "account", "1")
    monkeypatch.setattr(rb.krx_calendar, "session", lambda calendar, now: rb.krx_calendar.Session(True))
    with TestClient(main.app) as client:
        assert client.get("/allocation").status_code == 200
        state = client.get("/api/allocation").json()
        assert state["allocation"] is None and len(state["questions"]) == 5
        rec = client.post("/api/allocation/recommend", json=answers().model_dump()).json()
        assert rec["name"] == "중립형"
        body = {"profile": rec["profile"], "answers": answers().model_dump(), "sleeves": rec["sleeves"],
                "drift_band_pct": 5, "review_months": 3}
        assert client.put("/api/allocation", json={**body, "sleeves": rec["sleeves"][:2]}).status_code == 422
        assert client.put("/api/allocation", json=body).status_code == 200
        check = client.post("/api/allocation/check").json()
        assert check["due"] and check["classes"][-1]["name"] == "기타"   # holds 005930 only
        assert client.get("/api/rebalance").json()["settings"]["targets"] == {}
        assert client.post("/api/allocation/apply").json()["settings"]["band_pct"] == 5
        assert client.get("/api/allocation").json()["applied"] is True
        assert client.post("/api/paper/run").status_code == 409
        started = client.post("/api/paper/start", json={"start_krw": 5_000_000}).json()
        assert started["paper"]["cash"]["KRW"] == "5000000"
        ran = client.post("/api/paper/run").json()
        assert ran["run"]["outcome"] == "filled" and ran["paper"]["performance"]["trades"] == 3
        assert client.post("/api/paper/refresh").status_code == 200
        assert client.put("/api/paper/options", json={"auto": True, "limits": None}).json()["paper"]["auto"] is True
    assert fake.sent == []
