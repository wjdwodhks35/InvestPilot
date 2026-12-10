"""Telegram read-only commands with fake Toss and Telegram responses. Nothing calls the real services."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import alerts, rebalance, telegram_bot as tb
from app.engine import Engine
from app.live_watch import KST, LiveWatch, read_setting, write_setting

NOW = datetime(2026, 12, 10, 10, 0, tzinfo=KST)  # Thursday, KRX regular session
TOKEN = "123456789:" + "A" * 35
CHAT = 4242


def candles(*closes, end=NOW):
    """Completed daily bars ending the day before `end`, oldest first."""
    rows = []
    for back, close in enumerate(reversed(closes), start=1):
        at = (end - timedelta(days=back)).replace(hour=15, minute=30)
        rows.append({"timestamp": at.isoformat(), "currency": "KRW",
                     "lowPrice": close, "highPrice": close, "closePrice": close})
    return {"candles": list(reversed(rows))}


def holding(symbol, name, price, quote_at=NOW, review=None, target=None, group="holding", **extra):
    return {"symbol": symbol, "name": name, "group": group, "currency": "KRW", "quantity": "1",
            "average": price, "price": price, "quote_at": quote_at.isoformat() if quote_at else None,
            "return_pct": 0, "level": None, "stream_supported": True,
            "sell_review_price": {"price": review, "basis": "20일선 이탈 확인", "as_of": "2026-12-09"} if review else None,
            "sell_target_price": {"price": target, "basis": "최근 60거래일 고점", "as_of": "2026-12-09"} if target else None,
            **extra}


class FakeBroker:
    def __init__(self, engine, rows=(), errors=None, scan=None, at=NOW):
        self.engine = engine
        self.connected = False
        self.live_watch = LiveWatch()
        self.watch_candles = {}
        self.watch_data = {"items": list(rows), "errors": errors or {}, "holdings_at": at.isoformat(),
                           "at": at.isoformat(), "scan": scan or {}}
        self.configured = True
        self.trades = []
        self.reads = []

    def status(self):
        return {"configured": self.configured}

    async def trade(self, *args, **kwargs):
        self.trades.append(args)
        raise AssertionError("commands must never call the order API")

    async def read(self, path, account=False, client=None, params=None):
        self.reads.append(path)
        if path == "/api/v1/holdings":
            return {"items": [{"symbol": "005930", "name": "삼성전자", "currency": "KRW",
                               "quantity": "10", "lastPrice": "70000"}]}
        if path == "/api/v1/buying-power":
            return {"cashBuyingPower": "300000" if params["currency"] == "KRW" else "0"}
        if path == "/api/v1/orders":
            return {"orders": []}
        if path == "/api/v1/commissions":
            return [{"marketCountry": "KR", "commissionRate": "0.00015"}]
        if path == "/api/v1/exchange-rate":
            return {"baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1400",
                    "validFrom": (NOW - timedelta(hours=1)).isoformat(), "validUntil": (NOW + timedelta(days=1)).isoformat()}
        if path == "/api/v1/prices":
            prices = {"005930": "70000", "000660": "180000"}
            return [{"symbol": code, "currency": "KRW", "lastPrice": prices[code], "timestamp": NOW.isoformat()}
                    for code in params["symbols"].split(",") if code in prices]
        raise AssertionError(path)


class Accounts:
    def __init__(self, broker):
        self.item = {"broker": broker, "lock": asyncio.Lock()}

    def get(self, user_id):
        assert user_id == "owner"
        return self.item


class FakeTelegram:
    def __init__(self, updates=()):
        self.updates = list(updates)
        self.calls = []

    def __call__(self, request):
        method = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content or b"{}")
        self.calls.append((method, body))
        if method == "getUpdates":
            offset = body.get("offset", 0)
            return httpx.Response(200, json={"ok": True, "result": [u for u in self.updates if u["update_id"] >= offset]})
        return httpx.Response(200, json={"ok": True, "result": {}})

    def sent(self):
        return [body for method, body in self.calls if method == "sendMessage"]


def message(update_id, text, chat=CHAT, sender=None, kind="private"):
    return {"update_id": update_id, "message": {"text": text, "chat": {"id": chat, "type": kind, "first_name": "재완"},
                                                "from": {"id": CHAT if sender is None else sender}}}


async def no_refresh(account):
    return None


async def indices(now):
    return {"KOSPI": {"close": 2500.0, "change": 1.0, "date": "2026-12-10"},
            "KOSDAQ": {"close": 800.0, "change": -0.5, "date": "2026-12-10"}}


def make_bot(tmp_path, monkeypatch, broker=None, chat=str(CHAT), read_indices=indices):
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RENDER_EXTERNAL_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://pilot.example")
    engine = broker.engine if broker else Engine(tmp_path / "p.db")
    broker = broker or FakeBroker(engine)
    monitor = alerts.AlertMonitor(Accounts(broker), {"bot_token": TOKEN, "chat_id": chat})
    return tb.TelegramBot(monitor, Accounts(broker), lambda: engine, read_indices=read_indices,
                          refresh=no_refresh), broker, engine


def poll(bot, fake):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            return await bot.poll(client, timeout=0)
    return asyncio.run(go())


def answer(bot, command):
    return asyncio.run(bot.answer(command))


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(tb, "datetime", Clock)


# ---------------------------------------------------------------- access and receiving

def test_unregistered_and_group_chats_get_no_account_data(tmp_path, monkeypatch):
    bot, broker, _ = make_bot(tmp_path, monkeypatch, FakeBroker(Engine(tmp_path / "p.db"), [holding("005930", "삼성전자", 70000)]))
    fake = FakeTelegram([message(1, "/holdings", chat=999, sender=999),
                         message(2, "/holdings", kind="group", chat=-5),
                         message(3, "/holdings", sender=777)])  # registered chat id, different sender
    assert poll(bot, fake) == 3
    sent = fake.sent()
    assert [s["chat_id"] for s in sent] == ["999", str(CHAT)]
    assert all(s["text"] == tb.UNREGISTERED and "삼성전자" not in s["text"] for s in sent)
    assert broker.reads == [] and broker.trades == []


def test_no_reply_while_chat_is_not_connected_but_detection_sees_it(tmp_path, monkeypatch):
    bot, *_ = make_bot(tmp_path, monkeypatch, chat="")
    fake = FakeTelegram([message(5, "/start", chat=111, sender=111)])
    poll(bot, fake)
    assert fake.sent() == []
    assert bot.seen[tb.bot_id(TOKEN)] == ("111", "재완")


def test_duplicate_messages_are_answered_once_even_after_restart(tmp_path, monkeypatch):
    bot, _, engine = make_bot(tmp_path, monkeypatch)
    fake = FakeTelegram([message(10, "/help")])
    poll(bot, fake)
    poll(bot, fake)
    polls = [body for method, body in fake.calls if method == "getUpdates"]
    assert "offset" not in polls[0] and polls[1]["offset"] == 11
    # Restart: a new receiver on the same database asks only for newer updates, and even if
    # Telegram sent the old update again it is not answered a second time.
    restarted, *_ = make_bot(tmp_path, monkeypatch, FakeBroker(engine))
    again = FakeTelegram([message(10, "/help")])
    again.__class__ = type("IgnoresOffset", (FakeTelegram,), {"__call__": lambda self, r: (
        self.calls.append((r.url.path.rsplit("/", 1)[1], json.loads(r.content or b"{}"))),
        httpx.Response(200, json={"ok": True, "result": self.updates}))[1]})
    poll(restarted, again)
    assert again.calls[0] == ("getUpdates", {"timeout": 0, "allowed_updates": ["message"], "offset": 11})
    assert len(fake.sent()) == 1 and again.sent() == []
    assert tb.claim_update(engine, tb.bot_id(TOKEN), 10) is False
    assert tb.claim_update(engine, tb.bot_id(TOKEN), 11) is True


def test_help_lists_commands_link_and_korean_buttons(tmp_path, monkeypatch):
    bot, *_ = make_bot(tmp_path, monkeypatch)
    fake = FakeTelegram([message(1, "도움말"), message(2, "/help@my_pilot_bot"), message(3, "뭐야")])
    poll(bot, fake)
    first, second, unknown = fake.sent()
    assert first["text"] == second["text"]
    for command in ("/holdings", "/candidates", "/rebalance", "/help", "https://pilot.example"):
        assert command in first["text"]
    buttons = [b["text"] for row in first["reply_markup"]["keyboard"] for b in row]
    assert buttons == ["내 보유", "장중 후보", "리밸런싱", "도움말"]
    assert "/help" in unknown["text"]


def test_korean_buttons_map_to_commands():
    assert [tb.command_of(t) for t in ("내 보유", "장중 후보", "리밸런싱", "도움말", "/HOLDINGS", "/start")] == \
        ["holdings", "candidates", "rebalance", "help", "holdings", "help"]


def test_settings_detection_reads_the_receiver_instead_of_polling(tmp_path, monkeypatch):
    bot, *_ = make_bot(tmp_path, monkeypatch, chat="")
    bot.seen[tb.bot_id(TOKEN)] = ("222", "재완")
    bot.running = True
    calls = []
    bot.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: calls.append(r)))
    assert asyncio.run(bot.detect(TOKEN)) == ("222", "재완")
    assert calls == []


# ---------------------------------------------------------------- /holdings

def test_holdings_puts_review_and_moves_first_and_shows_stale_quotes(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    rows = [holding("000001", "가나다", 10000),
            holding("000002", "검토종목", 70500, review=70000),
            holding("000003", "오래된종목", 5000, quote_at=NOW - timedelta(days=6)),
            holding("000004", "급등종목", 11000),
            holding("000005", "익절종목", 19800, target=20000)]
    broker = FakeBroker(engine, rows)
    broker.watch_candles = {"000004": (NOW, candles(10000, 10000)), "000001": (NOW, candles(10000, 9900))}
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    text = answer(bot, "holdings")
    order = [text.index(name) for name in ("검토종목", "급등종목", "익절종목", "가나다", "오래된종목")]
    assert order == sorted(order)
    assert "하락 시 매도 검토선 근접 ₩70,000 (20일선 이탈 확인)" in text
    assert "급등 +10.0%" in text and "익절 참고가 근접 ₩20,000" in text
    assert "가나다 ₩10,000 (+1.01%)" in text and "시세 12/10 10:00" in text
    assert "오래된 시세" in text
    assert broker.trades == []


def test_holdings_lookup_failure_is_shown_with_last_data(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    old = NOW - timedelta(minutes=31)
    broker = FakeBroker(engine, [holding("000001", "가나다", 10000, quote_at=old)],
                        errors={"holdings": "보유종목 조회 실패 · 마지막 확인 내용이 있으면 표시합니다."}, at=old)
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    text = answer(bot, "holdings")
    assert "⚠ 보유내역 조회 실패" in text and "12/10 09:29에 마지막으로 확인" in text
    assert "가나다 ₩10,000 (등락률 계산 불가)" in text and "31분 전 시세" in text


def test_holdings_without_toss_connection(tmp_path, monkeypatch):
    broker = FakeBroker(Engine(tmp_path / "p.db"))
    broker.configured = False
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    assert "토스 API가 연결되지 않았습니다" in answer(bot, "holdings")


# ---------------------------------------------------------------- /candidates

def candidate(symbol, name, price, market="KOSPI"):
    level = {"as_of": "2026-12-09", "sessions": 60, "close": 10000, "low": 8000, "high": 12000,
             "ma20": 9500, "distance20": 5.26, "return20": 8.1, "range_percent": 50}
    return holding(symbol, name, price, group="candidate", level=level, market=market,
                   buy_review_range={"lower": 9500, "upper": 10450},
                   selection_reason="20일선 위 0~10% · 최근 20거래일 상승")


def test_candidates_show_scan_index_strength_and_recheck_price(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    broker = FakeBroker(engine, [candidate("111111", "후보A", 10200)],
                        scan={"pool": 15, "ranked": 15, "eligible": 9, "no_level": 0, "passed": 1})
    broker.watch_candles = {"111111": (NOW, candles(10000, 10000))}
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    text = answer(bot, "candidates")
    assert "[장중 후보] 12/10 10:00 조회 · 장중" in text
    assert "코스피 2,500.00 (+1.00%" in text and "코스닥 800.00 (-0.50%" in text
    assert "거래대금 상위 15개" in text and "보통주 9개" in text and "기준 통과 1건" in text
    assert "후보A ₩10,200" in text and "KOSPI 대비 +1.00%p" in text
    assert "20일선 대비 +5.26%" in text and "다시 확인: ₩9,500(20일선)" in text


def test_candidates_zero_and_insufficient_data(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    zero = FakeBroker(engine, [], scan={"pool": 15, "ranked": 15, "eligible": 8, "no_level": 0, "passed": 0})
    bot, *_ = make_bot(tmp_path, monkeypatch, zero)
    assert "기준 통과 0건 (검토 8개)" in answer(bot, "candidates")

    failed = FakeBroker(engine, [], errors={"candidates": "거래대금 순위를 조회하지 못했습니다."},
                        scan={"pool": 15, "ranked": None, "eligible": 0, "no_level": 0, "passed": 0})
    bot, *_ = make_bot(tmp_path, monkeypatch, failed)
    text = answer(bot, "candidates")
    assert "판단 보류: 거래대금 순위를 조회하지 못했습니다." in text and "0건" not in text

    thin = FakeBroker(engine, [], scan={"pool": 15, "ranked": 15, "eligible": 6, "no_level": 4, "passed": 0})
    bot, *_ = make_bot(tmp_path, monkeypatch, thin)
    assert "판단 보류: 일봉이 부족한 4개는 판단하지 못했습니다." in answer(bot, "candidates")


def test_candidates_index_failure_and_after_close(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    broker = FakeBroker(engine, [candidate("111111", "후보A", 10200, market="KOSDAQ")],
                        scan={"pool": 15, "ranked": 15, "eligible": 9, "no_level": 0, "passed": 1})
    broker.watch_candles = {"111111": (NOW, candles(10000, 10000))}

    async def broken(now):
        raise httpx.ConnectError("down")
    bot, *_ = make_bot(tmp_path, monkeypatch, broker, read_indices=broken)
    text = answer(bot, "candidates")
    assert "코스피 조회 실패 · 지수 대비 강세 판단 보류" in text and "지수 대비 판단 보류" in text

    after = NOW.replace(hour=16)
    report = asyncio.run(tb.candidates_report(Accounts(broker).get("owner"), after, indices, no_refresh))
    assert "장 마감 후 · 종가 기준" in report


def test_parse_index_from_naver_daily_chart():
    body = ('<?xml version="1.0" encoding="EUC-KR" ?><protocol><chartdata symbol="KOSPI">'
            '<item data="20261208|2480.1|2490|2470|2475.00|1" />'
            '<item data="20261209|2475|2510|2470|2500.00|1" />'
            '<item data="20261210|2500|2530|2495|2525.00|1" /></chartdata></protocol>').encode("euc-kr")
    assert tb.parse_index(body, NOW) == {"close": 2525.0, "change": 1.0, "date": "2026-12-10"}
    with pytest.raises(ValueError):
        tb.parse_index(b"<protocol></protocol>", NOW)


# ---------------------------------------------------------------- /rebalance

def test_rebalance_without_targets_asks_for_settings(tmp_path, monkeypatch):
    bot, broker, _ = make_bot(tmp_path, monkeypatch)
    text = answer(bot, "rebalance")
    assert "목표 비중이 비어 있습니다" in text and "https://pilot.example/rebalance" in text
    assert broker.reads == []


def test_rebalance_preview_keeps_waiting_plan_and_sends_nothing(tmp_path, monkeypatch):
    bot, broker, engine = make_bot(tmp_path, monkeypatch)
    rebalance.save_settings(engine, rebalance.RebalanceSettings(targets={"005930": 50, "000660": 40}))
    waiting = {"id": "a" * 32, "status": "preview", "created_at": NOW.isoformat(),
               "orders": [{"id": "b" * 32, "status": "planned"}]}
    with engine.db() as connection:
        write_setting(connection, rebalance.PLANS_KEY, [waiting])
    text = answer(bot, "rebalance")
    assert "[리밸런싱 미리보기]" in text and "저장·주문하지 않음" in text
    assert "삼성전자 70.0% → 목표 50.0% 축소 · 매도 2주" in text
    assert "000660 0.0% → 목표 40.0% 확대" in text
    assert "예상 비용(수수료·세금)" in text and "예상 잔여 현금" in text
    assert "그대로 있습니다" in text and "https://pilot.example/rebalance" in text
    with engine.db() as connection:
        assert read_setting(connection, rebalance.PLANS_KEY, None) == [waiting]
    assert broker.trades == []
    assert "/api/v1/orders" in broker.reads  # read-only open-order list


def test_whole_conversation_never_calls_the_order_api(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    broker = FakeBroker(engine, [holding("005930", "삼성전자", 70000), candidate("111111", "후보A", 10200)],
                        scan={"pool": 15, "ranked": 15, "eligible": 9, "no_level": 0, "passed": 1})
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    rebalance.save_settings(engine, rebalance.RebalanceSettings(targets={"005930": 50}))
    fake = FakeTelegram([message(i, text) for i, text in enumerate(
        ["/holdings", "장중 후보", "리밸런싱", "/rebalance", "도움말"], start=1)])
    assert poll(bot, fake) == 5
    assert len(fake.sent()) == 5 and broker.trades == []
    assert all("오류" not in s["text"] for s in fake.sent())


# ---------------------------------------------------------------- price alerts

def test_price_alert_keeps_rules_and_adds_price_basis_and_time():
    row = holding("005930", "삼성전자", 71000, review=70000)
    row["sell_review_price"]["basis"] = "20일선 이탈 확인"
    [(key, text)] = alerts.evaluate([row], {}, {}, 2)
    assert key == "005930:exit_near:70000"
    assert "현재가 ₩71,000 · 검토 가격 ₩70,000 (1.4% 위)" in text
    assert "근거: 20일선 이탈 확인" in text and "시세 시각: 12/10 10:00" in text
    live = datetime(2026, 12, 10, 10, 3, tzinfo=KST)
    [(_, text)] = alerts.evaluate([row], {"005930": {"exit": 69000}}, {"005930": 69500}, 2, {"005930": live})
    assert "근거: 직접 설정" in text and "시세 시각: 12/10 10:03" in text


def test_candidates_from_krx_flow_scan_show_flow_basis(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    row = candidate("111111", "수급후보", 10200)
    row["flow"] = {"buy_days5": 4, "net20": 123.4, "value_change_pct": 35.0, "score": 1.8}
    broker = FakeBroker(engine, [row], scan={"pool": 15, "ranked": 12, "eligible": 10, "no_level": 0, "passed": 1})
    broker.watch_data["candidate_source"] = "flow"
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    text = answer(bot, "candidates")
    assert "KRX 일별 거래대금 + 한국투자증권 외국인·기관 수급 상위 12개" in text
    assert "수급: 외국인·기관 5일 중 4일 순매수 · 20일 +123.4억 · 거래대금 +35%" in text
