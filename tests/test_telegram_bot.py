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
        if path == "/api/v1/stocks":
            names = {"005930": "삼성전자", "000660": "SK하이닉스"}
            return [{"symbol": code, "name": names[code]} for code in params["symbols"].split(",") if code in names]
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


def make_bot(tmp_path, monkeypatch, broker=None, chat=str(CHAT)):
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RENDER_EXTERNAL_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://pilot.example")
    engine = broker.engine if broker else Engine(tmp_path / "p.db")
    broker = broker or FakeBroker(engine)
    monitor = alerts.AlertMonitor(Accounts(broker), {"bot_token": TOKEN, "chat_id": chat})
    return tb.TelegramBot(monitor, Accounts(broker), lambda: engine,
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
    assert again.calls[0] == ("getUpdates", {"timeout": 0, "allowed_updates": ["message", "callback_query"], "offset": 11})
    assert len(fake.sent()) == 1 and again.sent() == []
    assert tb.claim_update(engine, tb.bot_id(TOKEN), 10) is False
    assert tb.claim_update(engine, tb.bot_id(TOKEN), 11) is True


def test_help_lists_commands_link_and_korean_buttons(tmp_path, monkeypatch):
    bot, *_ = make_bot(tmp_path, monkeypatch)
    fake = FakeTelegram([message(1, "도움말"), message(2, "/help@my_pilot_bot"), message(3, "뭐야")])
    poll(bot, fake)
    first, second, unknown = fake.sent()
    assert first["text"] == second["text"]
    for command in ("/holdings", "/rebalance", "/help", "https://pilot.example"):
        assert command in first["text"]
    buttons = [b["text"] for row in first["reply_markup"]["keyboard"] for b in row]
    assert buttons == ["내 보유", "리밸런싱", "오늘의 추천", "도움말"]
    assert "/help" in unknown["text"]


def test_korean_buttons_map_to_commands():
    assert [tb.command_of(t) for t in ("내 보유", "리밸런싱", "도움말", "/HOLDINGS", "/start", "/candidates")] == \
        ["holdings", "rebalance", "help", "holdings", "help", None]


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
    assert "가나다(000001) ₩10,000 (+1.01%)" in text and "시세 12/10 10:00" in text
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
    assert "가나다(000001) ₩10,000 (등락률 계산 불가)" in text and "31분 전 시세" in text


def test_holdings_without_toss_connection(tmp_path, monkeypatch):
    broker = FakeBroker(Engine(tmp_path / "p.db"))
    broker.configured = False
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    assert "토스 API가 연결되지 않았습니다" in answer(bot, "holdings")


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
    assert "삼성전자(005930) 70.0% → 목표 50.0% 축소 · 매도 2주" in text
    assert "SK하이닉스(000660) 0.0% → 목표 40.0% 확대" in text
    assert "예상 비용(수수료·세금)" in text and "예상 잔여 현금" in text
    assert "그대로 있습니다" in text and "https://pilot.example/rebalance" in text
    with engine.db() as connection:
        assert read_setting(connection, rebalance.PLANS_KEY, None) == [waiting]
    assert broker.trades == []
    assert "/api/v1/orders" in broker.reads  # read-only open-order list


def test_whole_conversation_never_calls_the_order_api(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "p.db")
    broker = FakeBroker(engine, [holding("005930", "삼성전자", 70000)])
    bot, *_ = make_bot(tmp_path, monkeypatch, broker)
    rebalance.save_settings(engine, rebalance.RebalanceSettings(targets={"005930": 50}))
    fake = FakeTelegram([message(i, text) for i, text in enumerate(
        ["/holdings", "리밸런싱", "/rebalance", "도움말"], start=1)])
    assert poll(bot, fake) == 4
    assert len(fake.sent()) == 4 and broker.trades == []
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


def button(update_id, data, chat=CHAT, sender=None):
    return {"update_id": update_id, "callback_query": {
        "id": f"q{update_id}", "data": data, "from": {"id": CHAT if sender is None else sender},
        "message": {"message_id": 77, "chat": {"id": chat, "type": "private"}}}}


def test_approval_buttons_only_count_from_the_registered_chat(tmp_path, monkeypatch):
    bot, broker, _ = make_bot(tmp_path, monkeypatch)
    decisions = []

    async def decide(proposal_id, decision):
        decisions.append((proposal_id, decision))
        return "[InvestPilot] 처리 결과"
    bot.decide = decide
    pid = "a" * 32
    fake = FakeTelegram([button(1, f"rb:ok:{pid}", chat=999, sender=999),   # stranger
                         button(2, f"rb:ok:{pid}", sender=777),             # right chat, other sender
                         button(3, "rb:ok:../../x"),                        # malformed
                         button(4, f"rb:hold:{pid}"),
                         button(5, f"rb:ok:{pid}")])
    assert poll(bot, fake) == 5
    assert decisions == [(pid, "hold"), (pid, "approve")]
    methods = [m for m, _ in fake.calls if m != "getUpdates"]
    assert methods.count("answerCallbackQuery") == 5
    assert methods.count("editMessageReplyMarkup") == 2
    assert [s["text"] for s in fake.sent()] == ["[InvestPilot] 처리 결과"] * 2
    assert all(s["chat_id"] == str(CHAT) for s in fake.sent())
    assert broker.trades == []
