"""Read-only Telegram commands on the existing alert bot: /holdings, /rebalance, /picks, /help.

One receiver owns getUpdates for the saved bot. Chat detection on the settings screen reads
the private chats this receiver has seen instead of calling getUpdates itself, so the two
never consume the same message. Each update_id is claimed in the owner database before it
is answered: after a restart Telegram is asked only for newer updates, and a claimed
update is never answered twice.

Account data is answered only to the registered private chat. Commands never create,
approve or send orders: /rebalance builds an unsaved preview with rebalance.analyze and
leaves any stored plan (including one waiting for approval) untouched.
The one exception is the 승인/보류 buttons on an automatic-rebalancing approval request: a press
from the registered chat is handed to `decide` (AutoRebalancer.decide), which re-checks everything.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal


import httpx

from app import daily_picks, rebalance
from app.alerts import kst_time
from app.dashboard_signals import MAX_QUOTE_AGE, MOVE_PERCENT, dashboard_signals, session_change
from app.live_watch import KST, read_setting, regular_hours, write_setting
from app.stock_label import stock_label
from app.telegram_settings import call
from app.watch_market import refresh_watch_if_due, timestamp, watch_holdings_current

log = logging.getLogger(__name__)
OFFSET_KEY = "telegram_bot_updates"
LONG_POLL_SECONDS = 25
IDLE_SECONDS = 5
RETRY_SECONDS = 15
MAX_TEXT = 3800
STALE_INTRADAY = timedelta(minutes=30)

COMMANDS = [
    ("holdings", "내 보유 종목과 검토 구간"),
    ("rebalance", "리밸런싱 미리보기"),
    ("picks", "오늘의 추천 종목"),
    ("help", "사용법"),
]
ALIASES = {
    "/holdings": "holdings", "내 보유": "holdings", "보유": "holdings",
    "/rebalance": "rebalance", "리밸런싱": "rebalance",
    "/picks": "picks", "오늘의 추천": "picks", "추천": "picks", "추천 종목": "picks",
    "/help": "help", "/start": "help", "도움말": "help",
}
KEYBOARD = {"keyboard": [[{"text": "내 보유"}, {"text": "리밸런싱"}], [{"text": "오늘의 추천"}, {"text": "도움말"}]],
            "resize_keyboard": True, "is_persistent": True}
UNREGISTERED = "이 채팅은 InvestPilot에 등록되지 않았습니다. 계좌 정보는 설정 화면에서 연결한 개인 채팅에만 답합니다."


# ---------------------------------------------------------------- update bookkeeping

def bot_id(token):
    return token.split(":", 1)[0]


def next_offset(engine, bot):
    with engine.db() as connection:
        stored = read_setting(connection, OFFSET_KEY, {})
    return stored.get("next") if stored.get("bot") == bot else None


def claim_update(engine, bot, update_id):
    """Atomically mark update_id handled; False if it (or a newer one) was already claimed."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        stored = read_setting(connection, OFFSET_KEY, {})
        if stored.get("bot") == bot and update_id < stored.get("next", 0):
            return False
        write_setting(connection, OFFSET_KEY, {"bot": bot, "next": update_id + 1})
        return True


def command_of(text):
    text = (text or "").strip()
    if text.startswith("/"):
        text = re.split(r"[\s@]", text, maxsplit=1)[0].lower()
    return ALIASES.get(text)


def private_chat(message):
    chat = message.get("chat") or {}
    if chat.get("type") != "private" or not chat.get("id"):
        return None
    name = " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
    return str(chat["id"]), name or (f"@{chat['username']}" if chat.get("username") else "개인 채팅")


def from_registered_chat(message, chat_id):
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    return (bool(chat_id) and chat.get("type") == "private"
            and str(chat.get("id")) == chat_id and str(sender.get("id")) == chat_id)


# ---------------------------------------------------------------- formatting

def money(value, currency):
    if value is None:
        return "-"
    return f"${float(value):,.2f}" if currency == "USD" else f"₩{int(value):,}"


def signed(value, digits=2):
    return "-" if value is None else f"{value:+.{digits}f}%"


def clip(lines):
    text, kept = "", 0
    for line in lines:
        if len(text) + len(line) + 1 > MAX_TEXT:
            return text + f"\n… 이하 {len(lines) - kept}줄 생략. InvestPilot에서 전체를 확인하세요."
        text += ("\n" if text else "") + line
        kept += 1
    return text


def session_note(now):
    local = now.astimezone(KST)
    if regular_hours(now):
        return "장중"
    if local.weekday() >= 5:
        return "휴장일 · 마지막 거래일 종가 기준"
    if local.hour * 60 + local.minute < 540:
        return "장 시작 전 · 전일 종가 기준"
    return "장 마감 후 · 종가 기준"


def quote_note(row, now):
    """Quote time with an honest freshness label."""
    at = timestamp(row.get("at"))
    if not row.get("price"):
        return "시세 없음"
    if not at:
        return "시세 시각 없음 · 계좌 조회 가격"
    age = now - at
    if age > MAX_QUOTE_AGE:
        return f"{kst_time(at)} · 오래된 시세"
    if row.get("currency") == "KRW" and regular_hours(now) and age > STALE_INTRADAY:
        return f"{kst_time(at)} · {int(age.total_seconds() // 60)}분 전 시세"
    return kst_time(at)


# ---------------------------------------------------------------- index (Naver daily chart)

async def holdings_report(account, now, near_percent, refresh=refresh_watch_if_due):
    broker = account["broker"]
    if not broker.status()["configured"]:
        return "토스 API가 연결되지 않았습니다. InvestPilot 설정에서 먼저 연결하세요."
    try:
        await refresh(account)
    except Exception:
        log.warning("telegram holdings refresh failed")
    data = broker.watch_data
    current = watch_holdings_current(data, now)
    holdings = [row for row in data["items"] if row["group"] == "holding"]
    lines = [f"[내 보유] {kst_time(now)} 조회 · {session_note(now)}"]
    if not current:
        reason = (data["errors"].get("holdings") or "보유내역을 최근 10분 안에 확인하지 못했습니다.")
        lines.append(f"⚠ 보유내역 조회 실패: {reason}")
        if holdings:
            lines.append(f"아래는 {kst_time(data.get('holdings_at'))}에 마지막으로 확인한 내용입니다.")
    if data["errors"].get("prices"):
        lines.append(f"⚠ {data['errors']['prices']}")
    if not holdings:
        lines.append("표시할 보유 종목이 없습니다." if current else "마지막으로 확인한 보유 종목도 없습니다.")
        return clip(lines)

    rows = await asyncio.to_thread(broker.live_watch.snapshot, broker.engine, broker.connected, now, holdings)
    signals = dashboard_signals(rows, broker.watch_candles, now, near_percent)["groups"]
    flags = {}
    for kind in ("down", "up"):
        for item in signals[kind]:
            flags.setdefault(item["symbol"], []).append(f"{'급락' if kind == 'down' else '급등'} {signed(item['change'], 1)}")
    for kind in ("exit", "target"):
        for item in signals[kind]:
            state = "도달" if item["reached"] else "근접"
            flags.setdefault(item["symbol"], []).append(
                f"{item['label']} {state} {money(item['level'], item['currency'])} ({item['basis'] or '기준 정보 없음'})")
    order = {item["symbol"]: index for index, item in enumerate(
        signals["down"] + signals["exit"] + signals["up"] + signals["target"])}

    def change_of(row):
        at = timestamp(row.get("at"))
        if not row.get("price") or not at:
            return None
        change = session_change(row["price"], at, row["currency"], broker.watch_candles.get(row["symbol"], (None, {}))[1])
        return None if change is None else float(change)

    rows.sort(key=lambda row: (row["symbol"] not in order, order.get(row["symbol"], 0), row["name"]))
    flagged = sum(1 for row in rows if row["symbol"] in flags)
    lines.append(f"보유 {len(rows)}종목 · 확인 필요 {flagged}종목 (급등락 ±{MOVE_PERCENT}%, 검토 구간 ±{near_percent:g}%)")
    for row in rows:
        lines.append("")
        lines.append(f"{'❗ ' if row['symbol'] in flags else ''}{stock_label(row['name'], row['symbol'])} {money(row['price'], row['currency'])} "
                     f"({signed(change) if (change := change_of(row)) is not None else '등락률 계산 불가'})")
        lines.append(f"  시세 {quote_note(row, now)}")
        for flag in flags.get(row["symbol"], []):
            lines.append(f"  · {flag}")
    return clip(lines)


async def rebalance_report(account, engine, now, base_url):
    link = f"{base_url}/rebalance" if base_url else "InvestPilot 리밸런싱 화면"
    settings, plans = await asyncio.to_thread(rebalance.load, engine)
    if not settings.targets:
        return f"[리밸런싱] 목표 비중이 비어 있습니다. 리밸런싱 화면에서 목표 비중을 먼저 설정하세요.\n{link}"
    broker = account["broker"]
    if not broker.status()["configured"]:
        return "토스 API가 연결되지 않았습니다. InvestPilot 설정에서 먼저 연결하세요."
    try:
        async with account["lock"]:
            raw = await rebalance.read_account(broker, [s for s, p in settings.targets.items() if p])
            raw["names"] = await rebalance.names_for(broker, engine, list(settings.targets), asyncio.to_thread)
        plan = rebalance.analyze(raw, settings, now)
    except rebalance.PlanError as exc:
        return f"[리밸런싱] 미리보기를 만들지 못했습니다: {exc}\n{link}"
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return f"[리밸런싱] 토스에서 계좌 정보를 조회하지 못했습니다. 연결 설정과 허용 IP를 확인하세요.\n{link}"

    lines = [f"[리밸런싱 미리보기] {kst_time(now)} 조회 · 저장·주문하지 않음",
             f"총 평가 {money(Decimal(plan['total_krw']), 'KRW')} · 허용 범위 ±{settings.band_pct:g}%p",
             f"현금 {plan['cash_pct']}% (목표 {plan['cash_target_pct']}%)"]
    adjust = [p for p in plan["positions"] if p["action"] != "유지"]
    orders = {o["symbol"]: o for o in plan["orders"]}
    lines.append(f"조정 대상 {len(adjust)}종목 · 유지 {len(plan['positions']) - len(adjust)}종목")
    for position in adjust:
        order = orders.get(position["symbol"])
        detail = (f"{'매도' if order['side'] == 'SELL' else '매수'} {order['quantity']}주 "
                  f"{money(Decimal(order['price']), order['currency'])}" if order else (position.get("note") or "주문 없음"))
        lines.append(f"· {stock_label(position['name'], position['symbol'])} {position['current_pct']}% → 목표 {position['target_pct']}% "
                     f"{position['action']} · {detail}")
    cost = [money(Decimal(value), cur) for cur, value in plan["cost"].items() if Decimal(value)]
    lines.append(f"예상 비용(수수료·세금) {' + '.join(cost) if cost else '₩0'}")
    after = plan["after"]["cash"]
    lines.append(f"예상 잔여 현금 {money(Decimal(after['KRW']), 'KRW')}"
                 + (f" · {money(Decimal(after['USD']), 'USD')}" if Decimal(after["USD"]) else ""))
    for warning in plan["warnings"]:
        lines.append(f"⚠ {warning}")
    waiting = next((p for p in plans if any(o.get("status") in rebalance.RETRYABLE for o in p.get("orders", []))
                    and p.get("status") in ("preview", "active")), None)
    if waiting:
        lines.append(f"InvestPilot에 {kst_time(waiting.get('created_at'))}에 만든 계획이 그대로 있습니다. 봇은 이 계획을 바꾸지 않습니다.")
    lines.append(f"주문 승인과 실행은 InvestPilot에서만 합니다.\n{link}")
    return clip(lines)


def help_text(base_url):
    lines = ["[InvestPilot 봇 사용법]", "조회만 합니다. 주문은 만들거나 보내지 않습니다."]
    lines += [f"/{name} · {description}" for name, description in COMMANDS]
    lines.append("아래 버튼(내 보유, 리밸런싱, 오늘의 추천, 도움말)으로도 조회할 수 있습니다.")
    lines.append("오늘의 추천 종목은 국내 장 열리는 날 아침 8시 40분에 자동으로도 보내 드립니다.")
    lines.append(base_url or "InvestPilot 웹에서 자세히 확인하세요.")
    return "\n".join(lines)


# ---------------------------------------------------------------- receiver

class TelegramBot:
    def __init__(self, monitor, accounts, engine_for, *, client_factory=None,
                 refresh=refresh_watch_if_due):
        self.monitor = monitor
        self.accounts = accounts
        self.engine_for = engine_for
        self.client_factory = client_factory or (
            lambda: httpx.AsyncClient(timeout=LONG_POLL_SECONDS + 10, trust_env=False))
        self.refresh = refresh
        self.lock = asyncio.Lock()
        self.seen = {}  # bot id -> newest private chat (id, label) seen by the receiver
        self.running = False
        self.last_error = None  # the receiver's last polling failure, shown by chat detection
        self.commands_set = None
        self.decide = None  # async (proposal_id, "approve"|"hold") -> reply text; set by app.main

    @property
    def token(self):
        return self.monitor.poll_token

    @property
    def registered_chat(self):
        """The chat that may read account data: only the chat paired with the polled bot."""
        monitor = self.monitor
        return monitor.chat_id if monitor.alerts_enabled and monitor.token == monitor.poll_token else ""

    async def detect(self, token):
        """For the settings screen: the newest private chat seen for this bot, if any."""
        if not self.running:
            async with self.client_factory() as client:
                await self.poll(client, timeout=0)
        elif self.last_error is not None:
            raise self.last_error
        return self.seen.get(bot_id(token))

    async def poll(self, client, timeout=LONG_POLL_SECONDS):
        async with self.lock:
            token = self.token
            if not token:
                return 0
            bot = bot_id(token)
            engine = self.engine_for()
            offset = await asyncio.to_thread(next_offset, engine, bot)
            params = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            updates = await call(client, token, "getUpdates", **params)
            handled = 0
            for update in updates:
                update_id = update.get("update_id")
                if not isinstance(update_id, int):
                    continue
                if not await asyncio.to_thread(claim_update, engine, bot, update_id):
                    continue
                handled += 1
                if update.get("callback_query"):
                    await self.handle_button(client, token, update["callback_query"])
                else:
                    await self.handle(client, token, update.get("message") or {})
            return handled

    async def handle_button(self, client, token, query):
        """승인/보류 on an approval request. Only the registered private chat counts."""
        chat_id = self.registered_chat
        message = query.get("message") or {}
        sender = query.get("from") or {}
        data = str(query.get("data") or "")
        allowed = (bool(chat_id) and str(sender.get("id")) == chat_id
                   and str((message.get("chat") or {}).get("id")) == chat_id)
        match = re.fullmatch(r"rb:(ok|hold):([0-9a-f]{32})", data)
        try:
            await call(client, token, "answerCallbackQuery", callback_query_id=query.get("id"),
                       text="처리 중입니다…" if allowed and match else "처리할 수 없는 버튼입니다.")
        except (httpx.HTTPError, ValueError, KeyError):
            log.warning("telegram answerCallbackQuery failed")
        if not allowed or not match or self.decide is None:
            return
        try:  # take the buttons away so one request is answered once
            await call(client, token, "editMessageReplyMarkup", chat_id=chat_id,
                       message_id=message.get("message_id"), reply_markup={"inline_keyboard": []})
        except (httpx.HTTPError, ValueError, KeyError):
            log.warning("telegram editMessageReplyMarkup failed")
        try:
            text = await self.decide(match.group(2), "approve" if match.group(1) == "ok" else "hold")
        except Exception:
            log.warning("telegram approval failed")
            text = "[InvestPilot] 승인 처리 중 오류가 났습니다. 주문이 나갔는지 리밸런싱 화면에서 확인하세요."
        await self.reply(client, token, chat_id, text)

    async def handle(self, client, token, message):
        found = private_chat(message)
        if found:
            self.seen[bot_id(token)] = found
        chat_id = self.registered_chat
        if not found or not chat_id:
            return  # groups, channels, or no chat connected yet: never answer
        if not from_registered_chat(message, chat_id):
            await self.reply(client, token, found[0], UNREGISTERED, keyboard=False)
            return
        command = command_of(message.get("text"))
        try:
            text = await self.answer(command)
        except Exception:
            log.warning("telegram command failed")
            text = "조회 중 오류가 발생했습니다. 잠시 후 다시 시도하거나 InvestPilot에서 확인하세요."
        await self.reply(client, token, chat_id, text)

    async def answer(self, command):
        now = datetime.now(timezone.utc)
        base_url = self.monitor.base_url
        account = self.accounts.get("owner")
        if command == "holdings":
            return await holdings_report(account, now, self.monitor.near_percent, self.refresh)
        if command == "rebalance":
            return await rebalance_report(account, self.engine_for(), now, base_url)
        if command == "picks":
            return await daily_picks.report(self.engine_for(), now, base_url)
        if command == "help":
            return help_text(base_url)
        return "알 수 없는 명령입니다. /help 로 사용법을 확인하세요."

    async def reply(self, client, token, chat_id, text, keyboard=True):
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if keyboard:
            payload["reply_markup"] = KEYBOARD
        try:
            await call(client, token, "sendMessage", **payload)
        except (httpx.HTTPError, ValueError, KeyError):
            log.warning("telegram reply failed")

    async def register_commands(self, client):
        if self.token and self.commands_set != self.token:
            try:
                await call(client, self.token, "setMyCommands",
                           commands=[{"command": name, "description": text} for name, text in COMMANDS])
                self.commands_set = self.token
            except (httpx.HTTPError, ValueError, KeyError):
                log.warning("telegram setMyCommands failed")

    async def loop(self):
        async with self.client_factory() as client:
            while True:
                if not self.token:
                    self.running = False
                    await asyncio.sleep(IDLE_SECONDS)
                    continue
                self.running = True
                try:
                    await self.register_commands(client)
                    await self.poll(client)
                    self.last_error = None
                except asyncio.CancelledError:
                    self.running = False
                    raise
                except Exception as exc:
                    # 409: a webhook or another instance is reading this bot. Never log the URL (token).
                    log.warning("telegram command polling failed")
                    self.last_error = exc
                    await asyncio.sleep(RETRY_SECONDS)
