"""Paper trading for rebalancing: the same plan as the real account, filled in a virtual account.

Reads quotes, FX and commission rates from Toss (read-only) and runs app.rebalance.analyze
on a virtual account kept in the database. Fills are simulated at the plan's limit price with
commission and KR sell tax. Automatic-mode limits (per run, per day, minimum cash) come from
app.rebalance_auto.select so a mandate can be rehearsed before it is given for real.

This module never sends, approves or cancels an order: it calls only `broker.read`.
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app import allocation as alloc
from app import rebalance
from app.live_watch import KST, read_setting, write_setting
from app.rebalance import SYMBOL, dec, money, pct, text
from app.rebalance_auto import select

STATE_KEY = "paper_rebalance"
TRADE_LIMIT = 500
RUN_LIMIT = 50
HISTORY_LIMIT = 1500
FULL_BAND = 0.5   # periodic review: rebalance all the way back to target
ZERO = Decimal(0)
log = logging.getLogger(__name__)


def server_enabled():
    return os.getenv("INVESTPILOT_PAPER_REBALANCE", "true").lower() == "true"


def interval_minutes():
    try:
        return min(max(int(os.getenv("INVESTPILOT_PAPER_MINUTES", "30")), 5), 240)
    except ValueError:
        return 30


class Limits(BaseModel):
    """The same limits an automatic-rebalancing mandate uses."""
    per_run_krw: int = Field(default=500_000, ge=10_000, le=20_000_000)
    daily_krw: int = Field(default=1_500_000, ge=10_000, le=50_000_000)
    min_cash_krw: int = Field(default=200_000, ge=0, le=1_000_000_000)
    min_cash_usd: float = Field(default=0, ge=0, le=10_000_000)

    @model_validator(mode="after")
    def daily_covers_run(self):
        if self.daily_krw < self.per_run_krw:
            raise ValueError("일일 한도는 1회 한도보다 작을 수 없습니다.")
        return self


class PaperStart(BaseModel):
    start_krw: int = Field(default=10_000_000, ge=100_000, le=10_000_000_000)
    start_usd: float = Field(default=0, ge=0, le=10_000_000)
    benchmark: str = "069500"
    auto: bool = False
    limits: Limits | None = None

    @field_validator("benchmark")
    @classmethod
    def valid_symbol(cls, value):
        value = value.strip().upper()
        if not SYMBOL.match(value):
            raise ValueError("비교 지수 종목 코드가 올바르지 않습니다.")
        return value


class PaperOptions(BaseModel):
    auto: bool
    limits: Limits | None = None


# ---------------------------------------------------------------- storage

def load(engine):
    with engine.db() as connection:
        return read_setting(connection, STATE_KEY, None)


def store(engine, state):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, STATE_KEY, state)
    return state


def start(engine, data, now):
    """Open (or reset) the virtual account. Old trades and history are discarded."""
    state = dict(id=uuid.uuid4().hex, started_at=now.isoformat(),
                 start=dict(KRW=str(data.start_krw), USD=str(Decimal(str(data.start_usd)))),
                 cash=dict(KRW=str(data.start_krw), USD=str(Decimal(str(data.start_usd)))),
                 holdings={}, benchmark=data.benchmark, benchmark_start=None, start_nav=None,
                 auto=data.auto, limits=data.limits.model_dump() if data.limits else None,
                 last_rebalanced_at=None, trades=[], runs=[], history=[])
    return store(engine, state)


def set_options(engine, options):
    state = load(engine)
    if state is None:
        raise rebalance.PlanError("먼저 모의투자 계좌를 시작하세요.")
    state.update(auto=options.auto, limits=options.limits.model_dump() if options.limits else None)
    return store(engine, state)


def settings_for(engine):
    """Targets the paper account follows: the saved allocation, else the rebalancing targets."""
    base, _ = rebalance.load(engine)
    allocation, _ = alloc.load(engine)
    if allocation is not None:
        return alloc.rebalance_settings(allocation, base), allocation
    return base, None


# ---------------------------------------------------------------- market (read-only)

async def read_market(broker, symbols, need_us):
    quotes = []
    wanted = sorted(symbols)
    for begin in range(0, len(wanted), 200):
        quotes += await broker.read("/api/v1/prices", params={"symbols": ",".join(wanted[begin:begin + 200])})
    fx = commissions = calendar = None
    try:
        fx = await broker.read("/api/v1/exchange-rate", params={"baseCurrency": "USD", "quoteCurrency": "KRW"})
    except Exception:  # KRW-only accounts can still be valued
        pass
    try:
        commissions = await broker.read("/api/v1/commissions", account=True)
    except Exception:
        pass
    if need_us:
        calendar = await broker.read("/api/v1/market-calendar/US")
    return dict(quotes=quotes, fx=fx, commissions=commissions, calendar=calendar)


def snapshot(state, market):
    """The virtual account in the shape app.rebalance.analyze reads from Toss."""
    quotes = {q.get("symbol"): q for q in market["quotes"]}
    items = []
    for symbol, held in state["holdings"].items():
        quote = quotes.get(symbol) or {}
        items.append(dict(symbol=symbol, name=held["name"], currency=held["currency"], quantity=held["quantity"],
                          lastPrice=quote.get("lastPrice") or held.get("last_price")))
    return dict(holdings={"items": items}, cash=dict(state["cash"]), open_orders=[],
                commissions=market["commissions"], fx=market["fx"], quotes=market["quotes"])


def nav(state, market, now):
    """(total KRW, {symbol: value KRW}, cash KRW) at current quotes, or None without needed prices."""
    quotes = {q.get("symbol"): q for q in market["quotes"]}
    fx = rebalance.exchange_rate(market["fx"], now) if market.get("fx") else None
    rate = Decimal(fx["rate"]) if fx else None
    cash = Decimal(state["cash"]["KRW"])
    if Decimal(state["cash"]["USD"]):
        if rate is None:
            return None
        cash += Decimal(state["cash"]["USD"]) * rate
    values = {}
    for symbol, held in state["holdings"].items():
        price = dec((quotes.get(symbol) or {}).get("lastPrice")) or dec(held.get("last_price"))
        if price is None:
            return None
        held["last_price"] = text(price)
        value = Decimal(held["quantity"]) * price
        if held["currency"] == "USD":
            if rate is None:
                return None
            value *= rate
        values[symbol] = value
    return cash + sum(values.values(), ZERO), values, cash


def mark(state, market, now):
    """Record today's value and the benchmark price (one point per KST day, latest wins)."""
    valued = nav(state, market, now)
    bench = dec(next((q.get("lastPrice") for q in market["quotes"] if q.get("symbol") == state["benchmark"]), None))
    if valued is None:
        return
    value, values, cash = valued
    state["weights"] = dict(at=now.isoformat(), cash_pct=pct(cash / value * 100) if value else None,
                            positions=[dict(symbol=s, current_pct=pct(v / value * 100)) for s, v in values.items()]
                            if value else [])
    if state.get("start_nav") is None:
        state["start_nav"] = money(value, "KRW")
    if state.get("benchmark_start") is None and bench is not None:
        state["benchmark_start"] = text(bench)
    day = now.astimezone(KST).date().isoformat()
    point = dict(date=day, nav=money(value, "KRW"), benchmark=text(bench) if bench is not None else None)
    history = [h for h in state["history"] if h["date"] != day] + [point]
    state["history"] = sorted(history, key=lambda h: h["date"])[-HISTORY_LIMIT:]


# ---------------------------------------------------------------- simulated fills

def spent_today(state, now, rate):
    today = now.astimezone(KST).date()
    total = ZERO
    for trade in state["trades"]:
        if datetime.fromisoformat(trade["at"]).astimezone(KST).date() == today:
            value = Decimal(trade["amount"])
            total += value if trade["currency"] == "KRW" else value * (rate or ZERO)
    return total


def fill(state, order, quantity, tax_rate, now, run_id):
    """Apply one simulated fill at the order's limit price. Returns the trade, or None if cash ran out."""
    price = Decimal(order["price"])
    currency = order["currency"]
    fee_rate = Decimal(order["commission"]) / Decimal(order["amount"]) if Decimal(order["amount"]) else ZERO
    cash = Decimal(state["cash"][currency])
    held = state["holdings"].get(order["symbol"])
    if order["side"] == "BUY":
        quantity = min(quantity, int(cash // (price * (1 + fee_rate))))
    else:
        quantity = min(quantity, int(Decimal(held["quantity"])) if held else 0)
    if quantity < 1:
        return None
    amount = price * quantity
    commission = amount * fee_rate
    tax = amount * tax_rate if order["side"] == "SELL" and order["market"] == "KR" else ZERO
    if order["side"] == "BUY":
        cash -= amount + commission
        if held is None:
            held = state["holdings"][order["symbol"]] = dict(name=order["name"], currency=currency, quantity="0",
                                                             avg_price="0", last_price=order["price"])
        old = Decimal(held["quantity"])
        held["avg_price"] = text((Decimal(held["avg_price"]) * old + amount + commission) / (old + quantity))
        held["quantity"] = text(old + quantity)
    else:
        cash += amount - commission - tax
        left = Decimal(held["quantity"]) - quantity
        if left:
            held["quantity"] = text(left)
        else:
            del state["holdings"][order["symbol"]]
    state["cash"][currency] = money(cash, currency)
    return dict(id=uuid.uuid4().hex, run_id=run_id, at=now.isoformat(), symbol=order["symbol"], name=order["name"],
                side=order["side"], market=order["market"], currency=currency, quantity=quantity,
                price=order["price"], amount=money(amount, currency), commission=money(commission, currency),
                tax=money(tax, currency), reason=order["reason"])


async def run_once(broker, engine, now, run, trigger="manual"):
    """One paper rebalance. Records what it did and why; never raises for expected refusals."""
    entry = dict(id=uuid.uuid4().hex, at=now.isoformat(), trigger=trigger, outcome="nothing", reason=None,
                 trades=[], skipped=[], review=False)
    state = await run(load, engine)
    if state is None:
        raise rebalance.PlanError("먼저 모의투자 계좌를 시작하세요.")
    settings, allocation = await run(settings_for, engine)
    if not settings.targets:
        raise rebalance.PlanError("목표 자산 배분이나 리밸런싱 목표 비중을 먼저 저장하세요.")
    review_months = allocation.review_months if allocation else 3
    if state["last_rebalanced_at"]:
        elapsed = now - datetime.fromisoformat(state["last_rebalanced_at"])
        if elapsed.days >= 30 * review_months:
            settings = settings.model_copy(update={"band_pct": FULL_BAND})
            entry["review"] = True
    symbols = set(settings.targets) | set(state["holdings"]) | {state["benchmark"]}
    need_us = any(not s.isdigit() for s in symbols)
    try:
        market = await read_market(broker, symbols, need_us)
        plan = rebalance.analyze(snapshot(state, market), settings, now)
    except rebalance.PlanError as exc:
        entry.update(outcome="skipped", reason=str(exc))
        return await run(record, engine, state, entry, None, now)
    us_open = rebalance.us_regular_open(market["calendar"], now) if market["calendar"] else False
    kr = await rebalance.kr_session_for(broker, plan["orders"], now)   # fail closed, like real orders
    names = {h.symbol: h.name for s in allocation.sleeves for h in s.symbols if h.name} if allocation else {}
    for order in plan["orders"]:
        if order["name"] == order["symbol"]:
            order["name"] = names.get(order["symbol"], order["symbol"])
    rate = Decimal(plan["fx"]["rate"]) if plan.get("fx") else None

    if state["limits"]:
        limits = state["limits"]
        mandate = dict(allowlist=[o["symbol"] for o in plan["orders"]], min_cash_krw=limits["min_cash_krw"],
                       min_cash_usd=limits["min_cash_usd"])
        budget = min(Decimal(limits["per_run_krw"]), Decimal(limits["daily_krw"]) - spent_today(state, now, rate))
        if budget <= 0:
            entry.update(outcome="skipped", reason="오늘 모의 자동 주문 일일 한도를 다 썼습니다.")
            return await run(record, engine, state, entry, market, now)
        picks, skipped = select(plan, mandate, settings, budget, now, us_open, kr)
    else:
        picks, skipped = [], []
        for order in plan["orders"]:
            if rebalance.market_open(order["market"], now, us_open, kr):
                picks.append((order, order["quantity"]))
            else:
                skipped.append((order, rebalance.closed_reason(order["market"], kr)))
    tax_rate = Decimal(str(settings.kr_sell_tax_pct)) / 100
    for order, quantity in picks:
        trade = fill(state, order, quantity, tax_rate, now, entry["id"])
        if trade:
            entry["trades"].append(trade)
        else:
            skipped.append((order, "모의 계좌 현금이나 보유 수량이 부족함"))
    entry["skipped"] = [dict(symbol=o["symbol"], name=o["name"], side=o["side"], reason=r) for o, r in skipped]
    # The plan-size warning is about choosing what to approve; paper fills need no approval.
    entry["warnings"] = [w for w in plan["warnings"] if "한도 안으로 골라서" not in w]
    if entry["trades"]:
        entry["outcome"] = "filled"
        state["last_rebalanced_at"] = now.isoformat()
    elif skipped:
        entry.update(outcome="skipped", reason=skipped[0][1] if len({r for _, r in skipped}) == 1 else "조건에 맞는 주문이 없습니다.")
    else:
        entry["reason"] = "목표 범위 안이라 주문할 것이 없습니다."
    return await run(record, engine, state, entry, market, now)


def record(engine, state, entry, market, now):
    """Save the run's trades, its log entry and today's value in one write."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = read_setting(connection, STATE_KEY, None)
        if current is None or current["id"] != state["id"]:
            return entry  # the account was reset meanwhile: drop this run
        if market is not None:
            mark(state, market, now)
        state["trades"] = (entry["trades"][::-1] + state["trades"])[:TRADE_LIMIT]
        summary = {k: v for k, v in entry.items() if k != "trades"}
        summary["trades"] = [dict(symbol=t["symbol"], name=t["name"], side=t["side"], quantity=t["quantity"],
                                  price=t["price"]) for t in entry["trades"]]
        state["runs"] = ([summary] + state["runs"])[:RUN_LIMIT]
        write_setting(connection, STATE_KEY, state)
    return summary


async def refresh_value(broker, engine, now, run):
    """Mark the virtual account to market without trading."""
    state = await run(load, engine)
    if state is None:
        raise rebalance.PlanError("먼저 모의투자 계좌를 시작하세요.")
    symbols = set(state["holdings"]) | {state["benchmark"]}
    market = await read_market(broker, symbols, False)

    def write(engine):
        with engine.db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = read_setting(connection, STATE_KEY, None)
            if current is None or current["id"] != state["id"]:
                return current
            mark(current, market, now)
            write_setting(connection, STATE_KEY, current)
            return current
    return await run(write, engine)


# ---------------------------------------------------------------- performance

def performance(state):
    """Return, benchmark return and maximum drawdown from the daily history."""
    history = state.get("history") or []
    if not history or not state.get("start_nav"):
        return None
    start = Decimal(state["start_nav"])
    navs = [Decimal(h["nav"]) for h in history]
    peak, worst = start, ZERO
    for value in navs:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1 if peak else ZERO)
    latest = navs[-1]
    bench_return = None
    bench_start = dec(state.get("benchmark_start"))
    bench_last = dec(next((h["benchmark"] for h in reversed(history) if h.get("benchmark")), None))
    if bench_start and bench_last:
        bench_return = bench_last / bench_start - 1
    total_return = latest / start - 1 if start else ZERO
    cost = sum((Decimal(t["commission"]) + Decimal(t["tax"]) for t in state["trades"] if t["currency"] == "KRW"), ZERO)
    return dict(nav=money(latest, "KRW"), start_nav=state["start_nav"], return_pct=pct(total_return * 100),
                benchmark_return_pct=pct(bench_return * 100) if bench_return is not None else None,
                excess_pct=pct((total_return - bench_return) * 100) if bench_return is not None else None,
                max_drawdown_pct=pct(worst * 100), days=len(history), trades=len(state["trades"]),
                cost_krw=money(cost, "KRW"))


def view(state, allocation=None, now=None):
    if state is None:
        return None
    out = {k: v for k, v in state.items() if k not in ("trades", "runs")}
    out["trades"] = state["trades"][:50]
    out["runs"] = state["runs"][:10]
    out["performance"] = performance(state)
    weights = state.get("weights")
    if allocation is not None and weights and weights.get("cash_pct") is not None:
        out["drift"] = alloc.drift(allocation, weights["positions"], weights["cash_pct"],
                                   state["last_rebalanced_at"], now or datetime.now(KST))
    return out


# ---------------------------------------------------------------- background loop

class PaperRebalancer:
    """Runs the owner's paper account on a schedule while its auto option is on."""

    def __init__(self, accounts, engine_for, set_user):
        self.accounts, self.engine_for, self.set_user = accounts, engine_for, set_user

    async def loop(self):
        while True:
            await asyncio.sleep(interval_minutes() * 60)
            if not server_enabled():
                continue
            try:
                engine = await asyncio.to_thread(self.engine_for, "owner")
                state = await asyncio.to_thread(load, engine)
                if not state or not state.get("auto"):
                    continue
                account = self.accounts.get("owner")
                with self.set_user("owner"):
                    await run_once(account["broker"], engine, datetime.now(KST), asyncio.to_thread, trigger="schedule")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("paper rebalance loop error: %s", type(exc).__name__)
