"""Automatic rebalancing under a mandate the account owner approved in advance.

Manual approval (app.rebalance) stays the default. An automatic run sends orders only when
all of these hold:
- server switches INVESTPILOT_REAL_ORDERS=true and INVESTPILOT_AUTO_REBALANCE=true,
- the account's real-order switch is on,
- an active, unexpired, not-stopped mandate exists for the connected Toss account and for
  exactly the target weights it was approved with (a change in account, symbols or weights
  needs a new approval) -- or, for a mandate that follows the strategy link, the targets are the
  ones the link wrote for the same strategy and sleeve (monthly and crash-rule changes keep it
  valid; a person editing targets, protected symbols or the link does not),
- no order of this account has an unknown outcome and Toss lists no open order.
Right before each order is sent all of this is checked again (`guard`): a mandate stopped,
replaced or expired, another account, switches turned off, or changed targets/protected symbols/
link strategy or sleeve hold back every order of the run not yet sent.
Orders are limited to the mandate's allowlist (for a link-following mandate: the symbols the link
targets, including dropped ones at 0%), per-run and daily amounts and minimum cash.
Research, AI lab and paper engines must not import this module.
"""

import asyncio
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator

from app import krx_calendar, real_orders, rebalance
from app.live_watch import KST, read_setting, write_setting
from app.stock_label import stock_label

MANDATE_KEY = "rebalance_mandate"
RUNS_KEY = "rebalance_auto_runs"
CONFIRM_KEY = "rebalance_auto_confirm"     # {"telegram": bool}; default on: ask before sending
PROPOSAL_KEY = "rebalance_auto_proposal"   # the latest Telegram approval request
PROPOSAL_MINUTES = 30
DAILY_KEY = "rebalance_auto_daily_note"    # KST date of the last "오늘의 구매 종목" notice
RUN_LIMIT = 50
ZERO = Decimal(0)
log = logging.getLogger(__name__)


def clock():  # replaced in tests
    return datetime.now(KST)


def server_enabled():
    return os.getenv("INVESTPILOT_AUTO_REBALANCE", "false").lower() == "true"


def interval_minutes():
    try:
        return min(max(int(os.getenv("INVESTPILOT_AUTO_REBALANCE_MINUTES", "15")), 5), 240)
    except ValueError:
        return 15


MAX_DAYS, MAX_FOLLOW_DAYS = 30, 365
# First check soon after the server starts. Every deploy restarts the server, and waiting a whole
# interval first left a deploy during market hours (e.g. 09:06) without a check until ~09:25.
STARTUP_DELAY_SECONDS = 60


class MandateInput(BaseModel):
    allowlist: list[str] = Field(default_factory=list, max_length=50)
    follow_link: bool = False
    per_run_krw: int = Field(default=500_000, ge=10_000, le=20_000_000)
    daily_krw: int = Field(default=1_500_000, ge=10_000, le=50_000_000)
    min_cash_krw: int = Field(default=200_000, ge=0, le=1_000_000_000)
    min_cash_usd: float = Field(default=0, ge=0, le=10_000_000)
    days: int = Field(default=7, ge=1, le=MAX_FOLLOW_DAYS)
    confirm: bool

    @model_validator(mode="after")
    def daily_covers_run(self):
        if self.daily_krw < self.per_run_krw:
            raise ValueError("일일 한도는 1회 한도보다 작을 수 없습니다.")
        if not self.follow_link and self.days > MAX_DAYS:
            raise ValueError(f"고정 목표 위임은 {MAX_DAYS}일까지입니다.")
        self.allowlist = [] if self.follow_link else sorted({s.strip().upper() for s in self.allowlist})
        if not self.follow_link and not self.allowlist:
            raise ValueError("자동으로 사고팔 종목을 하나 이상 고르세요.")
        return self


def fingerprint(settings):
    """Targets, band and protected symbols that a mandate was approved for."""
    approved = {"targets": dict(sorted(settings.targets.items())), "band": settings.band_pct}
    if settings.protected:   # left out when empty so mandates approved before this field stay valid
        approved["protected"] = settings.protected
    body = json.dumps(approved, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:20]


def link_written(settings, link):
    """True when the targets are exactly what the strategy link last wrote."""
    from app import strategy_link   # late: strategy_link -> paper engines -> this module (select)
    return bool(link and link.get("written")) and settings.targets == link["written"] \
        and settings.keep_untargeted and settings.band_pct == strategy_link.LINK_BAND


def link_problem(mandate, settings, link):
    follow = mandate["follow"]
    if not link or not link["enabled"]:
        return "전략 연동이 꺼져 있습니다. 연동을 켜고 새로 위임하세요."
    if (link["strategy"], float(link["sleeve_pct"])) != (follow["strategy"], float(follow["sleeve_pct"])):
        return "위임 후 연동 전략이나 계좌 비중이 바뀌었습니다. 새로 위임하세요."
    if not link_written(settings, link):
        return "목표 비중을 전략 연동이 아닌 방법으로 바꿨습니다. 새로 위임하세요."
    if sorted(settings.protected) != sorted(mandate.get("protected") or []):
        return "위임 후 보호 종목이 바뀌었습니다. 새로 위임하세요."
    return None


def allowed(mandate, settings):
    return set(settings.targets) if mandate.get("follow") else set(mandate["allowlist"])


# ---------------------------------------------------------------- storage

def load_link(engine):
    from app import strategy_link
    return strategy_link.load(engine)


def load(engine):
    with engine.db() as connection:
        return read_setting(connection, MANDATE_KEY, None), read_setting(connection, RUNS_KEY, [])


def create_mandate(engine, data, settings, key, now, link=None):
    if not data.confirm:
        raise real_orders.OrderRefused("자동 주문 위임 내용을 확인하고 승인하세요.")
    if not settings.targets:
        raise real_orders.OrderRefused("목표 비중을 먼저 저장하세요.")
    follow = None
    if data.follow_link:
        if not link or not link["enabled"]:
            raise real_orders.OrderRefused("전략 연동을 먼저 켜세요.")
        if not link_written(settings, link):
            raise real_orders.OrderRefused("지금 목표 비중이 전략 연동이 쓴 값과 다릅니다. '지금 신호 확인'으로 목표를 다시 맞춘 뒤 위임하세요.")
        from app import strategies
        follow = dict(strategy=link["strategy"], sleeve_pct=link["sleeve_pct"],
                      name=strategies.STRATEGIES[link["strategy"]]["name"])
    outside = [s for s in data.allowlist if s not in settings.targets]
    if outside:
        raise real_orders.OrderRefused(f"허용 목록은 목표 종목 중에서 고르세요: {', '.join(outside)}")
    mandate = dict(id=uuid.uuid4().hex, status="active", account_key=key, fingerprint=fingerprint(settings),
                   follow=follow, protected=list(settings.protected),
                   targets=settings.targets, band_pct=settings.band_pct, allowlist=data.allowlist,
                   per_run_krw=data.per_run_krw, daily_krw=data.daily_krw, min_cash_krw=data.min_cash_krw,
                   min_cash_usd=data.min_cash_usd, created_at=now.isoformat(),
                   expires_at=(now + timedelta(days=data.days)).isoformat())
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, MANDATE_KEY, mandate)
    return mandate


def stop(engine, now):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        mandate = read_setting(connection, MANDATE_KEY, None)
        if mandate and mandate["status"] == "active":
            mandate.update(status="stopped", stopped_at=now.isoformat())
            write_setting(connection, MANDATE_KEY, mandate)
    return mandate


def confirm_required(engine):
    """True (default) when automatic orders wait for the owner's Telegram approval."""
    with engine.db() as connection:
        return bool(read_setting(connection, CONFIRM_KEY, {"telegram": True}).get("telegram", True))


def save_confirm(engine, on):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, CONFIRM_KEY, {"telegram": bool(on)})
    return bool(on)


def load_proposal(engine):
    with engine.db() as connection:
        return read_setting(connection, PROPOSAL_KEY, None)


def save_proposal(engine, proposal):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, PROPOSAL_KEY, proposal)
    return proposal


def answer_proposal(engine, proposal_id, decision, now):
    """Mark a pending request approved or held. Returns (proposal, None) or (None, reason)."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        proposal = read_setting(connection, PROPOSAL_KEY, None)
        if not proposal or proposal["id"] != proposal_id:
            return None, "이 요청은 더 이상 유효하지 않습니다. 새 요청을 기다려 주세요."
        if proposal["status"] != "pending":
            done = {"approved": "이미 승인한", "held": "이미 보류한", "expired": "답이 없어 넘어간"}
            return None, f"{done.get(proposal['status'], '이미 처리한')} 요청입니다."
        if now >= datetime.fromisoformat(proposal["expires_at"]):
            proposal["status"] = "expired"
            write_setting(connection, PROPOSAL_KEY, proposal)
            return None, f"요청 후 {PROPOSAL_MINUTES}분이 지나 만료되었습니다. 가격이 바뀌었을 수 있어 다음 거래일에 다시 묻습니다."
        proposal.update(status="approved" if decision == "approve" else "held", answered_at=now.isoformat())
        write_setting(connection, PROPOSAL_KEY, proposal)
        return proposal, None


def signature(picks):
    return sorted([o["symbol"], o["side"]] for o, _ in picks)


def proposal_text(proposal):
    side = {"BUY": "매수", "SELL": "매도"}
    lines = ["[InvestPilot] 오늘의 구매 종목 · 주문 승인 요청",
             f"{proposal.get('follow') or '목표 비중'}에 맞추려면 아래 주문이 필요합니다."]
    for o in proposal["orders"]:
        price = f"${float(o['price']):,.2f}" if o["currency"] == "USD" else f"₩{int(Decimal(o['price'])):,}"
        lines.append(f"- {o['name']} ({o['symbol']}) {side.get(o['side'], o['side'])} {o['quantity']}주 · 약 {price}")
    expires = datetime.fromisoformat(proposal["expires_at"]).astimezone(KST)
    lines += ["", f"승인하면 그때 가격으로 다시 계산해 위임 한도 안에서 주문하고, 오늘 남은 점검에서도 이 종목들은 묻지 않고 이어서 주문합니다.",
              f"보류하면 오늘은 주문하지 않습니다. {expires:%H:%M}까지 답이 없으면 오늘은 넘어갑니다."]
    return "\n".join(lines)


def daily_note(engine, entry, now, band_pct=None):
    """Once per KRX trading day: tell the owner whether there is anything to buy today.

    Runs that ask for approval or send orders already list the symbols, so they only mark the day.
    A run with nothing to send during the session gives "오늘의 구매 종목 없음". Refusals, halts and
    errors have their own messages and leave the day open. Returns the text to send, or None."""
    local = now.astimezone(KST)
    today = local.date().isoformat()
    if not krx_calendar.clock_window(now) or today in krx_calendar.HOLIDAYS.get(local.year, {}):
        return None
    if entry["outcome"] not in ("proposed", "waiting", "held", "sent", "nothing"):
        return None
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if read_setting(connection, DAILY_KEY, None) == today:
            return None
        write_setting(connection, DAILY_KEY, today)
    if entry["outcome"] != "nothing":
        return None
    side = {"BUY": "매수", "SELL": "매도"}
    lines = [f"[InvestPilot] {local.month}월 {local.day}일 오늘의 구매 종목 없음"]
    if entry.get("skipped"):
        lines.append("목표에서 벗어난 종목은 있지만 아래 이유로 주문하지 않았습니다.")
        lines += [f"- {o['name']} {side.get(o['side'], o['side'])}: {o['reason']}" for o in entry["skipped"]]
    else:
        band = f"±{band_pct:g}%p " if band_pct is not None else ""
        lines.append(f"보유 비중이 목표 범위({band}이내) 안이라 오늘은 사고팔 것이 없습니다.")
    lines.append("장중에 목표에서 벗어나면 그때 다시 알려드립니다.")
    return "\n".join(lines)


def record(engine, entry):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        runs = read_setting(connection, RUNS_KEY, [])
        write_setting(connection, RUNS_KEY, [entry, *runs][:RUN_LIMIT])
    return entry


def mandate_problem(mandate, settings, key, now, link=None):
    """None when the mandate allows automatic orders right now, else the reason."""
    if not mandate:
        return "자동 주문 위임이 없습니다."
    if mandate["status"] == "stopped":
        return "자동 주문이 정지되었습니다. 다시 쓰려면 새로 위임하세요."
    if now >= datetime.fromisoformat(mandate["expires_at"]):
        return "자동 주문 위임이 만료되었습니다. 새로 위임하세요."
    if key is not None and mandate["account_key"] != key:
        return "위임한 토스 계좌와 지금 연결된 계좌가 다릅니다. 새로 위임하세요."
    if mandate.get("follow"):
        return link_problem(mandate, settings, link)
    if mandate["fingerprint"] != fingerprint(settings):
        return "위임 후 목표 종목·비중·허용 범위·보호 종목이 바뀌었습니다. 새로 위임하세요."
    return None


def sent_today(plans, now):
    """KRW value of automatic orders sent (or possibly sent) today, KST."""
    today = now.astimezone(KST).date()
    total = ZERO
    for plan in plans:
        if plan.get("source") != "auto":
            continue
        rate = Decimal(plan["fx"]["rate"]) if plan.get("fx") else ZERO
        for order in plan["orders"]:
            if (order.get("submitted_at") and rebalance.sent_state(order) != "not_sent"
                    and datetime.fromisoformat(order["submitted_at"]).astimezone(KST).date() == today):
                value = Decimal(order["price"]) * Decimal(order.get("approved_quantity") or 0)
                total += value if order["currency"] == "KRW" else value * rate
    return total


def select(plan, mandate, settings, budget, now, us_open, kr=None):
    """Pick and size orders within allowlist, open markets, budget and minimum cash.

    Returns (picks [(order, quantity)], skipped [(order, reason)])."""
    rate = Decimal(plan["fx"]["rate"]) if plan.get("fx") else None
    cash = {cur: Decimal(plan["cash"][cur]) for cur in ("KRW", "USD")}
    floor = {"KRW": Decimal(mandate["min_cash_krw"]), "USD": Decimal(str(mandate["min_cash_usd"]))}
    picks, skipped = [], []
    permitted = allowed(mandate, settings)
    for order in plan["orders"]:  # already sells first, largest gap first
        if order["symbol"] not in permitted:
            skipped.append((order, "허용 목록 밖 종목"))
            continue
        if not rebalance.market_open(order["market"], now, us_open, kr):
            skipped.append((order, rebalance.closed_reason(order["market"], kr)))
            continue
        price = Decimal(order["price"])
        to_krw = Decimal(1) if order["currency"] == "KRW" else rate
        unit_cost = price * (1 + Decimal(order["commission"]) / Decimal(order["amount"])) if Decimal(order["amount"]) else price
        quantity = min(order["quantity"], int(budget // (price * to_krw)))
        if order["side"] == "BUY":
            spare = cash[order["currency"]] - floor[order["currency"]]
            quantity = min(quantity, int(max(spare, ZERO) // unit_cost))
        if quantity < 1:
            skipped.append((order, "한도 또는 최소 현금 때문에 1주도 살 수 없음" if order["side"] == "BUY"
                            else "한도 때문에 1주도 팔 수 없음"))
            continue
        budget -= price * quantity * to_krw
        if order["side"] == "SELL":
            net = 1 - (Decimal(order["cost"]) / Decimal(order["amount"]) if Decimal(order["amount"]) else 0)
            cash[order["currency"]] += price * quantity * net
        else:
            cash[order["currency"]] -= unit_cost * quantity
        picks.append((order, quantity))
    return picks, skipped


async def run_once(broker, engine, now, run, trigger="schedule", ask=None):
    """One automatic pass. Always records what it did and why; never raises for refusals.

    `ask(text, proposal_id)` sends the Telegram approval request (buttons); without it, a run that
    needs approval stops instead of sending."""
    entry = dict(id=uuid.uuid4().hex, at=now.isoformat(), trigger=trigger, outcome="skipped", reason=None,
                 plan_id=None, sent=[], not_sent=[], skipped=[], reconcile=[])
    try:
        await _run(broker, engine, now, run, entry, ask)
    except (real_orders.OrderRefused, rebalance.PlanError) as exc:
        entry.update(outcome="skipped", reason=str(exc))
    except Exception as exc:  # network or unexpected: stop this pass, keep the reason
        log.warning("auto rebalance failed: %s", type(exc).__name__)
        entry.update(outcome="error", reason="토스에서 계좌·주문 정보를 확인하지 못했습니다.")
    return await run(record, engine, entry)


async def gate(engine, now, run, entry, picks, mandate, link, ask):
    """Telegram approval step. True when this run may send `picks` now."""
    if not await run(confirm_required, engine):
        return True
    today = now.astimezone(KST).date().isoformat()
    wanted = signature(picks)
    previous = await run(load_proposal, engine)
    covered = bool(previous) and previous["date"] == today and all(w in previous["signature"] for w in wanted)
    if covered and previous["status"] == "pending" and now >= datetime.fromisoformat(previous["expires_at"]):
        previous["status"] = "expired"
        await run(save_proposal, engine, previous)
    if covered:
        status = previous["status"]
        if status == "approved":
            return True
        entry["proposal_id"] = previous["id"]
        if status == "pending":
            entry.update(outcome="waiting", reason="텔레그램 승인을 기다리는 중입니다.")
        elif status == "held":
            entry.update(outcome="held", reason="오늘은 텔레그램에서 보류했습니다. 다음 거래일에 다시 묻습니다.")
        else:
            entry.update(outcome="held", reason="승인 요청에 답이 없어 오늘은 주문하지 않습니다. 다음 거래일에 다시 묻습니다.")
        return False
    proposal = dict(id=uuid.uuid4().hex, date=today, signature=wanted, status="pending", mandate_id=mandate["id"],
                    follow=(mandate.get("follow") or {}).get("name"), created_at=now.isoformat(),
                    expires_at=(now + timedelta(minutes=PROPOSAL_MINUTES)).isoformat(),
                    orders=[dict(symbol=o["symbol"], name=o["name"], side=o["side"], quantity=q,
                                 price=str(o["price"]), currency=o["currency"]) for o, q in picks])
    if ask is None:
        entry.update(outcome="halted", reason="텔레그램 승인이 필요한데 텔레그램이 연결되지 않아 주문하지 않았습니다.")
        return False
    try:
        await ask(proposal_text(proposal), proposal["id"])
    except Exception as exc:
        log.warning("auto rebalance approval request failed: %s", type(exc).__name__)
        entry.update(outcome="halted", reason="텔레그램 승인 요청을 보내지 못해 주문하지 않았습니다. 텔레그램 연결을 확인하세요.")
        return False
    await run(save_proposal, engine, proposal)
    entry.update(outcome="proposed", proposal_id=proposal["id"],
                 reason=f"텔레그램으로 주문 {len(picks)}건 승인을 요청했습니다.")
    return False


async def _run(broker, engine, now, run, entry, ask=None):
    if not real_orders.server_enabled():
        raise real_orders.OrderRefused("서버에서 실주문이 꺼져 있습니다.")
    if not server_enabled():
        raise real_orders.OrderRefused("서버에서 자동 승인 모드가 꺼져 있습니다(INVESTPILOT_AUTO_REBALANCE).")
    order_settings, _ = await run(real_orders.load, engine)
    if not order_settings["enabled"]:
        raise real_orders.OrderRefused("계정의 실주문 승인 모드가 꺼져 있습니다.")
    key = rebalance.account_key(broker)
    settings, plans = await run(rebalance.load, engine)
    mandate, _ = await run(load, engine)
    link = await run(load_link, engine)
    problem = mandate_problem(mandate, settings, key, now, link)
    if problem:
        raise real_orders.OrderRefused(problem)

    # Stop while anything is unsettled: unknown outcomes first try reconciliation.
    if rebalance.unresolved_orders(plans, key):
        entry["reconcile"] = await rebalance.reconcile(broker, engine, now, run)
        _, plans = await run(rebalance.load, engine)
        if rebalance.unresolved_orders(plans, key):
            entry["outcome"] = "halted"
            entry["reason"] = "결과를 모르는 주문이 있어 멈췄습니다. 주문 내역 확인(대사)이 필요합니다."
            return
    # Open orders on symbols this run may trade stop it. Orders on symbols it leaves alone (kept
    # untargeted holdings, protected) do not; the plan still skips any symbol with an open order.
    open_orders = [o for o in await rebalance.read_open_orders(broker)
                   if o.get("symbol") not in settings.protected
                   and (not settings.keep_untargeted or o.get("symbol") in settings.targets)]
    if open_orders:
        names = ((link or {}).get("signal") or {}).get("names") or {}
        entry["outcome"] = "halted"
        entry["reason"] = (f"토스에 미체결 주문이 {len(open_orders)}건 있어 이번에는 주문하지 않았습니다: "
                           f"{rebalance.describe_open_orders(open_orders, names)}. "
                           "토스 앱에서 체결되거나 취소되면 다음 점검 때 다시 진행합니다.")
        return

    budget = min(Decimal(mandate["per_run_krw"]), Decimal(settings.max_plan_krw),
                 Decimal(mandate["daily_krw"]) - sent_today(plans, now))
    if budget <= 0:
        entry["outcome"] = "skipped"
        entry["reason"] = "오늘 자동 주문 일일 한도를 다 썼습니다."
        return
    plan = await rebalance.create_plan(broker, engine, now, run, source="auto")
    entry["plan_id"] = plan["id"]
    us_open = rebalance.us_regular_open(await broker.read("/api/v1/market-calendar/US"), now) \
        if any(o["market"] == "US" for o in plan["orders"]) else False
    kr = await rebalance.kr_session_for(broker, plan["orders"], now)
    picks, skipped = select(plan, mandate, settings, budget, now, us_open, kr)
    entry["skipped"] = [dict(symbol=o["symbol"], name=o["name"], side=o["side"], reason=r) for o, r in skipped]
    skipped_ids = {o["id"]: r for o, r in skipped}

    def mark(stored):
        for order in stored["orders"]:
            if order["id"] in skipped_ids:
                order.update(status="skipped", error=skipped_ids[order["id"]])
        stored["mandate_id"] = mandate["id"]
        return stored
    await run(rebalance.update_plan, engine, plan["id"], mark)
    if not picks:
        entry["outcome"] = "nothing"
        entry["reason"] = "목표 범위 안이거나 조건에 맞는 주문이 없습니다."
        if kr and not kr.open and kr.reason.startswith(krx_calendar.UNREADABLE):
            # Not a holiday but an unreadable calendar: tell the owner (Telegram reports halts).
            entry.update(outcome="halted", reason=kr.reason)
        return
    if not await gate(engine, now, run, entry, picks, mandate, link, ask):
        return
    approval = rebalance.Approval(confirm=True, orders=[{"id": o["id"], "quantity": q} for o, q in picks])
    _, plans = await run(rebalance.load, engine)
    stored = next(p for p in plans if p["id"] == plan["id"])
    rebalance.check_approval(stored, approval, settings, order_settings, now, us_open, plans, kr)

    async def guard(order):
        problem = await run(current_problem, engine, broker, mandate["id"], max(now, clock()))
        return ("stopped", problem) if problem else None

    result = await rebalance.execute(broker, engine, plan["id"], approval, settings, order_settings, now, us_open,
                                     run, kr, guard)
    picked = [o for o in result["orders"] if o["id"] in {p.id for p in approval.orders}]
    entry["sent"] = [dict(symbol=o["symbol"], name=o["name"], side=o["side"],
                          quantity=o.get("approved_quantity"), status=o["status"],
                          state=rebalance.fill_state(o))
                     for o in picked if rebalance.sent_state(o) != "not_sent"]
    entry["not_sent"] = [dict(symbol=o["symbol"], name=o["name"], side=o["side"],
                              quantity=o.get("approved_quantity"), status=o["status"],
                              state=rebalance.fill_state(o), reason=o.get("error"))
                         for o in picked if rebalance.sent_state(o) == "not_sent"]
    stopped = [o for o in entry["not_sent"] if o["status"] == "stopped"]
    entry["outcome"] = "sent" if entry["sent"] or not stopped else "halted"
    if stopped:
        entry["reason"] = (f"자동 주문 조건이 바뀌어 남은 주문 {len(stopped)}건을 보내지 않았습니다: "
                           f"{stopped[0]['reason']}")
    if any(o["status"] in rebalance.UNRESOLVED for o in result["orders"]):
        entry["reason"] = "응답을 받지 못한 주문이 있어 다음 자동 실행은 대사 후에 합니다."


async def decide(broker, engine, proposal_id, decision, now, run, ask=None):
    """Owner pressed 승인 or 보류 in Telegram. Approval runs the normal automatic pass at once
    (fresh plan, every switch, mandate limit and market check again). Returns the reply text."""
    proposal, problem = await run(answer_proposal, engine, proposal_id, decision, now)
    if problem:
        return f"[InvestPilot] {problem}"
    if decision != "approve":
        return "[InvestPilot] 보류했습니다. 오늘은 이 주문을 보내지 않고 다음 거래일에 다시 묻습니다."
    entry = await run_once(broker, engine, now, run, trigger="telegram", ask=ask)
    return report(entry) or ("[InvestPilot] 승인했지만 이번에는 주문하지 않았습니다: "
                             + (entry.get("reason") or "조건에 맞는 주문이 없습니다."))


def current_problem(engine, broker, mandate_id, now):
    """Re-read everything the run was allowed on. None when the next order may still go out."""
    if not real_orders.server_enabled():
        return "서버에서 실주문이 꺼졌습니다."
    if not server_enabled():
        return "서버에서 자동 승인 모드가 꺼졌습니다."
    order_settings, _ = real_orders.load(engine)
    if not order_settings["enabled"]:
        return "계정의 실주문 승인 모드가 꺼졌습니다."
    mandate, _ = load(engine)
    if not mandate or mandate["id"] != mandate_id:
        return "실행 중에 자동 주문을 새로 위임해 이번 실행의 위임이 바뀌었습니다."
    try:
        key = rebalance.account_key(broker)
    except rebalance.PlanError as exc:
        return str(exc)
    settings, _ = rebalance.load(engine)
    return mandate_problem(mandate, settings, key, now, load_link(engine))


def status(mandate, runs, settings, key, now, link=None):
    problem = mandate_problem(mandate, settings, key, now, link) if mandate else None
    return dict(server_enabled=server_enabled(), interval_minutes=interval_minutes(),
                mandate=mandate, active=bool(mandate) and problem is None, problem=problem, runs=runs[:10])


def overview(account_enabled, mandate, runs, settings, key, now, link=None, owner=True, account=None,
             confirm=True):
    """Dashboard light: on only when the background loop would actually send orders now.

    `key` is None when no Toss account is connected. `checks` are the setup steps in the order the
    dashboard walks through them; the reason names the first required one that is not done.
    The strategy-link step is recommended (hands-off), not required."""
    linked = bool(link and link.get("enabled"))
    problem = mandate_problem(mandate, settings, key, now, link) if key is not None else None
    checks = [
        ("owner", "소유자 계정", owner, True, "자동 매매는 소유자 계정에서만 돌아갑니다."),
        ("broker", "토스 계좌 연결", key is not None, True, "토스 계좌가 연결되지 않았습니다."),
        ("account", "계정 실주문 스위치", bool(account_enabled), True, "계정의 실주문 승인 모드가 꺼져 있습니다."),
        ("link", "전략 연동", linked, False, "전략 연동이 꺼져 있습니다. 켜면 전략 신호가 목표 비중을 알아서 바꿉니다."),
        ("mandate", "자동 주문 위임", key is not None and problem is None, True,
         problem or "토스 계좌를 연결한 뒤 위임 상태를 확인합니다."),
        ("server_orders", "서버 실주문 스위치", real_orders.server_enabled(), True,
         "서버 실주문 스위치(INVESTPILOT_REAL_ORDERS)가 꺼져 있습니다."),
        ("server_auto", "서버 자동 매매 스위치", server_enabled(), True,
         "서버 자동 매매 스위치(INVESTPILOT_AUTO_REBALANCE)가 꺼져 있습니다."),
    ]
    failed = next((c for c in checks if c[3] and not c[2]), None)
    last = runs[0] if runs else None
    limits = {k: (account or {}).get(k) for k in ("per_order_krw", "daily_buy_krw")}
    return dict(
        on=failed is None, reason=failed[4] if failed else None, interval_minutes=interval_minutes(),
        checks=[dict(id=i, label=label, ok=ok, required=required, detail=None if ok else detail)
                for i, label, ok, required, detail in checks],
        mandate_status=(mandate or {}).get("status"), account_limits=limits, confirm=confirm,
        expires_at=mandate["expires_at"] if mandate and failed is None else None,
        follow=((mandate.get("follow") or {}).get("name") if failed is None else None),
        last_run=dict(at=last["at"], outcome=last["outcome"], reason=last.get("reason")) if last else None)


def report(entry, previous=None):
    """Telegram text for an automatic run worth telling the owner about, else None.

    Sent orders always; a halt or error only when its reason differs from the previous run's."""
    if entry["outcome"] == "sent":
        lines = ["[InvestPilot] 자동 리밸런싱 주문을 보냈습니다."]
        lines += [f"- {stock_label(o.get('name'), o.get('symbol'))} {'매도' if o['side'] == 'SELL' else '매수'} {o['quantity']}주 ({o['state']})"
                  for o in entry["sent"]]
        if entry.get("not_sent"):
            lines.append(f"보내지 않은 주문 {len(entry['not_sent'])}건:")
            lines += [f"- {stock_label(o.get('name'), o.get('symbol'))} {'매도' if o['side'] == 'SELL' else '매수'} {o['quantity']}주 ({o['state']})"
                      for o in entry["not_sent"]]
        if entry.get("reason"):
            lines.append(entry["reason"])
        return "\n".join(lines)
    if entry["outcome"] in ("halted", "error"):
        if previous and previous.get("outcome") == entry["outcome"] and previous.get("reason") == entry["reason"]:
            return None
        return f"[InvestPilot] 자동 리밸런싱이 멈췄습니다: {entry['reason']}"
    if entry["outcome"] == "skipped" and "위임" in (entry.get("reason") or ""):
        if previous and previous.get("reason") == entry["reason"]:
            return None
        return f"[InvestPilot] 자동 리밸런싱을 하지 못했습니다: {entry['reason']}"
    return None


class AutoRebalancer:
    """Background loop for the owner account. Started only when INVESTPILOT_AUTO_REBALANCE=true."""

    def __init__(self, accounts, engine_for, set_user, notify=None, ask=None):
        self.accounts, self.engine_for, self.set_user, self.notify = accounts, engine_for, set_user, notify
        self.ask = ask

    async def decide(self, proposal_id, decision):
        """Telegram button: approve or hold the owner's pending request."""
        account = self.accounts.get("owner")
        engine = await asyncio.to_thread(self.engine_for, "owner")
        with self.set_user("owner"):
            async with account["lock"]:
                return await decide(account["broker"], engine, proposal_id, decision, datetime.now(KST),
                                    asyncio.to_thread, self.ask)

    async def loop(self):
        delay = STARTUP_DELAY_SECONDS
        while True:
            await asyncio.sleep(delay)
            delay = interval_minutes() * 60
            if not server_enabled():
                continue
            try:
                account = self.accounts.get("owner")
                engine = await asyncio.to_thread(self.engine_for, "owner")
                with self.set_user("owner"):
                    async with account["lock"]:
                        _, before = await asyncio.to_thread(load, engine)
                        now = datetime.now(KST)
                        entry = await run_once(account["broker"], engine, now, asyncio.to_thread, ask=self.ask)
                        try:
                            settings, _ = await asyncio.to_thread(rebalance.load, engine)
                            note = await asyncio.to_thread(daily_note, engine, entry, now, settings.band_pct)
                        except Exception as exc:   # the run's own report still goes out
                            log.warning("auto rebalance daily note failed: %s", type(exc).__name__)
                            note = None
                text = report(entry, before[0] if before else None)
                for message in (text, note):
                    if message and self.notify:
                        try:
                            await self.notify(message)
                        except Exception as exc:
                            log.warning("auto rebalance notify failed: %s", type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("auto rebalance loop error: %s", type(exc).__name__)
