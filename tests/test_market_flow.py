import asyncio
from datetime import date, datetime, timedelta

import httpx

from app import market_flow
from app.engine import Engine
from app.broker import TossBroker
from app.live_watch import KST
from app.market_flow import FlowScanner, investor_flow, krx_rows, prefilter, score_candidates
from app.watch_market import holding_assessment, refresh_watch
from tests.test_live_watch import SYMBOL, START, mock_read

ENV = {"KRX_API_KEY": "krx", "KIS_APP_KEY": "app", "KIS_APP_SECRET": "secret"}
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=KST)


def sessions(count, end=date(2026, 12, 9)):
    days, day = [], end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return sorted(days)


def krx_body(day, rising=True):
    index = sessions(40).index(day) if day in sessions(40) else 0
    late = index >= 35  # the last 5 of 40 sessions
    rows = [
        # 상승 + 거래대금 급증
        {"ISU_CD": "005930", "ISU_NM": "삼성전자", "TDD_CLSPRC": f"{60000 + index * 100:,}",
         "ACC_TRDVAL": str(20_000_000_000 if late else 10_000_000_000), "MKTCAP": "400,000,000,000,000"},
        # 거래대금 부족
        {"ISU_CD": "000001", "ISU_NM": "소형주", "TDD_CLSPRC": str(1000 + index),
         "ACC_TRDVAL": str(4_000_000_000 if late else 1_000_000_000), "MKTCAP": "50000000000"},
        # 하락
        {"ISU_CD": "KR7000002004", "ISU_NM": "하락주", "TDD_CLSPRC": str(9000 - index * 10),
         "ACC_TRDVAL": str(20_000_000_000 if late else 10_000_000_000), "MKTCAP": "900000000000"},
    ]
    return {"OutBlock_1": rows}


def kis_output(values, end=date(2026, 12, 9)):
    days = sessions(len(values), end)
    rows = [{"stck_bsop_date": d.strftime("%Y%m%d"), "frgn_ntby_tr_pbmn": str(v), "orgn_ntby_tr_pbmn": "0"}
            for d, v in zip(days, values)]
    rows.append({"stck_bsop_date": "20261210", "frgn_ntby_tr_pbmn": "", "orgn_ntby_tr_pbmn": ""})
    return list(reversed(rows))


def test_krx_rows_parse_short_codes_and_skip_bad_rows():
    rows = krx_rows(krx_body(sessions(40)[-1]), "KOSPI")
    assert set(rows) == {"005930", "000001", "000002"}
    assert rows["005930"]["cap"] == 400_000_000_000_000
    assert krx_rows({"OutBlock_1": [{"ISU_CD": "005930", "TDD_CLSPRC": "-"}]}, "KOSPI") == {}


def test_prefilter_requires_rising_price_and_trading_value():
    days = {d: krx_rows(krx_body(d), "KOSPI") for d in sessions(25)}
    picked = prefilter(days)
    assert [row["symbol"] for row in picked] == ["005930"]
    assert picked[0]["value_ratio"] > 1.3
    assert prefilter({d: days[d] for d in sessions(20)}) == []


def test_investor_flow_uses_completed_sessions_and_streaks():
    flow = investor_flow(kis_output([100] * 15 + [500, -100, -200, -300, -400]), date(2026, 12, 10))
    assert flow["as_of"] == "2026-12-09"
    assert flow["sessions"] == 20
    assert flow["sell_streak"] == 4
    assert flow["buy_days5"] == 1
    assert flow["net20"] == 10.0  # 1,000백만원 = 10억
    assert investor_flow(kis_output([1, 2]), date(2026, 12, 10)) is None


def test_score_requires_sustained_buying():
    stocks = [{"symbol": s, "name": s, "market": "KOSPI", "cap": 10**12, "value_ratio": r, "as_of": "2026-12-09"}
              for s, r in (("A00000", 2), ("B00000", 1.5), ("C00000", 3))]
    today = date(2026, 12, 10)
    flows = {"A00000": investor_flow(kis_output([100] * 20), today),
             "B00000": investor_flow(kis_output([500] * 20), today),
             "C00000": investor_flow(kis_output([100] * 15 + [-1, -1, -1, 5, 5]), today)}
    result = score_candidates(stocks, flows)
    assert [row["symbol"] for row in result] == ["A00000", "B00000"]
    assert result[0]["flow"]["buy_days5"] == 5
    assert "외국인·기관 5일 중 5일 순매수" in market_flow.flow_reason(result[0]["flow"])


def scanner_with_transport(calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.host == "data-dbg.krx.co.kr":
            assert request.headers["AUTH_KEY"] == "krx"
            day = datetime.strptime(request.url.params["basDd"], "%Y%m%d").date()
            if "ksq" in request.url.path or day not in sessions(40):
                return httpx.Response(200, json={"OutBlock_1": []})
            return httpx.Response(200, json=krx_body(day))
        if request.url.path == "/oauth2/tokenP":
            return httpx.Response(200, json={"access_token": "token", "expires_in": 86400})
        assert request.headers["tr_id"] == "FHKST01010900"
        assert request.headers["authorization"] == "Bearer token"
        values = [-50] * 20 if request.url.params["FID_INPUT_ISCD"] == SYMBOL else [300] * 20
        return httpx.Response(200, json={"rt_cd": "0", "output": kis_output(values)})

    return FlowScanner(ENV, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_scanner_runs_in_background_and_caches_past_days():
    calls = []
    scanner = scanner_with_transport(calls)
    assert FlowScanner({}).candidates(NOW) is None

    async def scenario():
        scanner.poll(NOW, [SYMBOL, "AAPL"])
        assert scanner.candidates(NOW) is None
        await scanner.task
        assert scanner.error is None
        first = len(calls)
        scanner.poll(NOW + timedelta(minutes=2), [SYMBOL])
        assert scanner.task.done()
        scanner.poll(NOW + timedelta(hours=4), [SYMBOL])
        await scanner.task
        return first

    first = asyncio.run(scenario())
    assert [row["symbol"] for row in scanner.candidates(NOW)] == ["005930"]
    assert scanner.flow(SYMBOL, NOW)["sell_streak"] == 20
    assert "net20_million" not in scanner.flow(SYMBOL, NOW)
    second = calls[first:]
    assert not any("bydd" in path for path in second)  # past KRX sessions come from cache
    assert calls.count("/oauth2/tokenP") == 1


def test_scanner_failure_backs_off():
    def handler(request):
        return httpx.Response(401, json={})

    scanner = FlowScanner(ENV, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def scenario():
        scanner.poll(NOW)
        await scanner.task
        task = scanner.task
        scanner.poll(NOW + timedelta(minutes=5))
        assert scanner.task is task

    asyncio.run(scenario())
    assert "인증키" in scanner.error
    assert scanner.candidates(NOW) is None


class FakeFlow:
    def __init__(self, pool, error=None):
        self.pool, self.error, self.polled = pool, error, None

    def configured(self):
        return True

    def poll(self, now, holdings):
        self.polled = holdings

    def candidates(self, now):
        return self.pool

    def flow(self, symbol, now):
        return {"sell_streak": 3} if symbol == SYMBOL else None


def test_refresh_uses_flow_candidates_instead_of_ranking(tmp_path):
    broker = TossBroker(Engine(tmp_path / "owner.db"))
    paths = []

    async def read(path, **kwargs):
        paths.append(path)
        return mock_read(path, **kwargs)

    broker.read = read
    flow = {"as_of": "2026-12-07", "krx_as_of": "2026-12-07", "net5": 12.3, "net20": 40.5, "buy_days5": 4,
            "intensity_pct": 0.01, "value_change_pct": 45.0, "score": 2.0}
    fake = FakeFlow([{"symbol": "005930", "name": "삼성전자", "market": "KOSPI", "flow": flow}])
    data = asyncio.run(refresh_watch(broker, START, flow=fake))
    assert "/api/v1/rankings" not in paths
    assert fake.polled == [SYMBOL]
    assert data["candidate_source"] == "flow"
    candidate = data["items"][2]
    assert candidate["flow"] == flow
    assert candidate["selection_reason"].startswith("외국인·기관 5일 중 4일 순매수 · 20일 +40.5억 · 거래대금 +45%")
    assert data["items"][0]["flow"] == {"sell_streak": 3}
    assert data["items"][1]["flow"] is None

    fallback = asyncio.run(refresh_watch(broker, START, flow=FakeFlow(None, error="x")))
    assert fallback["candidate_source"] == "ranking"
    assert "flow" in fallback["errors"]


def test_holding_caution_on_foreign_institution_selling():
    row = {"signal": {"action": "wait"}, "price": 98, "at": START.isoformat(), "currency": "KRW",
           "rule": {"exit": None},
           "level": {"as_of": "2026-12-07", "ma20": 100, "distance20": -2, "return20": 3, "low": 90, "sessions": 21},
           "flow": {"sell_streak": 3}}
    result = holding_assessment(row, START, holdings_current=True)
    assert result["status"] == "caution"
    assert "3거래일 연속 순매도" in result["reason"]
    row["flow"] = {"sell_streak": 2}
    assert holding_assessment(row, START, holdings_current=True)["status"] == "neutral"


def settings_app(tmp_path, env=None, user="owner", key=True, handler=None):
    from cryptography.fernet import Fernet
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from app.market_data_settings import create_market_data_router
    from app.settings import SettingsStore

    store = SettingsStore(tmp_path / "settings.db", Fernet.generate_key() if key else b"", database_url="")
    scanner = FlowScanner(env or {})
    app = FastAPI()

    @app.middleware("http")
    async def as_user(request: Request, call_next):
        request.state.user_id = user
        return await call_next(request)

    transport = httpx.MockTransport(handler or (lambda request: httpx.Response(500)))
    app.include_router(create_market_data_router(store, scanner, lambda: httpx.AsyncClient(transport=transport)))
    return TestClient(app), store, scanner


def test_settings_save_keys_encrypted_and_never_returned(tmp_path):
    client, store, scanner = settings_app(tmp_path, env={"KIS_APP_SECRET": "env-secret"})
    status = client.get("/api/settings/market-data").json()
    assert status["keys"] == {"krx_api_key": "none", "kis_app_key": "none", "kis_app_secret": "environment"}
    assert status["configured"] is False
    assert client.put("/api/settings/market-data", json={}).status_code == 400
    assert client.put("/api/settings/market-data", json={"krx_api_key": "a b"}).status_code == 400
    response = client.put("/api/settings/market-data", json={"krx_api_key": "krx-key", "kis_app_key": "kis-key"})
    assert response.status_code == 200
    assert "krx-key" not in response.text and "kis-key" not in response.text
    assert response.json()["configured"] is True and response.json()["source"] == "mixed"
    assert scanner.key("KIS_APP_SECRET") == "env-secret"
    # A blank field keeps the saved value.
    client.put("/api/settings/market-data", json={"kis_app_secret": "saved-secret", "krx_api_key": ""})
    assert store.load_secret("market_data") == {
        "KRX_API_KEY": "krx-key", "KIS_APP_KEY": "kis-key", "KIS_APP_SECRET": "saved-secret"}
    assert scanner.source() == "settings"
    assert "krx-key" not in (tmp_path / "settings.db").read_bytes().decode("latin-1")
    deleted = client.delete("/api/settings/market-data").json()
    assert deleted["keys"]["krx_api_key"] == "none" and scanner.key("KIS_APP_SECRET") == "env-secret"


def test_settings_owner_only_and_needs_cipher(tmp_path):
    client, _, _ = settings_app(tmp_path, user="friend")
    assert client.get("/api/settings/market-data").status_code == 403
    client, _, _ = settings_app(tmp_path / "x", key=False)
    assert client.get("/api/settings/market-data").json()["storage_ready"] is False
    assert client.put("/api/settings/market-data", json={"krx_api_key": "k"}).status_code == 409


def test_settings_connection_test_reports_each_provider(tmp_path):
    def handler(request):
        if request.url.host == "data-dbg.krx.co.kr":
            return httpx.Response(200, json=krx_body(sessions(40)[-1]))
        return httpx.Response(403, json={})

    client, _, _ = settings_app(tmp_path, handler=handler)
    assert client.post("/api/settings/market-data/test").status_code == 409
    client.put("/api/settings/market-data", json={"krx_api_key": "k", "kis_app_key": "a", "kis_app_secret": "b"})
    results = client.post("/api/settings/market-data/test").json()["results"]
    assert results["krx"]["ok"] is True
    assert results["kis"]["ok"] is False and "앱키" in results["kis"]["message"]
