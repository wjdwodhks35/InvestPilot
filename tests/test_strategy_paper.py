"""Strategy signals and the side-by-side strategy paper accounts, with fake Naver and Toss data."""
import asyncio
import inspect
from datetime import date, datetime, timedelta

import pytest

from app import paper_rebalance as pr
from app import rebalance as rb
from app import strategies as st
from app import strategy_data as sd
from app import strategy_paper as sp
from app.engine import Engine
from app.live_watch import KST
from tests.test_rebalance import FakeBroker, inline

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=KST)
NEXT_MONTH = datetime(2027, 1, 4, 10, 0, tzinfo=KST)


def rising(start, step, n=300):
    return [start * (1 + step) ** i for i in range(n)]


def sector_history(up=("091160", "117680", "091180", "102970", "305540", "139230"), down_above=0):
    history = {}
    for index, code in enumerate(st.SECTORS):
        history[code] = rising(10000, 0.003 - index * 0.0001) if code in up else rising(10000, -0.001)
    history[st.BOND] = rising(100000, 0.0001)
    history[st.WORLD] = rising(15000, 0.001)
    history[st.SP500] = rising(20000, 0.001)
    history["KOSPI"] = rising(2500, 0.001)
    return history


# ---------------------------------------------------------------- pure signals

def test_sector_momentum_breadth_and_balanced_weights():
    history = sector_history()
    assert st.top(history, 3) == ["091160", "091180", "102970"]
    assert st.breadth(history) == pytest.approx(6 / 14)
    weights, info = st.balanced(history)
    x = 6 / 14
    assert len(info["sectors"]) == 5 and info["breadth"] == round(x, 4)
    assert weights[st.WORLD] == pytest.approx(0.3 * x)
    assert weights[st.BOND] == pytest.approx(1 - x)
    assert sum(weights.values()) == pytest.approx(1)
    mixed, _ = st.balanced_sp500(history)
    assert mixed[st.SP500] == pytest.approx(0.5) and sum(mixed.values()) == pytest.approx(1)


def test_short_history_sector_is_not_a_candidate():
    history = sector_history()
    history["091160"] = history["091160"][-100:]
    assert "091160" not in st.eligible(history) and "091160" not in st.top(history, 5)


def row(code, close, eps, bps, roe, debt, value=2e9, fy="202512"):
    return dict(code=code, name=f"종목{code}", close=close, trading_value=value,
                annual={fy: {"EPS": eps, "BPS": bps, "ROE": roe, "부채비율": debt}})


def test_value_quality_filters_and_ranks():
    rows = [row(f"{i:06d}", 10000, 1000 + i * 10, 20000 - i * 100, 5 + i, 100) for i in range(30)]
    rows += [row("900001", 10000, 5000, 50000, 30, 250),          # debt too high
             row("900002", 10000, -10, 50000, 30, 50),            # loss
             row("900003", 10000, 5000, 50000, 30, 50, value=5e8),  # illiquid
             row("900004", 10000, 5000, 50000, 30, 50, fy="202612")]  # FY not yet usable
    picks = st.value_quality(rows, date(2026, 12, 10))
    codes = [p["code"] for p in picks]
    assert len(picks) == 10 and not {"900001", "900002", "900003", "900004"} & set(codes)
    assert codes[0] == "000029"   # lowest PER, lowest PBR, highest ROE
    weights, _ = st.sector_value(sector_history(), picks)
    assert sum(weights.values()) == pytest.approx(1) and weights[codes[0]] == pytest.approx(0.05)


def test_fiscal_year_is_used_four_months_after_it_ends():
    annual = {"202412": {"EPS": 1}, "202512": {"EPS": 2}}
    assert st.fiscal_row(annual, date(2026, 3, 31))["EPS"] == 1
    assert st.fiscal_row(annual, date(2026, 4, 1))["EPS"] == 2


def test_naver_parsers():
    xml = ('<chartdata symbol="091160" name="KODEX 반도체" count="3">'
           '<item data="20261208|1|2|1|100|10" /><item data="20261209|1|2|1|101|10" />'
           '<item data="20261210|1|2|1|102|10" /></chartdata>')
    name, bars = sd.parse_candles(xml, "20261210")
    assert name == "KODEX 반도체" and sorted(bars) == ["20261208", "20261209"]
    body = {"financeInfo": {"trTitleList": [{"isConsensus": "N", "key": "202512"}, {"isConsensus": "Y", "key": "202612"}],
                            "rowList": [{"title": "EPS", "columns": {"202512": {"value": "1,234"}, "202612": {"value": "9"}}},
                                        {"title": "부채비율", "columns": {"202512": {"value": "45.5"}}}]}}
    assert sd.parse_annual(body) == {"202512": {"EPS": 1234.0, "부채비율": 45.5}}


# ---------------------------------------------------------------- paper accounts

class FakeNaver:
    calls = 0
    kospi = None   # overrides the KOSPI closes (crash tests)

    def __init__(self, client=None):
        self.history = sector_history()
        if FakeNaver.kospi is not None:
            self.history["KOSPI"] = FakeNaver.kospi

    async def candles(self, symbol, count, before):
        FakeNaver.calls += 1
        if symbol in self.history:
            days = [(date(2025, 1, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(len(self.history[symbol]))]
            return f"이름{symbol}", {d: [c, c, c, c, 1000] for d, c in zip(days, self.history[symbol])}
        bars = {f"202612{d:02d}": [10000, 10000, 10000, 10000, 300_000] for d in range(1, 21)}
        return None, bars

    async def universe(self, market):
        base = 100000 if market == "KOSPI" else 200000
        return [dict(code=f"{base + i:06d}", name=f"{market}{i}") for i in range(40)]

    async def annual(self, code):
        i = int(code) % 100
        return {"202512": {"EPS": 500 + i * 20, "BPS": 15000 - i * 50, "ROE": 5 + i % 20, "부채비율": 80}}


class StrategyBroker(FakeBroker):
    def __init__(self):
        super().__init__(items=[], prices={})
        self.quote_time = None

    def price_of(self, symbol):
        return self.prices.get(symbol, "10000")

    async def trade(self, *args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("strategy paper reached the order API")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(FakeNaver, "kospi", None)
    return Engine(tmp_path / "s.db")


def broker_at(now):
    broker = StrategyBroker()
    broker.quote_time = now
    return broker


def test_monthly_run_fills_every_account(engine):
    sp.start(engine, sp.StrategyStart(start_krw=10_000_000), NOW)
    results = asyncio.run(sp.run_all(broker_at(NOW), engine, NOW, inline))
    assert {r["outcome"] for r in results.values()} == {"filled"}
    state = sp.load(engine)
    accounts = state["accounts"]
    assert "360750" in accounts["balanced_sp500"]["holdings"] and "360750" not in accounts["balanced"]["holdings"]
    assert len(accounts["sector_value"]["holdings"]) == 13          # 3 sectors + 10 stocks
    assert accounts["sector_value"]["holdings"]["091160"]["name"] == "이름091160"
    assert set(accounts["us_growth"]["holdings"]) == {"133690", "360750", "305080", "411060"}
    assert accounts["us_growth"]["holdings"]["133690"]["name"] == "TIGER 미국나스닥100"
    assert all(a["month_done"] == "2026-12" for a in accounts.values())
    view = sp.view(state)
    perf = view["accounts"]["balanced"]["performance"]
    assert perf["kospi_return_pct"] is not None and perf["sp500_return_pct"] is not None
    # Same month, scheduled: nothing to do. Next month: due again.
    assert not sp.due(state, NOW + timedelta(hours=1))
    assert sp.due(state, NEXT_MONTH)
    again = asyncio.run(sp.run_all(broker_at(NOW), engine, NOW + timedelta(hours=1), inline, trigger="schedule"))
    assert again == {}


def test_outside_market_hours_keeps_the_month_open(engine):
    sp.start(engine, sp.StrategyStart(), NOW)
    night = datetime(2026, 12, 10, 20, 0, tzinfo=KST)
    results = asyncio.run(sp.run_all(broker_at(night), engine, night, inline))
    assert {r["outcome"] for r in results.values()} == {"skipped"}
    state = sp.load(engine)
    assert all(a["month_done"] is None for a in state["accounts"].values())
    assert not sp.due(state, night) and sp.due(state, NOW + timedelta(days=1))


def test_value_data_failure_skips_only_that_strategy(engine, monkeypatch):
    async def broken(*args, **kwargs):
        raise sd.DataError("가치+퀄리티 종목 데이터를 충분히 받지 못했습니다.")
    monkeypatch.setattr(sd, "value_rows", broken)
    sp.start(engine, sp.StrategyStart(), NOW)
    results = asyncio.run(sp.run_all(broker_at(NOW), engine, NOW, inline))
    assert results["sector_value"]["outcome"] == "skipped" and "충분히" in results["sector_value"]["reason"]
    assert results["balanced"]["outcome"] == "filled"


def test_fixed_us_growth_weights():
    assert st.FIXED["us_growth"] == {"133690": 0.4, "360750": 0.4, "305080": 0.1, "411060": 0.1}
    assert st.targets(st.FIXED["us_growth"]) == {"133690": 40.0, "360750": 40.0, "305080": 10.0, "411060": 10.0}


def test_strategy_added_later_gets_its_own_account(engine):
    sp.start(engine, sp.StrategyStart(start_krw=10_000_000), NOW)
    asyncio.run(sp.run_all(broker_at(NOW), engine, NOW, inline))
    state = sp.load(engine)   # simulate a state saved before us_growth existed
    del state["accounts"]["us_growth"]
    del state["signal"]["weights"]["us_growth"]
    for account in state["accounts"].values():
        account["month_done"] = "2026-12"
    sp.store(engine, state)
    later = NOW + timedelta(hours=1)
    state = sp.load(engine)
    assert state["accounts"]["us_growth"]["month_done"] is None and sp.due(state, later)
    assert sp.view(state)["accounts"]["us_growth"]["targets"]["133690"] == 0.4
    results = asyncio.run(sp.run_all(broker_at(later), engine, later, inline, trigger="schedule"))
    assert list(results) == ["us_growth"] and results["us_growth"]["outcome"] == "filled"
    assert sp.load(engine)["accounts"]["balanced"]["month_done"] == "2026-12"


def test_reset_while_running_drops_the_result(engine):
    sp.start(engine, sp.StrategyStart(), NOW)
    state = sp.load(engine)
    sp.start(engine, sp.StrategyStart(start_krw=2_000_000), NOW)
    assert sp.store(engine, state, state["id"])["start_krw"] == 2_000_000


def test_strategy_code_never_sends_orders():
    source = inspect.getsource(sp) + inspect.getsource(st) + inspect.getsource(sd)
    for word in ("trade(", "real_orders", "approve(", "rebalance.execute", "send_one", "cancel("):
        assert word not in source, word


def test_strategy_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(main, "engine", Engine(tmp_path / "api.db"))
    fake = StrategyBroker()
    owner = main.broker_accounts.get("owner")["broker"]
    monkeypatch.setattr(owner, "read", fake.read)
    monkeypatch.setattr(owner, "trade", fake.trade)
    monkeypatch.setattr(rb.krx_calendar, "session", lambda calendar, now: rb.krx_calendar.Session(True))
    sp.JOBS.clear()
    with TestClient(main.app) as client:
        assert client.get("/api/strategies").json()["strategies"] is None
        assert client.post("/api/strategies/run").status_code == 409
        started = client.post("/api/strategies/start", json={"start_krw": 5_000_000}).json()
        assert started["strategies"]["auto"] is True and len(started["strategies"]["accounts"]) == 4
        client.post("/api/strategies/run")
        for _ in range(100):
            state = client.get("/api/strategies").json()
            if not state["job"]["running"]:
                break
            asyncio.run(asyncio.sleep(0.05))
        assert state["job"]["error"] is None, state["job"]
        accounts = state["strategies"]["accounts"]
        assert all(a["performance"]["trades"] > 0 for a in accounts.values())
        assert client.put("/api/strategies/options", json={"auto": False}).json()["strategies"]["auto"] is False
    assert fake.sent == []


# ---------------------------------------------------------------- crash rule

def crash_series(drop):
    """Flat KOSPI, then the last 5 sessions fall by `drop` in total."""
    base = [2500.0] * 60
    return base + [2500 * (1 + drop * (i + 1) / 5) for i in range(5)]


def test_crash_check_escapes_and_recovers():
    escaped, reason, numbers = st.crash_check(crash_series(-0.08), False)
    assert escaped and "8.0%" in reason and numbers["drop_5d"] == pytest.approx(-0.08)
    assert st.crash_check(crash_series(-0.06), False)[0] is False
    still = crash_series(-0.08) + [2350.0]             # below the 20-day average: stay out
    assert st.crash_check(still, True)[:2] == (True, None)
    back = crash_series(-0.08) + [2600.0]              # above the 20-day average: return
    escaped, reason, _ = st.crash_check(back, True)
    assert escaped is False and "20일선" in reason


def test_escape_moves_domestic_risk_to_bonds_and_keeps_sp500():
    weights, _ = st.balanced_sp500(sector_history())
    out = st.escape(weights)
    assert set(out) == {st.BOND, st.SP500}
    assert out[st.SP500] == pytest.approx(0.5) and out[st.BOND] == pytest.approx(0.5)


def test_crash_rule_moves_only_the_balanced_sp500_account(engine, monkeypatch):
    sp.start(engine, sp.StrategyStart(), NOW)
    monkeypatch.setattr(FakeNaver, "kospi", crash_series(-0.09))
    asyncio.run(sp.run_all(broker_at(NOW), engine, NOW, inline))
    state = sp.load(engine)
    crash_account = state["accounts"]["balanced_sp500"]
    assert crash_account["crash"]["escaped"] and not crash_account["crash"]["pending"]
    assert set(crash_account["holdings"]) == {st.BOND, st.SP500}
    assert any(h not in (st.BOND,) for h in state["accounts"]["balanced"]["holdings"])   # others untouched
    assert crash_account["runs"][0]["reason"].startswith("코스피가 5거래일 동안")
    # Same day: checked once only.
    assert asyncio.run(sp.update_crash(state, NOW + timedelta(hours=1))) is False
    # Next session KOSPI is back above its 20-day average: the loop step returns to target weights.
    monkeypatch.setattr(FakeNaver, "kospi", crash_series(-0.09) + [2700.0])
    tomorrow = NOW + timedelta(days=1)
    asyncio.run(sp.crash_daily(broker_at(tomorrow), engine, tomorrow, inline))
    account = sp.load(engine)["accounts"]["balanced_sp500"]
    assert not account["crash"]["escaped"] and len(account["crash"]["events"]) == 2
    assert len(account["holdings"]) > 2 and "20일선" in account["runs"][0]["reason"]


def test_crash_switch_outside_market_hours_waits_for_the_next_session(engine, monkeypatch):
    sp.start(engine, sp.StrategyStart(), NOW)
    asyncio.run(sp.run_all(broker_at(NOW), engine, NOW, inline))
    monkeypatch.setattr(FakeNaver, "kospi", crash_series(-0.09))
    night = datetime(2026, 12, 11, 20, 0, tzinfo=KST)
    asyncio.run(sp.crash_daily(broker_at(night), engine, night, inline))
    account = sp.load(engine)["accounts"]["balanced_sp500"]
    assert account["crash"]["escaped"] and account["crash"]["pending"]
    morning = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
    asyncio.run(sp.crash_daily(broker_at(morning), engine, morning, inline))
    account = sp.load(engine)["accounts"]["balanced_sp500"]
    assert not account["crash"]["pending"] and set(account["holdings"]) == {st.BOND, st.SP500}
