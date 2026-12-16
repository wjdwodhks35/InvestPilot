"""Paper accounts for the backtested strategies, rebalanced monthly side by side.

Each strategy has its own virtual account (same shape as app.paper_rebalance). Once a month, on
a KRX session, signals are computed from the previous close (app.strategies with Naver data)
and each account is moved to its target weights with simulated fills at Toss quotes.
Performance is tracked against KOSPI and TIGER S&P500 (360750).

Like app.paper_rebalance this only reads from Toss (`broker.read`) and never sends orders.
"""

import asyncio
import logging
import uuid
from datetime import datetime
from decimal import Decimal

import httpx
from pydantic import BaseModel, Field

from app import paper_rebalance as paper
from app import krx_calendar, rebalance, strategies, strategy_data
from app.live_watch import KST, read_setting, write_setting
from app.rebalance import RebalanceSettings, dec, pct, text

STATE_KEY = "strategy_paper"
FULL_BAND = 0.5
ZERO = Decimal(0)
log = logging.getLogger(__name__)
JOBS = {}   # user -> {"running", "message", "error", "started_at"}


def make_naver(client):  # replaced in tests
    return strategy_data.Naver(client)


class StrategyStart(BaseModel):
    start_krw: int = Field(default=10_000_000, ge=1_000_000, le=10_000_000_000)
    auto: bool = True


class StrategyOptions(BaseModel):
    auto: bool


# ---------------------------------------------------------------- storage

def load(engine):
    with engine.db() as connection:
        state = read_setting(connection, STATE_KEY, None)
    if state is not None:   # a strategy added after the start gets its own fresh account
        for key in strategies.STRATEGIES:
            if key not in state["accounts"]:
                state["accounts"][key] = new_account(state["start_krw"], datetime.now(KST))
    return state


def store(engine, state, expect_id=None):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if expect_id is not None:
            current = read_setting(connection, STATE_KEY, None)
            if current is None or current["id"] != expect_id:
                return current  # reset meanwhile: drop this result
        write_setting(connection, STATE_KEY, state)
    return state


def new_account(start_krw, now):
    return dict(id=uuid.uuid4().hex, started_at=now.isoformat(), start=dict(KRW=str(start_krw), USD="0"),
                cash=dict(KRW=str(start_krw), USD="0"), holdings={}, benchmark=strategies.SP500,
                benchmark_start=None, start_nav=None, kospi_start=None, auto=False, limits=None,
                last_rebalanced_at=None, month_done=None, trades=[], runs=[], history=[])


def new_crash():
    return dict(escaped=False, since=None, reason=None, checked=None, numbers={}, error=None, events=[],
                pending=False)


def start(engine, data, now):
    state = dict(id=uuid.uuid4().hex, started_at=now.isoformat(), start_krw=data.start_krw, auto=data.auto,
                 signal=None, accounts={key: new_account(data.start_krw, now) for key in strategies.STRATEGIES})
    state["accounts"][strategies.CRASH_STRATEGY]["crash"] = new_crash()
    return store(engine, state)


def set_options(engine, options):
    state = load(engine)
    if state is None:
        raise rebalance.PlanError("먼저 전략 모의투자를 시작하세요.")
    state["auto"] = options.auto
    return store(engine, state)


# ---------------------------------------------------------------- signals

async def compute_signal(now, progress=lambda message: None, need_value=True):
    """Target weights for every strategy from the previous close. Network: Naver only."""
    today = now.astimezone(KST).date()
    before = today.strftime("%Y%m%d")
    async with httpx.AsyncClient() as client:
        naver = make_naver(client)
        progress("섹터 ETF 가격 이력을 받는 중")
        history, names = await strategy_data.etf_history(naver, before)
        picks, value_error = [], "가치+퀄리티 데이터를 받지 않았습니다."
        if need_value:
            progress("가치+퀄리티 종목 데이터를 받는 중")
            try:
                picks = strategies.value_quality(await strategy_data.value_rows(naver, before, progress), today)
                value_error = None if picks else "조건에 맞는 가치+퀄리티 종목이 없습니다."
            except (strategy_data.DataError, httpx.HTTPError) as exc:
                value_error = str(exc) if isinstance(exc, strategy_data.DataError) else "종목 데이터를 받지 못했습니다."
    weights, info, errors = {}, {}, {}
    for key, build in (("balanced_sp500", lambda: strategies.balanced_sp500(history)),
                       ("balanced", lambda: strategies.balanced(history)),
                       ("sector_value", lambda: strategies.sector_value(history, picks))):
        if key == "sector_value" and value_error:
            errors[key] = value_error
            continue
        try:
            weights[key], info[key] = build()
        except ValueError as exc:
            errors[key] = str(exc)
    for key, fixed in strategies.FIXED.items():
        weights[key], info[key] = dict(fixed), {"fixed": True}
    for pick in picks:
        names[pick["code"]] = pick["name"]
    names = {**strategies.NAMES, **names}
    kospi = history.get("KOSPI") or []
    return dict(month=today.strftime("%Y-%m"), date=today.isoformat(), computed_at=now.isoformat(),
                weights={k: {s: round(w, 6) for s, w in v.items()} for k, v in weights.items()},
                info=info, errors=errors, names=names, kospi=kospi[-1] if kospi else None)


# ---------------------------------------------------------------- crash rule

async def kospi_closes(now):
    """KOSPI closes up to the previous session (Naver)."""
    before = now.astimezone(KST).strftime("%Y%m%d")
    async with httpx.AsyncClient() as client:
        _, bars = await make_naver(client).candles("KOSPI", 40, before)
    return strategies.closes(bars)


async def check_crash(crash, now):
    """Daily crash-rule check on one crash record. Returns True when it switched (sets pending)."""
    today = now.astimezone(KST).date().isoformat()
    if crash["checked"] == today:
        return False
    try:
        closes = await kospi_closes(now)
    except (httpx.HTTPError, ValueError, KeyError):
        crash["error"] = "코스피 가격을 받지 못해 오늘 급락 점검을 못 했습니다."
        return False
    escaped, reason, numbers = strategies.crash_check(closes, crash["escaped"])
    crash.update(checked=today, numbers=numbers, error=None)
    if escaped == crash["escaped"]:
        return False
    # pending: the switch still has to be traded (cleared by a rebalance inside market hours)
    crash.update(escaped=escaped, since=now.isoformat(), reason=reason, pending=True)
    crash["events"] = ([dict(at=now.isoformat(), escaped=escaped, reason=reason)] + crash["events"])[:20]
    return True


async def update_crash(state, now):
    """Daily check of the crash rule for the balanced + S&P500 account. Returns True when it switched."""
    account = state["accounts"][strategies.CRASH_STRATEGY]
    return await check_crash(account.setdefault("crash", new_crash()), now)


def add_fixed(signal):
    """A signal stored before a fixed-weight strategy existed still covers it."""
    for key, fixed in strategies.FIXED.items():
        signal["weights"].setdefault(key, dict(fixed))
        signal["info"].setdefault(key, {"fixed": True})
    for symbol, name in strategies.NAMES.items():
        signal["names"].setdefault(symbol, name)


def weights_for(key, account, signal):
    weights = signal["weights"][key]
    if key == strategies.CRASH_STRATEGY and (account.get("crash") or {}).get("escaped"):
        return strategies.escape(weights)
    return weights


# ---------------------------------------------------------------- valuation

async def kospi_now():
    try:
        async with httpx.AsyncClient() as client:
            _, bars = await make_naver(client).candles("KOSPI", 2, "99999999")
        return bars[max(bars)][3] if bars else None
    except (httpx.HTTPError, ValueError, KeyError):
        return None


def mark(account, market, now, kospi):
    paper.mark(account, market, now)
    if account["history"] and kospi:
        account["history"][-1]["kospi"] = text(Decimal(str(kospi)))
        if account.get("kospi_start") is None:
            account["kospi_start"] = text(Decimal(str(kospi)))


def performance(account):
    perf = paper.performance(account)
    if perf is None:
        return None
    start = dec(account.get("kospi_start"))
    last = dec(next((h["kospi"] for h in reversed(account["history"]) if h.get("kospi")), None))
    kospi = (last / start - 1) * 100 if start and last else None
    perf["kospi_return_pct"] = pct(kospi) if kospi is not None else None
    perf["sp500_return_pct"] = perf.pop("benchmark_return_pct")
    perf.pop("excess_pct", None)
    return perf


# ---------------------------------------------------------------- one account

async def rebalance_account(broker, account, weights, names, now, kospi, tax_pct):
    entry = dict(id=uuid.uuid4().hex, at=now.isoformat(), outcome="nothing", reason=None, trades=[], skipped=[])
    settings = RebalanceSettings(targets=strategies.targets(weights), band_pct=FULL_BAND, max_plan_krw=50_000_000,
                                 kr_sell_tax_pct=tax_pct)
    symbols = set(settings.targets) | set(account["holdings"]) | {strategies.SP500}
    market = await paper.read_market(broker, symbols, False)
    plan = rebalance.analyze(paper.snapshot(account, market), settings, now)
    for order in plan["orders"]:
        order["name"] = names.get(order["symbol"], order["name"])
    tax_rate = Decimal(str(tax_pct)) / 100
    kr = await rebalance.kr_session_for(broker, plan["orders"], now)   # holiday / unknown -> no fills
    skipped = []
    closed = False
    for order in plan["orders"]:
        if not rebalance.market_open(order["market"], now, False, kr):
            skipped.append((order, rebalance.closed_reason(order["market"], kr)))
            closed = True
            continue
        trade = paper.fill(account, order, order["quantity"], tax_rate, now, entry["id"])
        if trade:
            entry["trades"].append(trade)
        else:
            skipped.append((order, "모의 계좌 현금이나 보유 수량이 부족함"))
    entry["skipped"] = [dict(symbol=o["symbol"], name=o["name"], side=o["side"], reason=r) for o, r in skipped]
    for symbol, held in account["holdings"].items():
        held["name"] = names.get(symbol, held["name"])
    if entry["trades"]:
        entry["outcome"] = "filled"
    elif skipped:
        entry.update(outcome="skipped", reason=skipped[0][1])
    else:
        entry["reason"] = "이미 목표 비중입니다."
    # Done for the month unless a needed order could not be filled (e.g. outside market hours).
    if not closed:
        account["last_rebalanced_at"] = now.isoformat()
        account["month_done"] = now.astimezone(KST).strftime("%Y-%m")
        if account.get("crash"):
            account["crash"]["pending"] = False
    mark(account, market, now, kospi)
    account["trades"] = (entry["trades"][::-1] + account["trades"])[:paper.TRADE_LIMIT]
    entry["trades"] = [dict(symbol=t["symbol"], name=t["name"], side=t["side"], quantity=t["quantity"],
                            price=t["price"]) for t in entry["trades"]]
    account["runs"] = ([entry] + account["runs"])[:paper.RUN_LIMIT]
    return entry


async def run_all(broker, engine, now, run, trigger="manual", progress=lambda message: None):
    """Compute this month's signal if needed, then rebalance every strategy account."""
    state = await run(load, engine)
    if state is None:
        raise rebalance.PlanError("먼저 전략 모의투자를 시작하세요.")
    today = now.astimezone(KST).date().isoformat()
    signal = state.get("signal")
    if signal is None or signal["date"] != today:
        signal = await compute_signal(now, progress)
    add_fixed(signal)
    await update_crash(state, now)
    base, _ = await run(rebalance.load, engine)
    kospi = await kospi_now() or signal.get("kospi")
    month = now.astimezone(KST).strftime("%Y-%m")
    results = {}
    for key in strategies.STRATEGIES:
        account = state["accounts"][key]
        crash_switch = key == strategies.CRASH_STRATEGY and (account.get("crash") or {}).get("pending")
        if trigger == "schedule" and account.get("month_done") == month and not crash_switch:
            continue
        progress(f"{strategies.STRATEGIES[key]['name']} 모의 체결 중")
        if key not in signal["weights"]:
            entry = dict(id=uuid.uuid4().hex, at=now.isoformat(), outcome="skipped",
                         reason=signal["errors"].get(key, "신호를 계산하지 못했습니다."), trades=[], skipped=[])
            account["runs"] = ([entry] + account["runs"])[:paper.RUN_LIMIT]
            results[key] = entry
            continue
        try:
            results[key] = await rebalance_account(broker, account, weights_for(key, account, signal),
                                                   signal["names"], now, kospi, base.kr_sell_tax_pct)
            if crash_switch:
                results[key]["reason"] = account["crash"]["reason"]
        except rebalance.PlanError as exc:
            entry = dict(id=uuid.uuid4().hex, at=now.isoformat(), outcome="skipped", reason=str(exc),
                         trades=[], skipped=[])
            account["runs"] = ([entry] + account["runs"])[:paper.RUN_LIMIT]
            results[key] = entry
    state["signal"] = signal
    await run(store, engine, state, state["id"])
    return results


async def crash_daily(broker, engine, now, run):
    """Loop step after the month's rebalance: check the crash rule and move that account if it switched."""
    state = await run(load, engine)
    if state is None or not state.get("signal"):
        return None
    await update_crash(state, now)
    key = strategies.CRASH_STRATEGY
    account = state["accounts"][key]
    if not account["crash"].get("pending"):
        return await run(store, engine, state, state["id"])   # keeps the check date and numbers
    if key in state["signal"]["weights"]:
        base, _ = await run(rebalance.load, engine)
        entry = await rebalance_account(broker, account, weights_for(key, account, state["signal"]),
                                        state["signal"]["names"], now, await kospi_now(), base.kr_sell_tax_pct)
        entry["reason"] = account["crash"]["reason"]
    return await run(store, engine, state, state["id"])


async def refresh(broker, engine, now, run):
    """Mark every account to market without trading."""
    state = await run(load, engine)
    if state is None:
        raise rebalance.PlanError("먼저 전략 모의투자를 시작하세요.")
    kospi = await kospi_now()
    for account in state["accounts"].values():
        symbols = set(account["holdings"]) | {strategies.SP500}
        market = await paper.read_market(broker, symbols, False)
        mark(account, market, now, kospi)
    return await run(store, engine, state, state["id"])


def due(state, now):
    """True when an automatic monthly rebalance should run now."""
    if not state or not state.get("auto"):
        return False
    if not krx_calendar.clock_window(now):   # clock pre-filter; fills check the KRX calendar
        return False
    month = now.astimezone(KST).strftime("%Y-%m")
    return any(a.get("month_done") != month for a in state["accounts"].values())


# ---------------------------------------------------------------- jobs (one at a time per user)

def job_status(user):
    return dict(JOBS.get(user) or {"running": False, "message": None, "error": None})


def launch(user, work):
    """Start `work(progress)` in the background unless a job is already running for this user."""
    job = JOBS.get(user)
    if job and job["running"]:
        return False
    job = JOBS[user] = dict(running=True, message="시작하는 중", error=None, started_at=datetime.now(KST).isoformat())

    def progress(message):
        job["message"] = message

    async def wrapper():
        try:
            await work(progress)
            job.update(message="끝났습니다.")
        except (rebalance.PlanError, strategy_data.DataError) as exc:
            job.update(error=str(exc))
        except Exception as exc:  # network or unexpected
            log.warning("strategy paper job failed: %s", type(exc).__name__)
            job.update(error="시세나 종목 데이터를 받지 못했습니다. 잠시 뒤 다시 시도하세요.")
        finally:
            job["running"] = False
    asyncio.create_task(wrapper())
    return True


def view(state, signal_only=False):
    if state is None:
        return None
    signal = state.get("signal")
    if signal:
        add_fixed(signal)
    accounts = {}
    for key, meta in strategies.STRATEGIES.items():
        account = state["accounts"][key]
        accounts[key] = dict(name=meta["name"], summary=meta["summary"], performance=performance(account),
                             cash=account["cash"], holdings=account["holdings"], history=account["history"],
                             start_nav=account["start_nav"], benchmark_start=account["benchmark_start"],
                             kospi_start=account.get("kospi_start"), last_rebalanced_at=account["last_rebalanced_at"],
                             month_done=account.get("month_done"), runs=account["runs"][:6],
                             trades=account["trades"][:30],
                             targets=(signal or {}).get("weights", {}).get(key),
                             info=(signal or {}).get("info", {}).get(key),
                             error=(signal or {}).get("errors", {}).get(key), crash=account.get("crash"),
                             added_at=account["started_at"] if account["id"] and account["started_at"][:10] > state["started_at"][:10] else None)
    return dict(id=state["id"], started_at=state["started_at"], start_krw=state["start_krw"], auto=state["auto"],
                signal=dict(date=signal["date"], computed_at=signal["computed_at"], names=signal["names"])
                if signal else None, accounts=accounts)


class StrategyPaperLoop:
    """Owner account: monthly automatic rebalance and periodic valuation while the auto option is on."""

    def __init__(self, accounts, engine_for, set_user):
        self.accounts, self.engine_for, self.set_user = accounts, engine_for, set_user

    async def loop(self):
        while True:
            await asyncio.sleep(paper.interval_minutes() * 60)
            if not paper.server_enabled():
                continue
            try:
                engine = await asyncio.to_thread(self.engine_for, "owner")
                state = await asyncio.to_thread(load, engine)
                if not state or not state.get("auto"):
                    continue
                now = datetime.now(KST)
                broker = self.accounts.get("owner")["broker"]
                with self.set_user("owner"):
                    if due(state, now):
                        await run_all(broker, engine, now, asyncio.to_thread, trigger="schedule")
                    elif krx_calendar.clock_window(now):
                        await crash_daily(broker, engine, now, asyncio.to_thread)
                        await refresh(broker, engine, now, asyncio.to_thread)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("strategy paper loop error: %s", type(exc).__name__)
