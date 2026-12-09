"""Telegram price alerts for the owner's holdings, and an optional keep-awake ping.

Alerts are notifications only: they never create, approve or send orders.
Configuration comes from the environment so no token or chat id is stored in Git:
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ALERT_NEAR_PERCENT (default 2).
The keep-awake ping requests this server's public /health URL (RENDER_EXTERNAL_URL)
so the free Render instance is not idled; set INVESTPILOT_KEEP_AWAKE=false to stop it.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone

import httpx

from app.live_watch import KST, read_setting, regular_hours, write_setting
from app.watch_market import WATCH_REFRESH_SECONDS, refresh_watch

log = logging.getLogger(__name__)
# httpx logs full request URLs at INFO, and the Telegram URL contains the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
SENT_KEY = "telegram_alerts_sent"
CHECK_SECONDS = 60
KEEP_AWAKE_SECONDS = 600


def won(value):
    return f"₩{int(value):,}"


def evaluate(rows, rules, live_prices, near_percent):
    """Return [(key, message)] for holdings near or through their review levels.

    The downside level is the saved sell review price, else the suggested review line.
    """
    near = near_percent / 100
    alerts = []
    for row in rows:
        if row.get("group") != "holding" or row.get("currency") != "KRW":
            continue
        symbol, name = row["symbol"], row.get("name") or row["symbol"]
        price = live_prices.get(symbol) or row.get("price")
        if not price:
            continue
        saved = (rules.get(symbol) or {}).get("exit")
        suggested = (row.get("sell_review_price") or {}).get("price")
        exit_price, exit_label = (saved, "매도 검토 기준가") if saved else (suggested, "하락 시 매도 검토선")
        if exit_price:
            if price <= exit_price:
                alerts.append((f"{symbol}:exit_hit:{exit_price}",
                               f"{name} {exit_label} 도달\n현재가 {won(price)} · 기준 {won(exit_price)}"))
            elif price <= exit_price * (1 + near):
                gap = (price / exit_price - 1) * 100
                alerts.append((f"{symbol}:exit_near:{exit_price}",
                               f"{name} {exit_label} 근접\n현재가 {won(price)} · 기준 {won(exit_price)} ({gap:.1f}% 위)"))
        target = (row.get("sell_target_price") or {}).get("price")
        if target and target * (1 - near) <= price:
            gap = (target / price - 1) * 100
            where = f"{gap:.1f}% 아래" if gap > 0 else "도달"
            alerts.append((f"{symbol}:target_near:{target}",
                           f"{name} 익절 참고가 근접\n현재가 {won(price)} · 참고가 {won(target)} ({where})"))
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
    def __init__(self, accounts):
        self.accounts = accounts
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        self.near_percent = float(os.getenv("ALERT_NEAR_PERCENT", "2"))
        base = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        self.base_url = base
        self.keep_awake = bool(base) and os.getenv("INVESTPILOT_KEEP_AWAKE", "true").lower() != "false"
        self.last_ping = float("-inf")

    @property
    def alerts_enabled(self):
        return bool(self.token and self.chat_id)

    def status(self):
        return {"telegram": self.alerts_enabled, "keep_awake": self.keep_awake, "near_percent": self.near_percent}

    async def send(self, client, text):
        link = f"\n{self.base_url}/live-watch" if self.base_url else ""
        r = await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json={"chat_id": self.chat_id, "text": f"[InvestPilot] {text}{link}",
                                    "disable_web_page_preview": True})
        r.raise_for_status()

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
        live = {}
        for row in rows:
            state = broker.live_watch.instruments.get(row["symbol"])
            if state and -5 <= (now - state.at).total_seconds() <= 60:
                live[row["symbol"]] = state.current.close
        rules = await asyncio.to_thread(saved_rules, broker.engine, [row["symbol"] for row in rows])
        alerts = evaluate(rows, {k: v for k, v in rules.items() if v}, live, self.near_percent)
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
        if not (self.alerts_enabled or self.keep_awake):
            return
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
