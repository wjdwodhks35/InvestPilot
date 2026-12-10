"""Rebalance a real Toss account toward target weights, with approval for every send.

Flow: read the account (holdings, cash per currency, open orders, commission rates, FX)
-> compare current and target weights -> preview orders with costs and the result
-> send only the orders a person approved -> read fills and recompute the balance.

Building a plan never sends anything. Orders go out only through `approve`, and only
while the server switch (INVESTPILOT_REAL_ORDERS) and the account's real-order switch
from app.real_orders are both on. Research, AI lab and paper engines must not import it.
"""

import re
import uuid
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from pydantic import BaseModel, Field, field_validator, model_validator

from app import real_orders
from app.live_watch import KST, read_setting, write_setting
from app.portfolio import exchange_rate

SETTINGS_KEY = "rebalance_settings"
PLANS_KEY = "rebalance_plans"
PLAN_LIMIT = 20
PLAN_TTL = timedelta(minutes=5)
CASH_RETRY_WINDOW = timedelta(minutes=30)
UNKNOWN_RETRY_WINDOW = timedelta(minutes=9)
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
OPEN_STATUSES = real_orders.OPEN_STATUSES
RETRYABLE = {"planned", "unknown", "waiting_cash"}
ZERO = Decimal(0)


class RebalanceSettings(BaseModel):
    """Target weight (%) per symbol. Whatever is left up to 100% is the cash target."""
    targets: dict[str, float] = Field(default_factory=dict)
    band_pct: float = Field(default=2.0, ge=0.5, le=20)
    max_plan_krw: int = Field(default=3_000_000, ge=10_000, le=50_000_000)
    kr_sell_tax_pct: float = Field(default=0.20, ge=0, le=1)

    @field_validator("targets")
    @classmethod
    def valid_targets(cls, value):
        if len(value) > 50:
            raise ValueError("목표 종목은 50개까지입니다.")
        cleaned = {}
        for symbol, pct in value.items():
            symbol = symbol.strip().upper()
            if not SYMBOL.match(symbol):
                raise ValueError(f"종목 코드가 올바르지 않습니다: {symbol[:12]}")
            if not 0 <= pct <= 100:
                raise ValueError("목표 비중은 0~100% 사이여야 합니다.")
            cleaned[symbol] = round(float(pct), 2)
        return cleaned

    @model_validator(mode="after")
    def total_at_most_100(self):
        if sum(self.targets.values()) > 100.0001:
            raise ValueError("목표 비중 합계가 100%를 넘습니다.")
        return self


class Pick(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    quantity: int = Field(gt=0, le=1_000_000)


class Approval(BaseModel):
    orders: list[Pick] = Field(min_length=1, max_length=50)
    confirm: bool


class PlanError(ValueError):
    """Shown to the user as is."""


# ---------------------------------------------------------------- storage

def load(engine):
    with engine.db() as connection:
        settings = read_setting(connection, SETTINGS_KEY, None)
        return (RebalanceSettings(**settings) if settings else RebalanceSettings()), read_setting(connection, PLANS_KEY, [])


def save_settings(engine, settings):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, SETTINGS_KEY, settings.model_dump())
    return settings.model_dump()


def store_plan(engine, plan):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        plans = read_setting(connection, PLANS_KEY, [])
        write_setting(connection, PLANS_KEY, [plan, *plans][:PLAN_LIMIT])
    return plan


def update_plan(engine, plan_id, change):
    """Atomically apply change(plan) -> plan to one stored plan."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        plans = read_setting(connection, PLANS_KEY, [])
        for index, plan in enumerate(plans):
            if plan["id"] == plan_id:
                plans[index] = change(plan)
                write_setting(connection, PLANS_KEY, plans)
                return plans[index]
    raise real_orders.OrderRefused("리밸런싱 계획을 찾을 수 없습니다.")


def update_order(engine, plan_id, order_id, fields):
    def change(plan):
        for order in plan["orders"]:
            if order["id"] == order_id:
                order.update(fields)
        return plan
    return update_plan(engine, plan_id, change)


# ---------------------------------------------------------------- numbers

def dec(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def text(value):
    return None if value is None else format(value.normalize(), "f") if value == value.to_integral_value() \
        else format(value, "f")


def money(value, currency):
    """Round for display/storage: KRW to won, USD to cents."""
    if value is None:
        return None
    step = Decimal(1) if currency == "KRW" else Decimal("0.01")
    return text(value.quantize(step))


def pct(value):
    return None if value is None else float(round(value, 2))


def limit_price(price, side, currency):
    """Marketable limit price on the tick grid: buys round up, sells round down.

    KRW uses the KRX tick table; USD uses $0.01 at or above $1 and $0.0001 below
    (the official spec truncates finer digits)."""
    if currency == "KRW":
        return Decimal(real_orders.limit_price(int(price.to_integral_value(ROUND_CEILING if side == "BUY" else ROUND_FLOOR)), side))
    tick = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    rounded = price.quantize(tick, ROUND_CEILING if side == "BUY" else ROUND_FLOOR)
    return max(rounded, tick)


def commission_rates(raw, now):
    """marketCountry -> rate valid today (KST), from GET /api/v1/commissions."""
    today = now.astimezone(KST).date().isoformat()
    rates = {}
    for row in raw or []:
        rate = dec(row.get("commissionRate"))
        start, end = row.get("startDate"), row.get("endDate")
        if rate is None or rate < 0 or (start and start > today) or (end and end < today):
            continue
        rates[row.get("marketCountry")] = rate
    return rates


def us_regular_open(calendar, now):
    """True inside today's US regular session per GET /api/v1/market-calendar/US."""
    try:
        session = ((calendar or {}).get("today") or {}).get("regularMarket")
        if not session:
            return False
        start = datetime.fromisoformat(session["startTime"])
        end = datetime.fromisoformat(session["endTime"])
        return start <= now < end
    except (KeyError, TypeError, ValueError):
        return False


def market_open(market, now, us_open):
    return real_orders.order_window(now) if market == "KR" else bool(us_open)


# ---------------------------------------------------------------- plan

def analyze(raw, settings, now):
    """Pure: account snapshot + targets -> comparison, order preview and expected result."""
    fx = exchange_rate(raw.get("fx"), now) if raw.get("fx") else None
    rate = Decimal(fx["rate"]) if fx else None
    cash = {cur: dec((raw.get("cash") or {}).get(cur)) or ZERO for cur in ("KRW", "USD")}
    rates = commission_rates(raw.get("commissions"), now)
    tax_rate = Decimal(str(settings.kr_sell_tax_pct)) / 100
    band = Decimal(str(settings.band_pct))
    open_symbols = {o.get("symbol") for o in raw.get("open_orders") or []}
    warnings = []

    rows = {}
    for item in (raw.get("holdings") or {}).get("items", []):
        symbol = item.get("symbol", "")
        rows[symbol] = dict(symbol=symbol, name=item.get("name") or symbol, currency=item.get("currency"),
                            quantity=dec(item.get("quantity")) or ZERO, price=dec(item.get("lastPrice")))
    quotes = {q.get("symbol"): q for q in raw.get("quotes") or []}
    for symbol in settings.targets:
        if symbol not in rows:
            quote = quotes.get(symbol) or {}
            rows[symbol] = dict(symbol=symbol, name=symbol, currency=quote.get("currency"),
                                quantity=ZERO, price=dec(quote.get("lastPrice")))

    def factor(currency):
        return Decimal(1) if currency == "KRW" else rate if currency == "USD" else None

    needs_usd = cash["USD"] > 0 or any(r["currency"] == "USD" for r in rows.values())
    if needs_usd and rate is None:
        raise PlanError("유효한 USD/KRW 환율을 확인하지 못해 비중을 계산할 수 없습니다. 잠시 뒤 다시 시도하세요.")
    for row in rows.values():
        if row["currency"] not in ("KRW", "USD"):
            raise PlanError(f"{row['symbol']}: 지원하지 않는 통화이거나 현재가를 찾지 못했습니다.")
        if row["price"] is None or row["price"] <= 0:
            raise PlanError(f"{row['symbol']}: 현재가를 확인하지 못했습니다.")
        row["value"] = row["quantity"] * row["price"]
        row["value_krw"] = row["value"] * factor(row["currency"])
    cash_krw = cash["KRW"] + cash["USD"] * (rate or ZERO)
    total = sum((r["value_krw"] for r in rows.values()), ZERO) + cash_krw
    if total <= 0:
        raise PlanError("평가금액과 예수금이 없어 비중을 계산할 수 없습니다.")

    positions, wanted = [], []
    for row in sorted(rows.values(), key=lambda r: r["value_krw"], reverse=True):
        current = row["value_krw"] / total * 100
        target = Decimal(str(settings.targets.get(row["symbol"], 0)))
        diff = current - target
        if abs(diff) <= band:
            action, reason = "유지", f"목표 {pct(target)}%와 차이 {pct(diff):+}%p, 허용 범위 ±{settings.band_pct}%p 안"
        elif diff > 0:
            action = "축소"
            reason = (f"목표에 없는 종목이라 목표 0%로 봄, 현재 {pct(current)}%" if row["symbol"] not in settings.targets
                      else f"목표 {pct(target)}%보다 {pct(diff)}%p 높음, 허용 범위 ±{settings.band_pct}%p 초과")
        else:
            action, reason = "확대", f"목표 {pct(target)}%보다 {pct(-diff)}%p 낮음, 허용 범위 ±{settings.band_pct}%p 초과"
        note = None
        if action != "유지":
            side = "SELL" if action == "축소" else "BUY"
            price = limit_price(row["price"], side, row["currency"])
            gap = abs(target / 100 * total / factor(row["currency"]) - row["value"])
            quantity = int(gap // price)
            if side == "SELL":
                quantity = min(quantity, int(row["quantity"]))
            if row["symbol"] in open_symbols:
                note = "미체결 주문이 있어 이번 계획에서 제외했습니다."
            elif quantity < 1:
                note = "차이가 1주 가격보다 작아 주문하지 않습니다."
            else:
                wanted.append(dict(row=row, side=side, price=price, quantity=quantity, reason=reason,
                                   priority=abs(diff)))
        positions.append(dict(symbol=row["symbol"], name=row["name"], currency=row["currency"],
                              quantity=text(row["quantity"]), price=text(row["price"]),
                              value=money(row["value"], row["currency"]), value_krw=money(row["value_krw"], "KRW"),
                              current_pct=pct(current), target_pct=pct(target), diff_pct=pct(diff),
                              action=action, reason=reason, note=note,
                              open_order=row["symbol"] in open_symbols))

    # Sells first, then buys in order of the largest shortfall, each paid from its own currency.
    available = dict(cash)
    orders = []
    for want in sorted(wanted, key=lambda w: (w["side"] != "SELL", -w["priority"])):
        row, side, price = want["row"], want["side"], want["price"]
        currency = row["currency"]
        market = "KR" if currency == "KRW" else "US"
        fee_rate = rates.get(market)
        if fee_rate is None:
            fee_rate = ZERO
            warnings.append(f"{market} 수수료율을 확인하지 못해 예상 수수료를 0으로 계산했습니다.")
        quantity = want["quantity"]
        reason = want["reason"]
        if side == "BUY":
            per_share = price * (1 + fee_rate)
            affordable = int(max(available[currency], ZERO) // per_share)
            if affordable < quantity:
                if affordable < 1:
                    positions_note(positions, row["symbol"], f"{currency} 현금이 부족해 매수하지 않습니다. 환전은 하지 않습니다.")
                    continue
                quantity = affordable
                reason += f", {currency} 현금에 맞춰 수량 축소"
        amount = price * quantity
        commission = amount * fee_rate
        tax = amount * tax_rate if side == "SELL" and market == "KR" else ZERO
        available[currency] += (amount - commission - tax) if side == "SELL" else -(amount + commission)
        row["quantity"] += -quantity if side == "SELL" else quantity
        orders.append(dict(id=uuid.uuid4().hex, symbol=row["symbol"], name=row["name"], market=market,
                           currency=currency, side=side, quantity=quantity, price=text(price),
                           amount=money(amount, currency), commission=money(commission, currency),
                           tax=money(tax, currency), cost=money(commission + tax, currency),
                           amount_krw=money(amount * factor(currency), "KRW"), reason=reason, status="planned"))
    if market_note := ("미국 매도 시 부과되는 제세금은 예상 비용에 넣지 않았고, 체결 후 토스가 알려준 실제 값으로 반영합니다."
                       if any(o["side"] == "SELL" and o["market"] == "US" for o in orders) else None):
        warnings.append(market_note)

    after = balance(rows.values(), available, rate, settings)
    gross = sum((Decimal(o["amount_krw"]) for o in orders), ZERO)
    if gross > settings.max_plan_krw:
        warnings.append(f"계획 전체 매매 금액이 한도 {settings.max_plan_krw:,}원을 넘습니다. 한도 안으로 골라서 승인하세요.")
    return dict(
        fx=fx, total_krw=money(total, "KRW"),
        cash={cur: money(cash[cur], cur) for cur in cash},
        cash_target_pct=pct(100 - sum((Decimal(str(v)) for v in settings.targets.values()), ZERO)),
        cash_pct=pct(cash_krw / total * 100),
        positions=positions, orders=orders, after=after,
        gross_krw=money(gross, "KRW"),
        cost={cur: money(sum((Decimal(o["cost"]) for o in orders if o["currency"] == cur), ZERO), cur)
              for cur in ("KRW", "USD")},
        open_orders=[dict(symbol=o.get("symbol"), side=o.get("side"), quantity=o.get("quantity"),
                          status=o.get("status")) for o in raw.get("open_orders") or []],
        warnings=list(dict.fromkeys(warnings)),
    )


def positions_note(positions, symbol, note):
    for position in positions:
        if position["symbol"] == symbol:
            position["note"] = note


def balance(rows, cash, rate, settings):
    """Weights for given quantities (valued at the plan's prices) and cash per currency."""
    rows = list(rows)
    values = {r["symbol"]: r["quantity"] * r["price"] * (Decimal(1) if r["currency"] == "KRW" else rate or ZERO)
              for r in rows}
    cash_krw = cash["KRW"] + cash["USD"] * (rate or ZERO)
    total = sum(values.values(), ZERO) + cash_krw
    return dict(
        total_krw=money(total, "KRW"),
        cash={cur: money(cash[cur], cur) for cur in cash},
        cash_pct=pct(cash_krw / total * 100) if total else None,
        positions=[dict(symbol=r["symbol"], name=r["name"], quantity=text(r["quantity"]),
                        pct=pct(values[r["symbol"]] / total * 100) if total else None,
                        target_pct=settings.targets.get(r["symbol"], 0.0)) for r in rows],
    )


async def read_account(broker, symbols):
    """Everything a plan needs, read-only. `symbols` are target symbols that may not be held."""
    holdings = await broker.read("/api/v1/holdings", account=True)
    cash = {}
    for currency in ("KRW", "USD"):
        cash[currency] = (await broker.read("/api/v1/buying-power", account=True,
                                            params={"currency": currency}))["cashBuyingPower"]
    open_orders = (await broker.read("/api/v1/orders", account=True, params={"status": "OPEN"}))["orders"]
    commissions = await broker.read("/api/v1/commissions", account=True)
    fx = await broker.read("/api/v1/exchange-rate", params={"baseCurrency": "USD", "quoteCurrency": "KRW"})
    held = {item.get("symbol") for item in holdings.get("items", [])}
    missing = sorted(set(symbols) - held)
    quotes = await broker.read("/api/v1/prices", params={"symbols": ",".join(missing)}) if missing else []
    return dict(holdings=holdings, cash=cash, open_orders=open_orders, commissions=commissions, fx=fx, quotes=quotes)


async def create_plan(broker, engine, now, run):
    settings, _ = await run(load, engine)
    raw = await read_account(broker, settings.targets)
    plan = analyze(raw, settings, now)
    plan.update(id=uuid.uuid4().hex, created_at=now.isoformat(), expires_at=(now + PLAN_TTL).isoformat(),
                status="preview", settings=settings.model_dump())
    # Keep the plan-time balance so fills can be applied to it later.
    plan["basis"] = dict(
        cash={cur: plan["cash"][cur] for cur in ("KRW", "USD")},
        positions=[dict(symbol=p["symbol"], name=p["name"], currency=p["currency"],
                        quantity=p["quantity"], price=p["price"]) for p in plan["positions"]],
    )
    return await run(store_plan, engine, plan)


# ---------------------------------------------------------------- approval

def check_approval(plan, approval, settings, order_settings, now, us_open):
    if not real_orders.server_enabled():
        raise real_orders.OrderRefused("서버에서 실주문이 꺼져 있습니다.")
    if not order_settings["enabled"]:
        raise real_orders.OrderRefused("실시간 판단 화면의 실주문 설정에서 승인 모드를 먼저 켜세요.")
    if not approval.confirm:
        raise real_orders.OrderRefused("주문 내용을 확인하고 승인하세요.")
    orders = {o["id"]: o for o in plan["orders"]}
    if len({p.id for p in approval.orders}) != len(approval.orders):
        raise real_orders.OrderRefused("같은 주문을 두 번 고를 수 없습니다.")
    created = datetime.fromisoformat(plan["created_at"])
    gross = ZERO
    rate = Decimal(plan["fx"]["rate"]) if plan.get("fx") else None
    for pick in approval.orders:
        order = orders.get(pick.id)
        if order is None:
            raise real_orders.OrderRefused("계획에 없는 주문입니다.")
        label = f"{order['name']} {('매도' if order['side'] == 'SELL' else '매수')}"
        if order["status"] not in RETRYABLE:
            raise real_orders.OrderRefused(f"{label}: 이미 처리된 주문입니다.")
        if order["status"] == "planned" and now >= datetime.fromisoformat(plan["expires_at"]):
            raise real_orders.OrderRefused("계획을 만든 지 5분이 지났습니다. 계좌를 다시 조회해 새 계획을 만드세요.")
        if order["status"] == "waiting_cash" and now >= created + CASH_RETRY_WINDOW:
            raise real_orders.OrderRefused(f"{label}: 재시도 가능 시간(30분)이 지났습니다. 새 계획을 만드세요.")
        if order["status"] == "unknown" and now >= datetime.fromisoformat(order["submitted_at"]) + UNKNOWN_RETRY_WINDOW:
            raise real_orders.OrderRefused(f"{label}: 재전송 가능 시간이 지났습니다. 토스 앱에서 주문 여부를 확인하세요.")
        if pick.quantity > order["quantity"]:
            raise real_orders.OrderRefused(f"{label}: 계획 수량보다 많이 주문할 수 없습니다.")
        if order["status"] == "unknown" and pick.quantity != order.get("approved_quantity"):
            raise real_orders.OrderRefused(f"{label}: 응답 확인 중인 주문은 같은 수량으로만 다시 보낼 수 있습니다.")
        if not market_open(order["market"], now, us_open):
            raise real_orders.OrderRefused(
                f"{label}: " + ("국내 정규장(09:00~15:20) 중에만 주문할 수 있습니다." if order["market"] == "KR"
                                else "미국 정규장 중에만 주문할 수 있습니다."))
        price = Decimal(order["price"]) * pick.quantity
        gross += price if order["currency"] == "KRW" else price * (rate or ZERO)
    if gross > settings.max_plan_krw:
        raise real_orders.OrderRefused(f"승인한 주문 합계가 한도 {settings.max_plan_krw:,}원을 넘습니다.")


async def approve(broker, engine, plan_id, approval, now, run):
    """Re-check the plan and live account data, then send sells first and buys after."""
    settings, plans = await run(load, engine)
    order_settings, _ = await run(real_orders.load, engine)
    plan = next((p for p in plans if p["id"] == plan_id), None)
    if plan is None:
        raise real_orders.OrderRefused("리밸런싱 계획을 찾을 수 없습니다.")
    markets = {o["market"] for o in plan["orders"] if o["id"] in {p.id for p in approval.orders}}
    us_open = us_regular_open(await broker.read("/api/v1/market-calendar/US"), now) if "US" in markets else False
    check_approval(plan, approval, settings, order_settings, now, us_open)
    picks = {p.id: p.quantity for p in approval.orders}

    def claim(stored):
        # Re-check under the write lock so a double click cannot send twice.
        check_approval(stored, approval, settings, order_settings, now, us_open)
        for order in stored["orders"]:
            if order["id"] in picks:
                order.update(status="submitting", approved_quantity=picks[order["id"]],
                             submitted_at=order.get("submitted_at") or now.isoformat(), error=None)
        stored["status"] = "active"
        return stored

    plan = await run(update_plan, engine, plan_id, claim)
    chosen = sorted((o for o in plan["orders"] if o["id"] in picks), key=lambda o: o["side"] != "SELL")
    for order in chosen:
        fields = await send_one(broker, order)
        plan = await run(update_order, engine, plan_id, order["id"], fields)
    return plan


async def send_one(broker, order):
    quantity = order["approved_quantity"]
    price = Decimal(order["price"])
    current = await real_orders.quote_price(broker, order["symbol"], order["currency"])
    if not current or abs(current - price) / price > real_orders.MAX_PRICE_DRIFT:
        return dict(status="price_moved", error="계획 이후 가격이 1% 넘게 움직여 보내지 않았습니다. 새 계획을 만드세요.")
    if order["side"] == "SELL":
        sellable = await broker.read("/api/v1/sellable-quantity", account=True, params={"symbol": order["symbol"]})
        if Decimal(str(sellable["sellableQuantity"])) < quantity:
            return dict(status="refused", error="매도 가능 수량이 부족합니다.")
    else:
        power = await broker.read("/api/v1/buying-power", account=True, params={"currency": order["currency"]})
        needed = price * quantity + Decimal(order["commission"] or 0) * quantity / order["quantity"]
        if Decimal(str(power["cashBuyingPower"])) < needed:
            return dict(status="waiting_cash",
                        error="매수 가능 금액이 부족해 보내지 않았습니다. 매도 체결 후 다시 승인하세요.")
    body = {"clientOrderId": order["id"], "symbol": order["symbol"], "side": order["side"],
            "orderType": "LIMIT", "timeInForce": "DAY", "quantity": str(quantity), "price": order["price"]}
    status, order_id, error = await real_orders.submit(broker, body)
    return dict(status=status, error=error, **({"order_id": order_id} if order_id else {}))


# ---------------------------------------------------------------- fills

def fill_state(order):
    """User-facing state: 체결 / 부분체결 / 미체결 / 실패 and the pre-send states."""
    status = order.get("broker_status")
    filled = dec(order.get("filled_quantity")) or ZERO
    if status == "FILLED":
        return "체결"
    if status == "PARTIAL_FILLED":
        return "부분체결"
    if status in OPEN_STATUSES:
        return "미체결"
    if status in ("CANCELED", "REJECTED", "REPLACED"):
        return "부분체결(종료)" if filled > 0 else ("취소" if status == "CANCELED" else "실패")
    return {"planned": "승인 대기", "submitting": "전송 중", "sent": "미체결", "unknown": "응답 확인 필요",
            "waiting_cash": "현금 부족 대기", "price_moved": "가격 변동으로 미전송", "refused": "실패"}.get(
                order["status"], order["status"])


def actual_balance(plan):
    """Plan-time balance with the real fills applied (quantity, amount, commission, tax)."""
    basis = plan["basis"]
    rows = {p["symbol"]: dict(p, quantity=dec(p["quantity"]) or ZERO, price=dec(p["price"]))
            for p in basis["positions"]}
    cash = {cur: dec(basis["cash"][cur]) or ZERO for cur in ("KRW", "USD")}
    for order in plan["orders"]:
        filled = dec(order.get("filled_quantity")) or ZERO
        if filled <= 0:
            continue
        amount = dec(order.get("filled_amount"))
        if amount is None:
            amount = filled * (dec(order.get("average_price")) or Decimal(order["price"]))
        costs = (dec(order.get("filled_commission")) or ZERO) + (dec(order.get("filled_tax")) or ZERO)
        row = rows[order["symbol"]]
        if order["side"] == "SELL":
            row["quantity"] -= filled
            cash[order["currency"]] += amount - costs
        else:
            row["quantity"] += filled
            cash[order["currency"]] -= amount + costs
    rate = Decimal(plan["fx"]["rate"]) if plan.get("fx") else None
    return balance(rows.values(), cash, rate, RebalanceSettings(**plan["settings"])), rows


async def refresh(broker, engine, plan_id, run):
    """Read each sent order's state from Toss, then recompute the balance from real fills."""
    _, plans = await run(load, engine)
    plan = next((p for p in plans if p["id"] == plan_id), None)
    if plan is None:
        raise real_orders.OrderRefused("리밸런싱 계획을 찾을 수 없습니다.")
    for order in plan["orders"]:
        if not order.get("order_id"):
            continue
        detail = await broker.trade("GET", f"/api/v1/orders/{order['order_id']}")
        execution = detail.get("execution") or {}
        plan = await run(update_order, engine, plan_id, order["id"], dict(
            broker_status=detail.get("status"), filled_quantity=execution.get("filledQuantity"),
            average_price=execution.get("averageFilledPrice"), filled_amount=execution.get("filledAmount"),
            filled_commission=execution.get("commission"), filled_tax=execution.get("tax"),
            filled_at=execution.get("filledAt")))
    result, rows = actual_balance(plan)
    # Cross-check the fills against what Toss reports now.
    holdings = await broker.read("/api/v1/holdings", account=True)
    reported = {item.get("symbol"): dec(item.get("quantity")) or ZERO for item in holdings.get("items", [])}
    mismatches = [dict(symbol=s, expected=text(r["quantity"]), reported=text(reported.get(s, ZERO)))
                  for s, r in rows.items() if reported.get(s, ZERO) != r["quantity"]]
    result.update(checked_at=datetime.now(KST).isoformat(), mismatches=mismatches)
    return await run(update_plan, engine, plan_id, lambda p: {**p, "result": result})


async def cancel(broker, engine, plan_id, order_id, run):
    _, plans = await run(load, engine)
    plan = next((p for p in plans if p["id"] == plan_id), None)
    order = next((o for o in (plan or {}).get("orders", []) if o["id"] == order_id), None)
    if not order or not order.get("order_id"):
        raise real_orders.OrderRefused("토스에 접수된 주문이 아닙니다.")
    if order.get("broker_status") not in (None, *OPEN_STATUSES):
        raise real_orders.OrderRefused("이미 끝난 주문은 취소할 수 없습니다.")
    await broker.trade("POST", f"/api/v1/orders/{order['order_id']}/cancel", {})
    return await refresh(broker, engine, plan_id, run)


def view(plan):
    """Plan for the page: adds each order's user-facing state."""
    if not plan:
        return None
    return {**plan, "orders": [{**o, "state": fill_state(o)} for o in plan["orders"]]}
