"""Rebalance a real Toss account toward target weights, with approval for every send.

Flow: read the account (holdings, cash per currency, open orders, commission rates, FX)
-> compare current and target weights -> preview orders with costs and the result
-> send only the orders a person approved -> read fills and recompute the balance.

Building a plan never sends anything. Orders go out only through `approve`, and only
while the server switch (INVESTPILOT_REAL_ORDERS) and the account's real-order switch
from app.real_orders are both on. Research, AI lab and paper engines must not import it.
"""

import asyncio
import hashlib
import logging
import re
import uuid
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from pydantic import BaseModel, Field, field_validator, model_validator

from app import krx_calendar, real_orders, strategies
from app.stock_label import stock_label
from app.live_watch import KST, read_setting, write_setting
from app.portfolio import exchange_rate

SETTINGS_KEY = "rebalance_settings"
PROTECTED_KEY = "rebalance_protected"
NAMES_KEY = "rebalance_names"
NAME_LIMIT = 1000
PLANS_KEY = "rebalance_plans"
PLAN_LIMIT = 20
PLAN_TTL = timedelta(minutes=5)
CASH_RETRY_WINDOW = timedelta(minutes=30)
UNKNOWN_RETRY_WINDOW = timedelta(minutes=9)
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
OPEN_STATUSES = real_orders.OPEN_STATUSES
RETRYABLE = {"planned", "unknown", "waiting_cash"}
# Sent with no answer, or claimed and never finished: the order may exist at Toss.
UNRESOLVED = {"unknown", "submitting"}
# Never reached Toss as an order (or Toss refused it): the account did not change.
NOT_SENT = {"planned", "price_moved", "stale_quote", "waiting_cash", "refused", "not_sent_confirmed", "skipped",
            "held", "protected", "stopped"}
STALE_SECONDS = 60
RECONCILE_AFTER = timedelta(minutes=10)
ZERO = Decimal(0)
log = logging.getLogger(__name__)


class RebalanceSettings(BaseModel):
    """Target weight (%) per symbol. Whatever is left up to 100% is the cash target."""
    targets: dict[str, float] = Field(default_factory=dict)
    band_pct: float = Field(default=2.0, ge=0, le=20)
    max_plan_krw: int = Field(default=3_000_000, ge=10_000, le=50_000_000)
    kr_sell_tax_pct: float = Field(default=0.20, ge=0, le=1)
    # Leave holdings that are not in `targets` as they are (a strategy runs on part of the account).
    keep_untargeted: bool = False
    # Protected symbols are never bought or sold by any plan (manual, automatic or strategy-linked).
    # Stored on their own (PROTECTED_KEY) so that writers of the targets cannot drop them.
    protected: list[str] = Field(default_factory=list)

    @field_validator("protected")
    @classmethod
    def valid_protected(cls, value):
        return clean_symbols(value)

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


def clean_symbols(value):
    cleaned = sorted({symbol.strip().upper() for symbol in value})
    if len(cleaned) > 50:
        raise ValueError("보호 종목은 50개까지입니다.")
    for symbol in cleaned:
        if not SYMBOL.match(symbol):
            raise ValueError(f"종목 코드가 올바르지 않습니다: {symbol[:12]}")
    return cleaned


class ProtectedInput(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("symbols")
    @classmethod
    def valid(cls, value):
        return clean_symbols(value)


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
        settings = read_setting(connection, SETTINGS_KEY, None) or {}
        settings = RebalanceSettings(**{**settings, "protected": read_setting(connection, PROTECTED_KEY, [])})
        return settings, read_setting(connection, PLANS_KEY, [])


def save_settings(engine, settings):
    """Save targets and limits. Protected symbols are kept as they are (see save_protected)."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, SETTINGS_KEY, settings.model_dump(exclude={"protected"}))
        protected = read_setting(connection, PROTECTED_KEY, [])
    return {**settings.model_dump(), "protected": protected}


# ---------------------------------------------------------------- display names

def known_names(engine):
    with engine.db() as connection:
        return read_setting(connection, NAMES_KEY, {})


def remember_names(engine, mapping):
    """Keep symbol -> display name (from holdings, strategy signals or Toss stock info)."""
    fresh = {s: n.strip() for s, n in (mapping or {}).items() if s and isinstance(n, str) and n.strip() and n.strip() != s}
    if not fresh:
        return
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        names = read_setting(connection, NAMES_KEY, {})
        if all(names.get(s) == n for s, n in fresh.items()):
            return
        names = {**{s: n for s, n in names.items() if s not in fresh}, **fresh}
        write_setting(connection, NAMES_KEY, dict(list(names.items())[-NAME_LIMIT:]))


async def names_for(broker, engine, symbols, run):
    """Names for `symbols`; unknown ones are looked up in Toss stock info (read-only, best effort)."""
    names = await run(known_names, engine)
    missing = sorted({s for s in symbols if s and s not in names})
    found = {}
    try:
        async with asyncio.timeout(5):
            for start in range(0, len(missing), 200):
                rows = await broker.read("/api/v1/stocks", params={"symbols": ",".join(missing[start:start + 200])})
                found.update({r.get("symbol"): r.get("name") for r in rows or [] if isinstance(r, dict)})
    except Exception as exc:  # names are cosmetic: show the code instead
        log.info("stock names lookup failed: %s", type(exc).__name__)
    if found:
        await run(remember_names, engine, found)
        names = {**names, **{s: n for s, n in found.items() if isinstance(n, str) and n}}
    return {s: names[s] for s in symbols if s in names}


async def held_symbols(broker, engine, run):
    """The account's holdings as (symbol, name), for choosing protected symbols. Read-only."""
    items = (await broker.read("/api/v1/holdings", account=True)).get("items", [])
    held = [dict(symbol=i.get("symbol"), name=i.get("name") or i.get("symbol")) for i in items if i.get("symbol")]
    await run(remember_names, engine, {h["symbol"]: h["name"] for h in held})
    return held


def save_protected(engine, data):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, PROTECTED_KEY, data.symbols)
    return data.symbols


def store_plan(engine, plan):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        plans = [plan, *read_setting(connection, PLANS_KEY, [])]
        # Never drop a plan whose order outcome is still unknown: it is what keeps new orders stopped.
        kept = plans[:PLAN_LIMIT] + [p for p in plans[PLAN_LIMIT:]
                                     if any(o["status"] in UNRESOLVED for o in p.get("orders", []))]
        write_setting(connection, PLANS_KEY, kept)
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


# ---------------------------------------------------------------- account binding

def account_key(broker):
    """Stable, non-reversible tag of the Toss account a plan was built for."""
    account = str(getattr(broker, "account", "") or "")
    if not account:
        raise PlanError("토스 계좌(accountSeq)가 설정되지 않았습니다.")
    return hashlib.sha256(("investpilot-account:" + account).encode()).hexdigest()[:20]


def same_account(plan, broker):
    if plan.get("account_key") != account_key(broker):
        raise real_orders.OrderRefused("이 계획을 만든 토스 계좌와 지금 연결된 계좌가 다릅니다. 새 계획을 만드세요.")


def unresolved_orders(plans, account=None):
    """Orders whose outcome at Toss is unknown, newest plan first."""
    return [(plan, order) for plan in plans for order in plan.get("orders", [])
            if order["status"] in UNRESOLVED and (account is None or plan.get("account_key") == account)]


def quote_fresh(quote, now):
    """True when a /prices row carries a timestamp no older than STALE_SECONDS."""
    try:
        stamp = datetime.fromisoformat(str(quote["timestamp"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return False
    if not stamp.tzinfo:
        return False
    age = (now - stamp).total_seconds()
    return -5 <= age <= STALE_SECONDS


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


def market_open(market, now, us_open, kr=None):
    """KR needs a confirmed KRX session (app.krx_calendar.Session); without one it counts as closed."""
    return bool(kr and kr.open) if market == "KR" else bool(us_open)


def closed_reason(market, kr=None):
    if market == "KR":
        return (kr or krx_calendar.CLOSED).reason
    return "미국 정규장 중에만 주문할 수 있습니다."


async def read_open_orders(broker):
    """Toss orders still waiting. Orders that report a finished status are dropped in case the
    status filter is not applied; an order without a status counts as open (fail safe)."""
    orders = (await broker.read("/api/v1/orders", account=True, params={"status": "OPEN"}))["orders"]
    return [o for o in orders if o.get("status") in (None, *real_orders.OPEN_STATUSES)]


def describe_open_orders(orders, names=None, limit=5):
    """'TIGER 미국S&P500 매수 3주 (PENDING), …' for halt messages."""
    names = names or {}
    side = {"BUY": "매수", "SELL": "매도"}
    parts = [f"{stock_label(names.get(o.get('symbol')) or o.get('name') or o.get('stockName'), o.get('symbol'))} "
             f"{side.get(o.get('side'), o.get('side') or '')} {o.get('quantity') or '?'}주"
             f"{' (' + o['status'] + ')' if o.get('status') else ''}" for o in orders[:limit]]
    more = f" 외 {len(orders) - limit}건" if len(orders) > limit else ""
    return ", ".join(parts) + more


async def kr_session_for(broker, orders, now):
    """Read the KRX session only when a domestic order is involved."""
    if any(o["market"] == "KR" for o in orders):
        return await krx_calendar.kr_session(broker, now)
    return None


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
    for symbol, row in rows.items():
        quote = quotes.get(symbol) or {}
        if quote.get("currency") == row["currency"] and dec(quote.get("lastPrice")):
            row["price"] = dec(quote.get("lastPrice"))
    for symbol in settings.targets:
        if symbol not in rows and settings.targets[symbol]:   # a 0% target with nothing held needs no row
            quote = quotes.get(symbol) or {}
            rows[symbol] = dict(symbol=symbol, name=(raw.get("names") or {}).get(symbol) or strategies.NAMES.get(symbol, symbol),
                                currency=quote.get("currency"),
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
        guarded = row["symbol"] in settings.protected
        kept = guarded or (settings.keep_untargeted and row["symbol"] not in settings.targets)
        target = current if kept else Decimal(str(settings.targets.get(row["symbol"], 0)))
        diff = current - target
        if guarded:
            action, reason = "유지", "보호 종목이라 사거나 팔지 않습니다."
        elif kept:
            action, reason = "유지", "목표에 없는 보유 종목이라 그대로 둡니다(전략 밖 보유)."
        elif abs(diff) <= band:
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
            elif not quote_fresh(quotes.get(row["symbol"]) or {}, now):
                note = f"시세 시각이 없거나 {STALE_SECONDS}초보다 오래되어 이번 계획에서 제외했습니다."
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
        cash_target_pct=pct(100 - sum((Decimal(str(v)) for k, v in settings.targets.items()
                                       if k not in settings.protected), ZERO)
                            - sum((Decimal(p["current_pct"]) for p in positions
                                   if p["symbol"] in settings.protected
                                   or (settings.keep_untargeted and p["symbol"] not in settings.targets)), ZERO)),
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
                        target_pct=None if r["symbol"] in settings.protected
                        else settings.targets.get(r["symbol"], None if settings.keep_untargeted else 0.0))
                   for r in rows],
    )


async def read_account(broker, symbols):
    """Everything a plan needs, read-only. `symbols` are target symbols that may not be held."""
    holdings = await broker.read("/api/v1/holdings", account=True)
    cash = {}
    for currency in ("KRW", "USD"):
        cash[currency] = (await broker.read("/api/v1/buying-power", account=True,
                                            params={"currency": currency}))["cashBuyingPower"]
    open_orders = await read_open_orders(broker)
    commissions = await broker.read("/api/v1/commissions", account=True)
    fx = await broker.read("/api/v1/exchange-rate", params={"baseCurrency": "USD", "quoteCurrency": "KRW"})
    # Fresh quotes (with their timestamps) for every symbol, held or targeted.
    wanted = sorted({item.get("symbol") for item in holdings.get("items", [])} | set(symbols))
    quotes = []
    for start in range(0, len(wanted), 200):
        quotes += await broker.read("/api/v1/prices", params={"symbols": ",".join(wanted[start:start + 200])})
    return dict(holdings=holdings, cash=cash, open_orders=open_orders, commissions=commissions, fx=fx, quotes=quotes)


async def create_plan(broker, engine, now, run, source="manual"):
    key = account_key(broker)
    settings, _ = await run(load, engine)
    raw = await read_account(broker, [s for s, p in settings.targets.items() if p])
    raw["names"] = await run(known_names, engine)
    plan = analyze(raw, settings, now)
    await run(remember_names, engine, {p["symbol"]: p["name"] for p in plan["positions"]})
    plan.update(id=uuid.uuid4().hex, created_at=now.isoformat(), expires_at=(now + PLAN_TTL).isoformat(),
                status="preview", settings=settings.model_dump(), account_key=key, source=source)
    # Keep the plan-time balance so fills can be applied to it later.
    plan["basis"] = dict(
        cash={cur: plan["cash"][cur] for cur in ("KRW", "USD")},
        positions=[dict(symbol=p["symbol"], name=p["name"], currency=p["currency"],
                        quantity=p["quantity"], price=p["price"]) for p in plan["positions"]],
    )
    return await run(store_plan, engine, plan)


# ---------------------------------------------------------------- approval

def check_approval(plan, approval, settings, order_settings, now, us_open, plans=(), kr=None):
    if not real_orders.server_enabled():
        raise real_orders.OrderRefused("서버에서 실주문이 꺼져 있습니다.")
    if not order_settings["enabled"]:
        raise real_orders.OrderRefused("실시간 판단 화면의 실주문 설정에서 승인 모드를 먼저 켜세요.")
    if not approval.confirm:
        raise real_orders.OrderRefused("주문 내용을 확인하고 승인하세요.")
    orders = {o["id"]: o for o in plan["orders"]}
    if len({p.id for p in approval.orders}) != len(approval.orders):
        raise real_orders.OrderRefused("같은 주문을 두 번 고를 수 없습니다.")
    picked = {p.id for p in approval.orders}
    pending = [o for _, o in unresolved_orders(plans, plan.get("account_key")) if o["id"] not in picked]
    if pending:
        raise real_orders.OrderRefused(
            f"결과를 모르는 주문({pending[0]['name']})이 있어 새 주문을 멈췄습니다. 주문 내역 확인(대사)을 먼저 하세요.")
    # Protected symbols use the latest list, not the one the plan was built with.
    guarded = [orders[p.id] for p in approval.orders if p.id in orders and orders[p.id]["symbol"] in settings.protected]
    if guarded:
        names = ", ".join(dict.fromkeys(o["name"] for o in guarded))
        raise real_orders.OrderRefused(
            f"보호 종목({names})이 들어 있는 계획이라 승인하지 않았습니다. 새 계획을 만드세요.")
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
        if not market_open(order["market"], now, us_open, kr):
            raise real_orders.OrderRefused(f"{label}: {closed_reason(order['market'], kr)}")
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
    same_account(plan, broker)
    markets = {o["market"] for o in plan["orders"] if o["id"] in {p.id for p in approval.orders}}
    us_open = us_regular_open(await broker.read("/api/v1/market-calendar/US"), now) if "US" in markets else False
    kr = await krx_calendar.kr_session(broker, now) if "KR" in markets else None
    check_approval(plan, approval, settings, order_settings, now, us_open, plans, kr)
    return await execute(broker, engine, plan_id, approval, settings, order_settings, now, us_open, run, kr)


async def still_allowed(broker, engine, plan, order, run):
    """Checked right before each order is sent: (status, reason) to hold it back, or None.

    The real-order switches, the connected account and the protected list are read again, so a
    change made after approval (or during an automatic run) applies to the orders not yet sent."""
    order_settings, _ = await run(real_orders.load, engine)
    if not real_orders.server_enabled() or not order_settings["enabled"]:
        return "stopped", "실주문이 꺼져 남은 주문을 보내지 않았습니다."
    if plan.get("account_key") != account_key(broker):
        return "stopped", "연결된 토스 계좌가 바뀌어 남은 주문을 보내지 않았습니다."
    settings, _ = await run(load, engine)
    if order["symbol"] in settings.protected:
        return "protected", "보호 종목으로 지정되어 보내지 않았습니다. 새 계획을 만드세요."
    return None


async def execute(broker, engine, plan_id, approval, settings, order_settings, now, us_open, run, kr=None,
                  guard=None):
    """Claim the picked orders under the write lock, then send sells first and buys after.

    Right before each send the latest state is checked (`still_allowed`, then `guard(order)` for
    automatic runs). A "stopped" answer holds back this and every later order of the run; a
    "protected" answer holds back only that order."""
    picks = {p.id: p.quantity for p in approval.orders}

    def claim(stored):
        # Re-check under the write lock so a double click (or a parallel auto run) cannot send twice.
        latest_settings, latest = load(engine)
        check_approval(stored, approval, latest_settings, order_settings, now, us_open, latest, kr)
        for order in stored["orders"]:
            if order["id"] in picks:
                order.update(status="submitting", approved_quantity=picks[order["id"]],
                             submitted_at=order.get("submitted_at") or now.isoformat(), error=None)
        stored["status"] = "active"
        return stored

    plan = await run(update_plan, engine, plan_id, claim)
    chosen = sorted((o for o in plan["orders"] if o["id"] in picks), key=lambda o: o["side"] != "SELL")
    uncertain = False
    stopped = None

    async def check(order):
        return await still_allowed(broker, engine, plan, order, run) or (guard and await guard(order))

    for order in chosen:
        if uncertain:
            # Never stack new orders on top of one whose outcome is unknown.
            fields = dict(status="held", error="앞 주문의 결과를 몰라 보내지 않았습니다. 대사 후 새 계획으로 다시 하세요.")
        elif stopped:
            fields = dict(status="stopped", error=stopped)
        else:
            fields = await send_one(broker, order, now, check)
            uncertain = fields["status"] in UNRESOLVED
            if fields["status"] == "stopped":
                stopped = fields["error"]
        plan = await run(update_order, engine, plan_id, order["id"], fields)
    return plan


async def send_one(broker, order, now=None, check=None):
    quantity = order["approved_quantity"]
    price = Decimal(order["price"])
    quotes = await broker.read("/api/v1/prices", params={"symbols": order["symbol"]})
    quote = next((q for q in quotes or [] if q.get("symbol") == order["symbol"]
                  and q.get("currency") == order["currency"]), None)
    if not quote or not quote_fresh(quote, datetime.now(KST) if now is None else now):
        return dict(status="stale_quote", error=f"시세 시각이 없거나 {STALE_SECONDS}초보다 오래되어 보내지 않았습니다.")
    current = dec(quote.get("lastPrice"))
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
    if check and (blocked := await check(order)):
        return dict(status=blocked[0], error=blocked[1])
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
    return {"planned": "승인 대기", "submitting": "결과 불명 (대사 필요)", "sent": "미체결",
            "unknown": "결과 불명 (대사 필요)", "waiting_cash": "전송 전 중단: 현금 부족",
            "price_moved": "전송 전 중단: 가격 변동", "stale_quote": "전송 전 중단: 오래된 시세",
            "refused": "실패 (주문 안 됨)", "not_sent_confirmed": "전송 안 됨 확인", "checked": "토스 앱에서 확인함",
            "skipped": "자동 실행에서 제외", "held": "전송 전 중단: 앞 주문 결과 불명",
            "protected": "전송 전 중단: 보호 종목", "stopped": "전송 전 중단: 주문 조건 변경"}.get(order["status"], order["status"])


def sent_state(order):
    """not_sent: account unchanged · sent: Toss has the order · uncertain: must reconcile first."""
    if order["status"] in UNRESOLVED:
        return "uncertain"
    if order.get("order_id") or order["status"] in ("sent", "checked"):
        return "sent"
    return "not_sent"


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
    same_account(plan, broker)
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
    same_account(plan, broker)
    if order.get("broker_status") not in (None, *OPEN_STATUSES):
        raise real_orders.OrderRefused("이미 끝난 주문은 취소할 수 없습니다.")
    await broker.trade("POST", f"/api/v1/orders/{order['order_id']}/cancel", {})
    return await refresh(broker, engine, plan_id, run)


def view(plan):
    """Plan for the page: adds each order's user-facing state."""
    if not plan:
        return None
    return {**plan, "orders": [{**o, "state": fill_state(o), "sent_state": sent_state(o)} for o in plan["orders"]]}


# ---------------------------------------------------------------- reconciliation

class Resolution(BaseModel):
    outcome: str = Field(pattern=r"^(not_sent|checked)$")


async def order_history(broker, now):
    """Today's (KST) open and closed orders at Toss. The list carries no clientOrderId."""
    today = now.astimezone(KST).date().isoformat()
    orders = list((await broker.read("/api/v1/orders", account=True, params={"status": "OPEN"}))["orders"])
    cursor = None
    for _ in range(5):
        params = {"status": "CLOSED", "from": today, "to": today, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = await broker.read("/api/v1/orders", account=True, params=params)
        orders += page["orders"]
        cursor = page.get("nextCursor")
        if not page.get("hasNext") or not cursor:
            break
    return orders


def match_order(order, history, taken):
    """Toss orders that look like ours: same symbol, side, quantity and price, placed after we sent it."""
    sent_at = datetime.fromisoformat(order["submitted_at"]) - timedelta(seconds=60)
    quantity, price = Decimal(order.get("approved_quantity") or order["quantity"]), Decimal(order["price"])
    found = []
    for row in history:
        try:
            ordered = datetime.fromisoformat(str(row["orderedAt"]).replace("Z", "+00:00"))
            same = (row["symbol"] == order["symbol"] and row["side"] == order["side"]
                    and dec(row["quantity"]) == quantity and dec(row.get("price")) == price)
        except (KeyError, TypeError, ValueError):
            continue
        if same and ordered >= sent_at and row["orderId"] not in taken:
            found.append(row)
    return found


async def reconcile(broker, engine, now, run):
    """Settle every order whose outcome is unknown, using Toss order history and holdings.

    One match -> linked to that Toss order. No match, 10+ minutes after sending (past the
    idempotency window) and holdings unchanged -> confirmed not sent. Anything else stays
    unresolved, which keeps new orders stopped until a person checks the Toss app.
    Returns a summary list."""
    key = account_key(broker)
    _, plans = await run(load, engine)
    pending = unresolved_orders(plans, key)
    if not pending:
        return []
    history = await order_history(broker, now)
    holdings = await broker.read("/api/v1/holdings", account=True)
    held = {item.get("symbol"): dec(item.get("quantity")) or ZERO for item in holdings.get("items", [])}
    taken = {o.get("order_id") for p in plans for o in p.get("orders", []) if o.get("order_id")}
    summary = []
    for plan, order in pending:
        found = match_order(order, history, taken)
        label = f"{order['name']} {'매도' if order['side'] == 'SELL' else '매수'}"
        if len(found) == 1:
            row = found[0]
            taken.add(row["orderId"])
            execution = row.get("execution") or {}
            fields = dict(status="sent", order_id=row["orderId"], broker_status=row.get("status"),
                          filled_quantity=execution.get("filledQuantity"),
                          average_price=execution.get("averageFilledPrice"),
                          filled_amount=execution.get("filledAmount"),
                          filled_commission=execution.get("commission"), filled_tax=execution.get("tax"),
                          error=None, reconciled_at=now.isoformat())
            summary.append(f"{label}: 토스 주문 내역에서 찾아 연결했습니다.")
        elif not found and now - datetime.fromisoformat(order["submitted_at"]) >= RECONCILE_AFTER:
            _, rows = actual_balance(plan)
            expected = rows.get(order["symbol"], {}).get("quantity", ZERO)
            if held.get(order["symbol"], ZERO) == expected:
                fields = dict(status="not_sent_confirmed", error=None, reconciled_at=now.isoformat())
                summary.append(f"{label}: 주문 내역에 없고 보유 수량도 그대로라 전송 안 됨으로 확인했습니다.")
            else:
                fields = dict(error="주문 내역에는 없지만 보유 수량이 예상과 다릅니다. 토스 앱에서 확인한 뒤 직접 확인 처리하세요.")
                summary.append(f"{label}: 판단 보류 (보유 수량 불일치)")
        elif not found:
            fields = dict(error="아직 주문 내역에 없습니다. 전송 10분 뒤 다시 확인합니다.")
            summary.append(f"{label}: 판단 보류 (전송 후 10분 전)")
        else:
            fields = dict(error="비슷한 주문이 여러 건이라 자동으로 판단하지 않았습니다. 토스 앱에서 확인하세요.")
            summary.append(f"{label}: 판단 보류 (후보 {len(found)}건)")
        await run(update_order, engine, plan["id"], order["id"], fields)
    return summary


def resolve(engine, plan_id, order_id, resolution, now):
    """A person checked the Toss app: not_sent (no such order) or checked (handled there)."""
    def change(plan):
        for order in plan["orders"]:
            if order["id"] == order_id:
                if order["status"] not in UNRESOLVED:
                    raise real_orders.OrderRefused("결과를 모르는 주문만 확인 처리할 수 있습니다.")
                order.update(status="not_sent_confirmed" if resolution.outcome == "not_sent" else "checked",
                             error=None, reconciled_at=now.isoformat(), resolved_by="user")
        return plan
    return update_plan(engine, plan_id, change)
