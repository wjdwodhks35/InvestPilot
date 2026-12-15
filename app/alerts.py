"""Telegram price alerts for the owner's holdings, and an optional keep-awake ping.

Alerts are notifications only: they never create, approve or send orders.
The bot token and chat id come from the settings screen (encrypted in the settings
store, see app/telegram_settings.py) or, as a fallback, from the environment:
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID. ALERT_NEAR_PERCENT (default 2) stays an env var.
The keep-awake ping requests this server's public /health URL (RENDER_EXTERNAL_URL)
so the free Render instance is not idled; set INVESTPILOT_KEEP_AWAKE=false to stop it.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import httpx

from app.live_watch import KST, read_setting, regular_hours, write_setting
from app.stock_label import stock_label
from app.watch_market import WATCH_REFRESH_SECONDS, refresh_watch

log = logging.getLogger(__name__)
# httpx logs full request URLs at INFO, and the Telegram URL contains the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
SENT_KEY = "telegram_alerts_sent"
CHECK_SECONDS = 60
KEEP_AWAKE_SECONDS = 600
IDLE_SECONDS = 5


async def send_message(client, token, chat_id, text):
    r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True})
    r.raise_for_status()


def won(value):
    return f"₩{int(value):,}"


def kst_time(value):
    """'12/10 10:31' in KST for an ISO time or datetime; '시각 없음' when unknown."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            value = None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return "시각 없음"
    return value.astimezone(KST).strftime("%m/%d %H:%M")


def review_events(row, price, rule, near_percent):
    """Return the same price-band events for the dashboard and Telegram."""
    if not price:
        return []
    saved = rule.get("exit")
    suggested = row.get("sell_review_price") or {}
    target = row.get("sell_target_price") or {}
    exit_price = saved or suggested.get("price")
    bands = (
        ("exit", exit_price, "매도 검토 기준가" if saved else "하락 시 매도 검토선",
         "직접 설정" if saved else suggested.get("basis")),
        ("target", target.get("price"), "익절 참고가", target.get("basis")),
    )
    events = []
    percent = Decimal(str(near_percent)) / 100
    unit = Decimal("0.01") if row.get("currency") == "USD" else Decimal(1)
    for kind, level, label, basis in bands:
        if not level:
            continue
        downside = kind == "exit"
        decimal_level = Decimal(str(level))
        lower = level if downside else float((decimal_level * (1 - percent)).quantize(unit, rounding=ROUND_CEILING))
        upper = float((decimal_level * (1 + percent)).quantize(unit, rounding=ROUND_FLOOR)) if downside else level
        if (downside and price > upper) or (not downside and price < lower):
            continue
        reached = price <= level if downside else price >= level
        events.append({"kind": kind, "reached": reached, "level": level, "label": label, "basis": basis,
                       "lower": lower, "upper": upper, "gap": (price / level - 1) * 100})
    return events


def evaluate(rows, rules, live_prices, near_percent, quote_times=None):
    quote_times = quote_times or {}
    alerts = []
    for row in rows:
        if row.get("group") != "holding" or row.get("currency") != "KRW":
            continue
        symbol = row["symbol"]
        name = stock_label(row.get("name"), symbol)
        price = live_prices.get(symbol) or row.get("price")
        for event in review_events(row, price, rules.get(symbol) or {}, near_percent):
            kind, reached, level = event["kind"], event["reached"], event["level"]
            suffix = "hit" if kind == "exit" and reached else "near"
            label = f"{event['label']} {'도달' if reached else '근접'}"
            detail = "" if reached else f" ({abs(event['gap']):.1f}% {'위' if kind == 'exit' else '아래'})"
            price_label = "검토 가격" if kind == "exit" else "익절 참고가"
            at = quote_times.get(symbol) if symbol in live_prices else row.get("quote_at")
            alerts.append((f"{symbol}:{kind}_{suffix}:{level}",
                           f"{name} {label}\n현재가 {won(price)} · {price_label} {won(level)}{detail}"
                           f"\n근거: {event['basis'] or '기준 정보 없음'}\n시세 시각: {kst_time(at)}"))
    return alerts


def claim_new(engine, keys, today):
    """Record which alerts are new today; each key is sent at most once per KST day."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        sent = {k: v for k, v in read_setting(connection, SENT_KEY, {}).items() if v == today}
        new = [key for key in keys if key not in sent]
        if new:
            sent.update((key, today) for key in new)
            write_setting(connection, SENT_KEY, sent)
        return new


def release(engine, keys):
    """Forget keys whose message could not be sent, so the next check retries them."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        sent = read_setting(connection, SENT_KEY, {})
        write_setting(connection, SENT_KEY, {k: v for k, v in sent.items() if k not in keys})


def saved_rules(engine, symbols):
    with engine.db() as connection:
        return {s: (read_setting(connection, f"live_watch_rule:{s}", None) or {}).get("rule") for s in symbols}


class AlertMonitor:
    def __init__(self, accounts, saved=None):
        self.accounts = accounts
        self.configure(saved)
        self.near_percent = float(os.getenv("ALERT_NEAR_PERCENT", "2"))
        base = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        self.base_url = base
        self.keep_awake = bool(base) and os.getenv("INVESTPILOT_KEEP_AWAKE", "true").lower() != "false"
        self.last_ping = float("-inf")

    def configure(self, saved):
        """Use a complete saved bot+chat pair; otherwise fall back to the environment."""
        saved = saved or {}
        if saved.get("bot_token") and saved.get("chat_id"):
            self.token, self.chat_id, self.source = saved["bot_token"], str(saved["chat_id"]), "saved"
        else:
            self.token = os.getenv("TELEGRAM_BOT_TOKEN", "")
            self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
            self.source = "environment" if self.token and self.chat_id else "unconfigured"
        # The command bot polls the saved bot even while its chat is still being detected.
        self.poll_token = saved.get("bot_token") or self.token

    @property
    def alerts_enabled(self):
        return bool(self.token and self.chat_id)

    def status(self):
        return {"telegram": self.alerts_enabled, "keep_awake": self.keep_awake, "near_percent": self.near_percent}

    async def send(self, client, text):
        link = f"\n{self.base_url}/live-watch" if self.base_url else ""
        await send_message(client, self.token, self.chat_id, f"[InvestPilot] {text}{link}")

    async def ping(self, client):
        if self.keep_awake and time.monotonic() - self.last_ping >= KEEP_AWAKE_SECONDS:
            self.last_ping = time.monotonic()
            try:
                await client.get(self.base_url + "/health")
            except httpx.HTTPError:
                log.warning("keep-awake ping failed")

    async def check(self, client, now):
        if not self.alerts_enabled or not regular_hours(now):
            return 0
        account = self.accounts.get("owner")
        broker = account["broker"]
        if not broker.status()["configured"] or broker.engine is None:
            return 0
        async with account["lock"]:
            at = broker.watch_data["at"]
            if not at or (now - datetime.fromisoformat(at)).total_seconds() >= WATCH_REFRESH_SECONDS:
                await refresh_watch(broker, now)
        data = broker.watch_data
        if "holdings" in data["errors"]:
            return 0
        rows = [row for row in data["items"] if row["group"] == "holding"]
        live, live_at = {}, {}
        for row in rows:
            state = broker.live_watch.instruments.get(row["symbol"])
            if state and -5 <= (now - state.at).total_seconds() <= 60:
                live[row["symbol"]] = state.current.close
                live_at[row["symbol"]] = state.at
        rules = await asyncio.to_thread(saved_rules, broker.engine, [row["symbol"] for row in rows])
        alerts = evaluate(rows, {k: v for k, v in rules.items() if v}, live, self.near_percent, live_at)
        if not alerts:
            return 0
        today = now.astimezone(KST).date().isoformat()
        new = set(await asyncio.to_thread(claim_new, broker.engine, [key for key, _ in alerts], today))
        failed = []
        for key, text in alerts:
            if key in new:
                try:
                    await self.send(client, text)
                except httpx.HTTPError:
                    failed.append(key)
        if failed:
            await asyncio.to_thread(release, broker.engine, failed)
            log.warning("telegram alert send failed")
        return len(new) - len(failed)

    async def loop(self):
        # Idle until the settings screen connects a bot, instead of exiting for good.
        while not (self.alerts_enabled or self.keep_awake):
            await asyncio.sleep(IDLE_SECONDS)
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            while True:
                await self.ping(client)
                try:
                    await self.check(client, datetime.now(timezone.utc))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Never log the request URL: it contains the bot token.
                    log.warning("price alert check failed")
                await asyncio.sleep(CHECK_SECONDS)
