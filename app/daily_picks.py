"""오늘의 추천 종목: a read-only Telegram summary of what the strategies favor today.

Built from the strategy rules already used for the paper accounts and the real-account link
(app.strategies), never from a new model:
- sector momentum: today's ranking of the 14 KRX sector ETFs by the mean 3/6/12-month return,
  from the previous close (Naver daily bars, the same source as the monthly signal), and market
  breadth (share above their 200-day average), which sets how much the balanced strategy invests;
- the strategy the real account follows (strategy link): its current account targets and the
  crash rule state, i.e. what the account actually holds toward;
- value+quality top 10 from this month's stored signal, when one was computed.

Sent once each KRX weekday morning to the registered chat, and on demand with /picks.
Nothing here reads the account, writes targets, or touches orders.
"""

import asyncio
import html
import logging
import os
from datetime import datetime, time

import httpx

from app import krx_calendar, strategies, strategy_data, strategy_link, strategy_paper
from app.live_watch import KST, read_setting, write_setting

log = logging.getLogger(__name__)
SENT_KEY = "telegram_daily_picks"
SEND_FROM, SEND_UNTIL = time(8, 40), time(12, 0)   # KST; before the 09:00 open
CHECK_SECONDS = 60
TOP = 3   # candidates shown per list (user asked for the best 3 only)
WEEKDAYS = "월화수목금토일"
_cache = {}   # KST date -> today's sector ranking (one Naver fetch per day)


def enabled():
    return os.getenv("INVESTPILOT_DAILY_PICKS", "true").lower() != "false"


def label(names, symbol):
    return html.unescape(names.get(symbol) or strategies.NAMES.get(symbol) or symbol)


def pct(value, digits=1):
    return f"{value * 100:+.{digits}f}%"


# ---------------------------------------------------------------- data

def ranking(history):
    """Eligible sector ETFs by momentum score, best first: (code, score, above 200-day average)."""
    rows = []
    for code in strategies.eligible(history):
        value = strategies.score(history[code])
        if value is not None:
            series = history[code]
            rows.append((code, value, series[-1] >= sum(series[-200:]) / 200))
    return sorted(rows, key=lambda r: (-r[1], r[0]))


async def sector_today(now):
    day = now.astimezone(KST).date()
    if day in _cache:
        return _cache[day]
    async with httpx.AsyncClient() as client:
        history, names = await strategy_data.etf_history(strategy_paper.make_naver(client), day.strftime("%Y%m%d"))
    rows = ranking(history)
    if not rows:
        raise strategy_data.DataError("섹터 ETF 가격 이력이 부족합니다.")
    data = dict(rows=rows, breadth=strategies.breadth(history), names={**strategies.NAMES, **names})
    _cache.clear()
    _cache[day] = data
    return data


def stored(engine):
    """The real-account link and this month's paper-strategy signal (value picks), as saved."""
    link = strategy_link.load(engine)
    paper = strategy_paper.load(engine)
    return link, (paper or {}).get("signal")


# ---------------------------------------------------------------- message

def build(now, sector, link, signal, base_url="", sector_error=None):
    local = now.astimezone(KST)
    month = local.strftime("%Y-%m")
    names = {**strategies.NAMES, **((signal or {}).get("names") or {}),
             **((link.get("signal") or {}).get("names") or {}), **((sector or {}).get("names") or {})}
    lines = [f"[오늘의 추천 종목] {local.month}월 {local.day}일({WEEKDAYS[local.weekday()]}) · 전일 종가 기준",
             "InvestPilot 전략 규칙으로 고른 참고용 목록입니다. 주문은 만들거나 보내지 않습니다."]

    lines += ["", f"📈 섹터 모멘텀 상위 {TOP} (3·6·12개월 평균 수익률)"]
    if sector:
        for rank, (code, value, above) in enumerate(sector["rows"][:TOP], start=1):
            lines.append(f"{rank}. {label(names, code)} ({code}) {pct(value)}"
                         f"{'' if above else ' · 200일선 아래'}")
        breadth = sector["breadth"] or 0
        above = sum(1 for row in sector["rows"] if row[2])
        lines.append(f"시장 폭 {breadth * 100:.0f}% ({len(sector['rows'])}개 중 {above}개가 200일선 위): "
                     f"균형형 기준 주식 {breadth * 100:.0f}%, 나머지 {100 - breadth * 100:.0f}%는 국고채")
    else:
        lines.append(f"⚠ 오늘 순위를 계산하지 못했습니다: {sector_error or '가격을 받지 못했습니다.'}")

    lines += [""]
    if link.get("enabled") and link.get("targets"):
        meta = strategies.STRATEGIES[link["strategy"]]
        lines.append(f"🧭 실계좌가 따르는 전략: {meta['name']} (계좌의 {link['sleeve_pct']:g}%)")
        for symbol, target in sorted(link["targets"].items(), key=lambda item: -item[1]):
            lines.append(f"- {label(names, symbol)} ({symbol}) 목표 {target:g}%")
        crash = link.get("crash") or {}
        if link["strategy"] == strategies.CRASH_STRATEGY:
            lines.append("급락 규칙: " + ("대피 중 (국내 위험자산을 국고채로 옮김)" if crash.get("escaped") else "정상"))
        held = set((link.get("signal") or {}).get("info", {}).get("sectors") or [])
        if sector and held:
            new = [code for code, _, _ in sector["rows"][:TOP] if code not in held]
            if new:
                lines.append(f"오늘 상위권에 새로 든 섹터: {', '.join(label(names, c) for c in new)}. "
                             "실계좌 목표는 다음 달 첫 거래일 신호에서 바뀝니다.")
    elif link.get("enabled"):
        lines.append("🧭 실계좌 전략 연동이 켜져 있지만 아직 목표를 계산하지 않았습니다.")
    else:
        lines.append("🧭 실계좌 전략 연동이 꺼져 있습니다. 리밸런싱 화면에서 켤 수 있습니다.")

    info = ((signal or {}).get("info") or {}).get("sector_value") or {}
    picks = (info.get("value") or [])[:TOP]
    if picks and (signal or {}).get("month") == month:
        lines += ["", f"💎 가치+퀄리티 상위 {len(picks)} (이번 달 신호, {signal['date']} 계산)"]
        for rank, pick in enumerate(picks, start=1):
            lines.append(f"{rank}. {html.unescape(pick['name'])} ({pick['code']}) "
                         f"PER {pick['per']:g} · PBR {pick['pbr']:g} · ROE {pick['roe']:g}%")

    if base_url:
        lines += ["", f"{base_url}/allocation"]
    return "\n".join(lines)


async def report(engine, now, base_url=""):
    sector, error = None, None
    try:
        sector = await sector_today(now)
    except (strategy_data.DataError, httpx.HTTPError, ValueError, KeyError) as exc:
        error = str(exc) if isinstance(exc, strategy_data.DataError) else "가격을 받지 못했습니다."
    link, signal = await asyncio.to_thread(stored, engine)
    return build(now, sector, link, signal, base_url, error)


# ---------------------------------------------------------------- morning push

def due(now):
    """A KRX weekday morning (built-in holiday table) between SEND_FROM and SEND_UNTIL."""
    local = now.astimezone(KST)
    day = local.date().isoformat()
    holidays = krx_calendar.HOLIDAYS.get(local.year, {})
    return local.weekday() < 5 and day not in holidays and SEND_FROM <= local.time() < SEND_UNTIL


def claim(engine, day):
    """Mark today's message as sent; False if it already was."""
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if read_setting(connection, SENT_KEY, {}).get("date") == day:
            return False
        write_setting(connection, SENT_KEY, {"date": day})
        return True


def release(engine, day):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if read_setting(connection, SENT_KEY, {}).get("date") == day:
            write_setting(connection, SENT_KEY, {})


async def send_if_due(monitor, engine, now, send):
    """Send today's message once. `send(text)` raises on failure, which frees the day for a retry."""
    if not enabled() or not monitor.alerts_enabled or not due(now):
        return False
    day = now.astimezone(KST).date().isoformat()
    if not await asyncio.to_thread(claim, engine, day):
        return False
    try:
        await send(await report(engine, now, monitor.base_url))
    except Exception:
        await asyncio.to_thread(release, engine, day)
        raise
    return True


class DailyPicksLoop:
    def __init__(self, monitor, engine_for, set_user, send):
        self.monitor, self.engine_for, self.set_user, self.send = monitor, engine_for, set_user, send

    async def loop(self):
        while True:
            await asyncio.sleep(CHECK_SECONDS)
            try:
                engine = await asyncio.to_thread(self.engine_for, "owner")
                with self.set_user("owner"):
                    await send_if_due(self.monitor, engine, datetime.now(KST), self.send)
            except asyncio.CancelledError:
                raise
            except Exception as exc:   # never log the request URL: it contains the bot token
                log.warning("daily picks failed: %s", type(exc).__name__)
