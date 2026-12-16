"""Use a backtested strategy's signal as the real account's rebalancing targets.

When enabled, on the first KRX session of each month (and when the crash rule switches, for the
balanced + S&P500 strategy) the rebalancing targets become:
    target % of a symbol = sleeve % x strategy weight of that symbol
with `keep_untargeted` so holdings outside the strategy are left alone. Symbols the strategy
targeted in the last few months but dropped get 0% so they are sold rather than kept.

This only rewrites targets and notifies; nothing here sends, approves or cancels orders. Orders go
out after a person approves a plan, or from automatic mode when the owner approved a mandate that
follows the link (app.rebalance_auto).
"""

import asyncio
import logging
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app import krx_calendar, rebalance, strategies, strategy_paper
from app.live_watch import KST, read_setting, write_setting
from app.rebalance import RebalanceSettings
from app.stock_label import stock_label

STATE_KEY = "strategy_link"
EVENT_LIMIT = 30
LINK_BAND = 0.5        # %p of the account; avoids trading every small price move
RETIRE_MONTHS = 3      # a dropped symbol keeps a 0% target this long so it gets sold
log = logging.getLogger(__name__)


class LinkSettings(BaseModel):
    enabled: bool
    strategy: str = strategies.CRASH_STRATEGY
    sleeve_pct: float = Field(default=15, ge=5, le=100)

    @field_validator("strategy")
    @classmethod
    def known(cls, value):
        if value not in strategies.STRATEGIES:
            raise ValueError("알 수 없는 전략입니다.")
        return value


def blank():
    return dict(enabled=False, strategy=strategies.CRASH_STRATEGY, sleeve_pct=15, signal=None,
                crash=strategy_paper.new_crash(), applied_at=None, targets=None, events=[], error=None,
                checked_at=None, written=None, managed={})


# ---------------------------------------------------------------- storage

def load(engine):
    with engine.db() as connection:
        state = read_setting(connection, STATE_KEY, None)
    return {**blank(), **(state or {})}


def store(engine, state):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(connection, STATE_KEY, state)
    return state


def save_settings(engine, data):
    """Change the link. A new strategy or sleeve forces a fresh signal on the next check."""
    state = load(engine)
    if (data.strategy, data.sleeve_pct) != (state["strategy"], state["sleeve_pct"]) or not state["enabled"]:
        state["signal"] = None
    if data.strategy != state["strategy"]:
        state["crash"] = strategy_paper.new_crash()
    state.update(enabled=data.enabled, strategy=data.strategy, sleeve_pct=data.sleeve_pct)
    return store(engine, state)


def disable(engine):
    """Turn the link off (used when someone applies another allocation). Returns True if it was on."""
    state = load(engine)
    if not state["enabled"]:
        return False
    state["enabled"] = False
    store(engine, state)
    return True


# ---------------------------------------------------------------- targets

def sleeve_targets(weights, sleeve_pct):
    """Strategy weights (fractions) -> account target % (floored to 0.01 so the sum stays <= sleeve)."""
    return {s: int(w * sleeve_pct * 100) / 100 for s, w in weights.items() if int(w * sleeve_pct * 100) > 0}


def current_weights(state):
    weights = state["signal"]["weights"]
    if state["strategy"] == strategies.CRASH_STRATEGY and state["crash"]["escaped"]:
        return strategies.escape(weights)
    return weights


def month_index(month):
    year, number = month.split("-")
    return int(year) * 12 + int(number)


def with_exits(targets, managed, month):
    """Targets plus 0% for symbols the strategy dropped recently. Returns (written, managed)."""
    now = month_index(month)
    managed = {s: m for s, m in managed.items() if now - month_index(m) < RETIRE_MONTHS}
    managed.update({s: month for s in targets})
    written = dict(targets)
    for symbol in sorted(managed):
        if len(written) >= 50:
            break
        written.setdefault(symbol, 0.0)
    return written, managed


def apply_targets(engine, targets):
    base, _ = rebalance.load(engine)
    settings = RebalanceSettings(targets=targets, band_pct=LINK_BAND, max_plan_krw=base.max_plan_krw,
                                 kr_sell_tax_pct=base.kr_sell_tax_pct, keep_untargeted=True)
    rebalance.save_settings(engine, settings)
    return base.targets


def message(state, reason, targets, previous, base_url):
    names = (state["signal"] or {}).get("names", {})
    meta = strategies.STRATEGIES[state["strategy"]]
    lines = [f"[InvestPilot] 전략 목표 비중이 바뀌었습니다: {meta['name']} (계좌의 {state['sleeve_pct']:g}%)",
             f"사유: {reason}"]
    for symbol, pct in sorted(targets.items(), key=lambda item: -item[1]):
        before = previous.get(symbol)
        change = f" (이전 {before:g}%)" if before is not None and before != pct else "" if before is not None else " (새로 편입)"
        lines.append(f"- {stock_label(names.get(symbol), symbol)}: {pct:g}%{change}")
    for symbol in sorted(set(previous) - set(targets)):
        lines.append(f"- {stock_label(names.get(symbol), symbol)}: 목표에서 빠짐 (이전 {previous[symbol]:g}%)")
    lines.append("전략 따라가기 자동 주문 위임이 있으면 다음 자동 실행 때 새 목표대로 주문합니다. "
                 "없으면 리밸런싱 화면에서 계획을 만들고 직접 승인해야 주문이 나갑니다.")
    if base_url:
        lines.append(f"{base_url}/rebalance")
    return "\n".join(lines)


# ---------------------------------------------------------------- daily check

async def check(engine, now, run, notify=None, force=False):
    """Refresh the signal (monthly) and the crash rule (daily); rewrite targets when they change.

    `notify(text)` is awaited after a change. Returns the event, or None when nothing changed."""
    state = await run(load, engine)
    if not state["enabled"]:
        return None
    month = now.astimezone(KST).strftime("%Y-%m")
    reasons = []
    if force or not state["signal"] or state["signal"]["month"] != month:
        signal = await strategy_paper.compute_signal(now, need_value=state["strategy"] == "sector_value")
        if state["strategy"] not in signal["weights"]:
            state["error"] = signal["errors"].get(state["strategy"], "신호를 계산하지 못했습니다.")
            await run(store, engine, state)
            return None
        fresh = state["signal"] is None or state["signal"]["month"] != month
        state["signal"] = dict(month=signal["month"], date=signal["date"], computed_at=signal["computed_at"],
                               weights=signal["weights"][state["strategy"]], names=signal["names"],
                               info=signal["info"].get(state["strategy"]))
        reasons.append(f"{month} 월간 신호" if fresh else "신호 다시 계산")
    if state["strategy"] == strategies.CRASH_STRATEGY and await strategy_paper.check_crash(state["crash"], now):
        reasons.append(state["crash"]["reason"])
    state["crash"]["pending"] = False   # the link only rewrites targets; trading waits for approval
    state["checked_at"] = now.isoformat()
    state["error"] = None
    if state["signal"].get("names"):
        await run(rebalance.remember_names, engine, state["signal"]["names"])
    targets = sleeve_targets(current_weights(state), state["sleeve_pct"])
    written, managed = with_exits(targets, state.get("managed") or {}, month)
    # Compare with what the account really targets now: someone may have changed it meanwhile.
    current, _ = await run(rebalance.load, engine)
    if (written == current.targets and current.keep_untargeted and current.band_pct == LINK_BAND
            and not force):
        state.update(written=written, managed=managed)
        await run(store, engine, state)
        return None
    previous = await run(apply_targets, engine, written)
    previous = {s: p for s, p in previous.items() if p}
    reason = " / ".join(reasons) or "연동 설정 변경"
    event = dict(at=now.isoformat(), reason=reason, targets=targets, escaped=state["crash"]["escaped"])
    state.update(targets=targets, written=written, managed=managed, applied_at=now.isoformat())
    state["events"] = ([event] + state["events"])[:EVENT_LIMIT]
    await run(store, engine, state)
    if notify:
        try:
            await notify(message(state, reason, targets, previous, getattr(notify, "base_url", "")))
            event["notified"] = True
        except Exception as exc:  # a failed message must not undo the targets
            log.warning("strategy link notify failed: %s", type(exc).__name__)
    return event


def view(state):
    names = (state.get("signal") or {}).get("names", {})
    return dict(enabled=state["enabled"], strategy=state["strategy"], sleeve_pct=state["sleeve_pct"],
                strategy_name=strategies.STRATEGIES[state["strategy"]]["name"],
                signal=dict(month=state["signal"]["month"], computed_at=state["signal"]["computed_at"],
                            info=state["signal"].get("info")) if state.get("signal") else None,
                crash=state["crash"] if state["strategy"] == strategies.CRASH_STRATEGY else None,
                targets=[dict(symbol=s, name=names.get(s, s), pct=p)
                         for s, p in sorted((state.get("targets") or {}).items(), key=lambda i: -i[1])],
                applied_at=state["applied_at"], checked_at=state["checked_at"], error=state["error"],
                events=state["events"][:10],
                catalog={k: v["name"] for k, v in strategies.STRATEGIES.items()})


class StrategyLinkLoop:
    """Owner account: check the link during KRX sessions while it is enabled."""

    def __init__(self, engine_for, set_user, notify):
        self.engine_for, self.set_user, self.notify = engine_for, set_user, notify

    async def loop(self):
        while True:
            await asyncio.sleep(strategy_paper.paper.interval_minutes() * 60)
            try:
                now = datetime.now(KST)
                if not krx_calendar.clock_window(now):   # targets only; orders check KRX calendar
                    continue
                engine = await asyncio.to_thread(self.engine_for, "owner")
                with self.set_user("owner"):
                    await check(engine, now, asyncio.to_thread, self.notify)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("strategy link loop error: %s", type(exc).__name__)
