"""Real Toss orders that need a person's approval for every single order.

Live-watch signals only create *proposals*. Nothing is sent to the broker until the
account owner approves one proposal on the live-watch page, and only while both the
server switch (INVESTPILOT_REAL_ORDERS=true) and the account's own switch are on.
Research, AI lab and paper engines must never import this module.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field

from app import krx_calendar
from app.live_watch import KST, read_setting, write_setting

SETTINGS_KEY = "real_order_settings"
ORDERS_KEY = "real_orders"
HISTORY_LIMIT = 200
PROPOSAL_TTL = timedelta(minutes=5)
MAX_PRICE_DRIFT = Decimal("0.01")
OPEN_STATUSES = {"PENDING", "PENDING_CANCEL", "PENDING_REPLACE", "PARTIAL_FILLED"}
DEFAULT_SETTINGS = {"enabled": False, "per_order_krw": 300_000, "daily_buy_krw": 1_000_000}


class RealOrderSettings(BaseModel):
    enabled: bool = False
    per_order_krw: int = Field(default=300_000, ge=10_000, le=5_000_000)
    daily_buy_krw: int = Field(default=1_000_000, ge=10_000, le=20_000_000)


class Approval(BaseModel):
    quantity: int = Field(gt=0, le=1_000_000)
    confirm: bool


class OrderRefused(ValueError):
    """Shown to the user as is; never contains secrets or account identifiers."""


def server_enabled():
    return os.getenv("INVESTPILOT_REAL_ORDERS", "false").lower() == "true"


def tick_size(price):
    for limit, tick in ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500)):
        if price < limit:
            return tick
    return 1_000


def limit_price(price, side):
    """Marketable KRX limit price on the tick grid: buys round up, sells round down."""
    tick = tick_size(price)
    if side == "BUY":
        return -(-price // tick) * tick
    return max(tick, price // tick * tick)


def order_window(now):
    """Clock-only pre-filter: weekday 09:00-15:20 KST. It does not know KRX holidays or special
    hours, so it only decides when to *look* (proposals, loops); sending needs app.krx_calendar."""
    return krx_calendar.clock_window(now)


def kst_day(value):
    return datetime.fromisoformat(value).astimezone(KST).date()


def load(engine):
    with engine.db() as connection:
        settings = {**DEFAULT_SETTINGS, **read_setting(connection, SETTINGS_KEY, {})}
        return settings, read_setting(connection, ORDERS_KEY, [])


def save_settings(engine, settings):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, SETTINGS_KEY, settings.model_dump())
    return settings.model_dump()


def update(engine, proposal_id, change):
    """Atomically apply change(record) -> record to one stored order record."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        records = read_setting(connection, ORDERS_KEY, [])
        for index, record in enumerate(records):
            if record["id"] == proposal_id:
                records[index] = change(dict(record))
                write_setting(connection, ORDERS_KEY, records)
                return records[index]
    raise OrderRefused("주문 제안을 찾을 수 없습니다.")


def propose(engine, items, now):
    """Turn fresh buy/reduce signals into pending proposals. Returns the stored records."""
    with engine.db() as connection:
        settings = {**DEFAULT_SETTINGS, **read_setting(connection, SETTINGS_KEY, {})}
        if not (server_enabled() and settings["enabled"]):
            return read_setting(connection, ORDERS_KEY, [])
        connection.execute("BEGIN IMMEDIATE")
        records = read_setting(connection, ORDERS_KEY, [])
        changed = False
        for record in records:
            if record["status"] == "proposed" and now >= datetime.fromisoformat(record["expires_at"]):
                record["status"] = "expired"
                changed = True
        today = now.astimezone(KST).date()
        for item in items:
            proposal = build_proposal(item, settings, now)
            if proposal is None:
                continue
            same = [r for r in records if r["symbol"] == proposal["symbol"] and r["side"] == proposal["side"]]
            # One proposal per signal, at most one live proposal and one sent order per symbol per day.
            if any(r["signal_at"] == proposal["signal_at"] or r["status"] == "proposed" for r in same):
                continue
            if any(r.get("submitted_at") and kst_day(r["submitted_at"]) == today for r in same):
                continue
            records.insert(0, proposal)
            changed = True
        if changed:
            records = records[:HISTORY_LIMIT]
            write_setting(connection, ORDERS_KEY, records)
        return records


def build_proposal(item, settings, now):
    signal = item.get("signal") or {}
    action = signal.get("action")
    if action not in ("buy", "reduce") or not item.get("fresh") or not order_window(now):
        return None
    if item.get("currency") != "KRW" or not str(item.get("symbol", "")).isdigit() or not item.get("price"):
        return None
    side = "BUY" if action == "buy" else "SELL"
    if (side == "SELL") != (item.get("group") == "holding"):
        return None
    price = limit_price(int(item["price"]), side)
    if side == "BUY":
        quantity = settings["per_order_krw"] // price
    else:
        try:
            quantity = int(Decimal(str(item.get("quantity") or 0)))
        except InvalidOperation:
            quantity = 0
    if quantity < 1:
        return None
    return {
        "id": uuid.uuid4().hex,
        "symbol": item["symbol"],
        "name": item.get("name") or item["symbol"],
        "side": side,
        "quantity": quantity,
        "price": price,
        "reason": signal.get("reason", ""),
        "signal_at": signal["at"],
        "created_at": now.isoformat(),
        "expires_at": (now + PROPOSAL_TTL).isoformat(),
        "status": "proposed",
    }


def check_approval(record, approval, settings, records, now, kr):
    if not server_enabled():
        raise OrderRefused("서버에서 실주문이 꺼져 있습니다.")
    if not settings["enabled"]:
        raise OrderRefused("설정에서 실주문 승인 모드를 먼저 켜세요.")
    if not approval.confirm:
        raise OrderRefused("주문 내용을 확인하고 승인하세요.")
    if record["status"] not in ("proposed", "unknown"):
        raise OrderRefused("이미 처리된 주문 제안입니다.")
    if record["status"] == "proposed" and now >= datetime.fromisoformat(record["expires_at"]):
        raise OrderRefused("승인 시간이 지났습니다. 새 신호를 기다리세요.")
    if record["status"] == "unknown" and now >= datetime.fromisoformat(record["submitted_at"]) + timedelta(minutes=9):
        raise OrderRefused("재전송 가능 시간이 지났습니다. 토스 앱에서 주문 여부를 확인하세요.")
    if not kr.open:
        raise OrderRefused(kr.reason)
    if approval.quantity > record["quantity"]:
        raise OrderRefused("제안 수량보다 많이 주문할 수 없습니다.")
    amount = approval.quantity * record["price"]
    if record["side"] == "BUY":
        if amount > settings["per_order_krw"]:
            raise OrderRefused("주문당 한도를 넘습니다.")
        today = now.astimezone(KST).date()
        spent = sum(
            r["approved_quantity"] * r["price"] for r in records
            if r["side"] == "BUY" and r["id"] != record["id"] and r.get("submitted_at")
            and r["status"] not in ("refused", "failed") and kst_day(r["submitted_at"]) == today
        )
        if spent + amount > settings["daily_buy_krw"]:
            raise OrderRefused("오늘 매수 한도를 넘습니다.")
    return amount


async def quote_price(broker, symbol, currency):
    """Current price from GET /api/v1/prices (`lastPrice`, official spec), or None."""
    quotes = await broker.read("/api/v1/prices", params={"symbols": symbol})
    quote = next((q for q in quotes or [] if q.get("symbol") == symbol and q.get("currency") == currency), None)
    try:
        price = Decimal(str(quote["lastPrice"])) if quote else None
    except (InvalidOperation, KeyError):
        return None
    return price if price is not None and price.is_finite() and price > 0 else None


async def submit(broker, body):
    """Send one approved LIMIT order. Returns (status, order_id, error) and never raises for
    broker outcomes: refused (4xx) is final, unknown can be retried with the same clientOrderId."""
    try:
        result = await broker.trade("POST", "/api/v1/orders", body)
    except OrderRefused as exc:
        return "refused", None, str(exc)
    except Exception:
        return "unknown", None, "응답을 받지 못했습니다. 다시 승인하면 같은 주문으로 확인합니다."
    return "sent", result["orderId"], None


async def approve(broker, engine, proposal_id, approval, now, run):
    """Validate against live broker data, then submit one LIMIT DAY order.

    `run` executes blocking DB work off the event loop (asyncio.to_thread in the app).
    """
    settings, records = await run(load, engine)
    record = next((r for r in records if r["id"] == proposal_id), None)
    if record is None:
        raise OrderRefused("주문 제안을 찾을 수 없습니다.")
    kr = await krx_calendar.kr_session(broker, now)
    check_approval(record, approval, settings, records, now, kr)

    current = await quote_price(broker, record["symbol"], "KRW")
    if not current or abs(current - record["price"]) / record["price"] > MAX_PRICE_DRIFT:
        raise OrderRefused("제안 이후 가격이 1% 넘게 움직였습니다. 새 신호를 기다리세요.")
    if record["side"] == "SELL":
        sellable = await broker.read("/api/v1/sellable-quantity", account=True, params={"symbol": record["symbol"]})
        if Decimal(str(sellable["sellableQuantity"])) < approval.quantity:
            raise OrderRefused("매도 가능 수량이 부족합니다.")
    else:
        power = await broker.read("/api/v1/buying-power", account=True, params={"currency": "KRW"})
        if Decimal(str(power["cashBuyingPower"])) < approval.quantity * record["price"]:
            raise OrderRefused("매수 가능 금액이 부족합니다.")

    def claim(stored):
        # Re-check under the write lock so two approvals cannot both submit.
        latest_settings, latest = load(engine)
        check_approval(stored, approval, latest_settings, latest, now, kr)
        stored.update(status="submitting", approved_quantity=approval.quantity,
                      submitted_at=stored.get("submitted_at") or now.isoformat())
        return stored

    record = await run(update, engine, proposal_id, claim)
    body = {
        "clientOrderId": record["id"], "symbol": record["symbol"], "side": record["side"],
        "orderType": "LIMIT", "timeInForce": "DAY",
        "quantity": str(record["approved_quantity"]), "price": str(record["price"]),
    }
    # Network outcome unknown -> "unknown": the same clientOrderId is idempotent for 10 minutes.
    status, order_id, error = await submit(broker, body)
    change = {"status": status, "error": error}
    if order_id:
        change["order_id"] = order_id
    return await run(update, engine, proposal_id, lambda r: {**r, **change})


async def refresh(broker, engine, proposal_id, run):
    _, records = await run(load, engine)
    record = next((r for r in records if r["id"] == proposal_id), None)
    if not record or not record.get("order_id"):
        raise OrderRefused("토스에 접수된 주문이 아닙니다.")
    detail = await broker.trade("GET", f"/api/v1/orders/{record['order_id']}")
    execution = detail.get("execution") or {}
    return await run(update, engine, proposal_id, lambda r: {
        **r, "broker_status": detail.get("status"),
        "filled_quantity": execution.get("filledQuantity"),
        "average_price": execution.get("averageFilledPrice"),
    })


async def cancel(broker, engine, proposal_id, run):
    _, records = await run(load, engine)
    record = next((r for r in records if r["id"] == proposal_id), None)
    if not record or not record.get("order_id"):
        raise OrderRefused("토스에 접수된 주문이 아닙니다.")
    if record.get("broker_status") not in (None, *OPEN_STATUSES):
        raise OrderRefused("이미 끝난 주문은 취소할 수 없습니다.")
    await broker.trade("POST", f"/api/v1/orders/{record['order_id']}/cancel", {})
    return await refresh(broker, engine, proposal_id, run)


def dismiss(engine, proposal_id):
    def change(record):
        if record["status"] != "proposed":
            raise OrderRefused("이미 처리된 주문 제안입니다.")
        return {**record, "status": "dismissed"}
    return update(engine, proposal_id, change)
