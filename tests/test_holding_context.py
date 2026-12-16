from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.holding_context import HoldingContext, KIND, kind_directory, kind_filings, relative_performance
from app.live_watch import KST

NOW = datetime(2026, 12, 9, 18, tzinfo=KST)


def test_kind_directory_keeps_exchange_issuers_and_exact_codes():
    html = """
        <table><tr><th>회사명</th><th>시장구분</th><th>종목코드</th><th>업종</th></tr>
        <tr><td>테스트</td><td>유가</td><td>005930</td><td>반도체 제조업</td></tr>
        <tr><td>다른회사</td><td>코넥스</td><td>000001</td><td>반도체 제조업</td></tr>
        </table>
    """
    assert kind_directory(html.encode("cp949")) == {"005930": ("테스트", "반도체 제조업")}
    with pytest.raises(ValueError):
        kind_directory(b"<html>Page unavailable</html>")


def test_filings_only_use_matching_issuer_and_public_receipts():
    def filing(company, short_code, date, receipt):
        return f"""<tr><td>1</td><td>{date}</td><td><a onclick="companysummary_open('{short_code}')">{company}</a></td>
        <td><a href="https://example.invalid/" onclick="openDisclsViewer('{receipt}','')">[정정] 공시 &amp; 설명</a></td></tr>"""

    summary = '<table summary="번호, 시간, 회사명, 공시제목, 제출인, 차트/주가">'
    correct = filing("테스트", "00593", "2026-12-09 16:31", "20261209000598")
    later = filing("테스트", "00593", "2026-12-09 19:31", "20261209000599")
    other = filing("다른회사", "00593", "2026-12-09 17:00", "20261209000597")
    records = kind_filings((summary + correct + correct + later + other + "</table>").encode(), "005930", "테스트", NOW)
    assert records == [{"title": "[정정] 공시 & 설명", "published_at": "2026-12-09T16:31:00+09:00",
                        "url": f"{KIND}/common/disclsviewer.do?method=searchInitInfo&acptNo=20261209000598"}]
    with pytest.raises(ValueError):
        kind_filings((summary + other + "</table>").encode(), "005930", "테스트", NOW)


def test_sector_uses_matching_five_and_twenty_session_returns():
    dates = [(NOW - timedelta(days=step + 1)).date() for step in reversed(range(21))]

    def daily(start, slope):
        return {day: (None, None, Decimal(start + step * slope)) for step, day in enumerate(dates)}

    held = daily(100, 2)
    peer = daily(100, 1)
    missing = {**peer}
    del missing[dates[1]]
    newer = {**peer, NOW.date(): (None, None, Decimal(130))}
    comparison = relative_performance(held, {"a": peer, "b": peer, "c": peer, "missing": missing, "newer": newer}, NOW)
    assert comparison == {
        "as_of": dates[-1].isoformat(), "peers": ["a", "b", "c"],
        "windows": [{"sessions": 5, "stock": 7.69, "industry": 4.35, "excess": 3.34},
                    {"sessions": 20, "stock": 40.0, "industry": 20.0, "excess": 20.0}],
    }
    assert relative_performance(held, {"a": peer, "b": peer, "missing": missing}, NOW) is None
    assert relative_performance(held, {"a": peer, "b": peer, "c": peer}, NOW + timedelta(days=9)) is None


def test_context_route_only_queries_current_holdings(monkeypatch):
    from app import main

    at = datetime.now(KST)
    rows = [{"symbol": "005930", "group": "holding", "currency": "KRW"},
            {"symbol": "000660", "group": "candidate", "currency": "KRW"}]
    broker = SimpleNamespace(watch_data={"items": rows, "holdings_at": at.isoformat(), "errors": {}})
    called = []

    async def describe(actual_broker, holding, now):
        assert actual_broker is broker
        called.append(holding["symbol"])
        return HoldingContext.unavailable("테스트")

    monkeypatch.setattr(main.broker_accounts, "get", lambda _user: {"broker": broker})
    monkeypatch.setattr(main.holding_context, "describe", describe)
    client = TestClient(main.app)
    root = "/api/live-watch/holdings/"
    assert client.get(f"{root}000660/context").status_code == 404
    assert client.get(f"{root}005930/context").status_code == 200
    broker.watch_data["holdings_at"] = (at - timedelta(minutes=11)).isoformat()
    assert client.get(f"{root}005930/context").status_code == 409
    client.close()
    assert called == ["005930"]
