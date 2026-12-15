"""오늘의 추천 종목: read-only strategy summary on Telegram, with fake Naver data. No orders, no account reads."""
import asyncio
import inspect
from datetime import datetime

import pytest

from app import alerts, daily_picks as dp
from app import strategies as st
from app import strategy_link as sl
from app import strategy_paper as sp
from app import telegram_bot as tb
from app.engine import Engine
from app.live_watch import KST, write_setting
from tests.test_strategy_paper import FakeNaver

MORNING = datetime(2026, 12, 11, 8, 45, tzinfo=KST)   # Friday, KRX session day
TOKEN = "123456789:" + "A" * 35


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "make_naver", FakeNaver)
    monkeypatch.setattr(FakeNaver, "kospi", None)
    monkeypatch.delenv("INVESTPILOT_DAILY_PICKS", raising=False)
    dp._cache.clear()
    return Engine(tmp_path / "d.db")


def monitor(chat="4242"):
    m = alerts.AlertMonitor(None, {"bot_token": TOKEN, "chat_id": chat})
    m.base_url = "https://pilot.example"
    return m


def save_signal(engine, signal):
    with engine.db() as connection:
        write_setting(connection, sp.STATE_KEY, {"signal": signal, "accounts": {k: {} for k in st.STRATEGIES},
                                                 "start_krw": 1})


def report(engine, now=MORNING):
    return asyncio.run(dp.report(engine, now, "https://pilot.example"))


def test_ranking_matches_strategy_top_sectors(engine):
    text = report(engine)
    assert text.startswith("[오늘의 추천 종목] 12월 11일(금)")
    assert "섹터 모멘텀 상위 3" in text and "시장 폭 43% (14개 중 6개가 200일선 위)" in text
    from tests.test_strategy_paper import sector_history
    top = st.top(sector_history(), 3)
    order = [text.index(f"({code})") for code in top]
    assert order == sorted(order)
    assert "실계좌 전략 연동이 꺼져 있습니다" in text
    assert "주문은 만들거나 보내지 않습니다" in text and text.endswith("https://pilot.example/allocation")


def test_linked_targets_crash_state_and_value_picks(engine):
    sl.save_settings(engine, sl.LinkSettings(enabled=True, strategy="balanced_sp500", sleeve_pct=20))
    asyncio.run(sl.check(engine, datetime(2026, 12, 10, 10, 0, tzinfo=KST), asyncio.to_thread))
    signal = asyncio.run(sp.compute_signal(datetime(2026, 12, 1, 10, 0, tzinfo=KST)))
    save_signal(engine, signal)
    text = report(engine)
    assert "실계좌가 따르는 전략: 균형형 50 + S&P500 50 (계좌의 20%)" in text
    assert "(360750) 목표 10%" in text and "급락 규칙: 정상" in text
    assert "가치+퀄리티 상위 3 (이번 달 신호, 2026-12-01 계산)" in text and "PER " in text
    assert "\n3. " in text and "\n4. " not in text   # only the best 3 per list


def test_value_picks_from_an_old_month_are_not_shown(engine):
    signal = asyncio.run(sp.compute_signal(datetime(2026, 11, 2, 10, 0, tzinfo=KST)))
    save_signal(engine, signal)
    assert "가치+퀄리티" not in report(engine)


def test_price_failure_still_sends_the_rest(engine, monkeypatch):
    class Broken(FakeNaver):
        async def candles(self, symbol, count, before):
            raise sp.httpx.ConnectError("down")
    monkeypatch.setattr(sp, "make_naver", Broken)
    text = report(engine)
    assert "오늘 순위를 계산하지 못했습니다" in text and "실계좌 전략 연동" in text


def test_naver_is_fetched_once_per_day(engine):
    FakeNaver.calls = 0
    report(engine)
    first = FakeNaver.calls
    report(engine, MORNING.replace(hour=10))
    assert FakeNaver.calls == first


@pytest.mark.parametrize("now, expected", [
    (MORNING, True),
    (MORNING.replace(hour=8, minute=30), False),             # before 08:40
    (MORNING.replace(hour=12, minute=5), False),             # too late, skip the day
    (datetime(2026, 12, 12, 8, 45, tzinfo=KST), False),      # Saturday
    (datetime(2026, 12, 25, 8, 45, tzinfo=KST), False),      # KRX holiday
])
def test_due_on_krx_weekday_mornings(now, expected):
    assert dp.due(now) is expected


def test_morning_message_is_sent_once_and_retried_after_failure(engine):
    sent = []

    async def send(text):
        sent.append(text)

    async def fail(text):
        raise sp.httpx.ConnectError("telegram down")

    with pytest.raises(sp.httpx.ConnectError):
        asyncio.run(dp.send_if_due(monitor(), engine, MORNING, fail))
    assert asyncio.run(dp.send_if_due(monitor(), engine, MORNING, send)) is True
    assert asyncio.run(dp.send_if_due(monitor(), engine, MORNING.replace(minute=50), send)) is False
    assert len(sent) == 1 and sent[0].startswith("[오늘의 추천 종목]")


def test_no_message_without_a_chat_or_when_turned_off(engine, monkeypatch):
    sent = []

    async def send(text):
        sent.append(text)
    assert asyncio.run(dp.send_if_due(monitor(chat=""), engine, MORNING, send)) is False
    monkeypatch.setenv("INVESTPILOT_DAILY_PICKS", "false")
    assert asyncio.run(dp.send_if_due(monitor(), engine, MORNING, send)) is False
    assert sent == []


def test_picks_command_and_buttons():
    assert [tb.command_of(t) for t in ("/picks", "오늘의 추천", "추천")] == ["picks"] * 3
    assert ("picks", "오늘의 추천 종목") in tb.COMMANDS


def test_never_touches_orders_or_targets():
    source = inspect.getsource(dp)
    for word in ("trade(", "real_orders", "save_settings", "apply_targets", "rebalance."):
        assert word not in source


def test_stock_label_formats_name_and_code():
    from app.stock_label import stock_label
    assert stock_label("TIGER 미국S&amp;P500", "360750") == "TIGER 미국S&P500(360750)"
    assert stock_label(None, "148070") == "KIWOOM 국고채10년(148070)"   # strategy catalog fallback
    assert stock_label("148070", "148070") == "KIWOOM 국고채10년(148070)"
    assert stock_label(None, "999999") == "999999"
    assert stock_label("삼성전자(005930)", "005930") == "삼성전자(005930)"
