"""Is the KRX regular session open for orders right now? Fail closed.

Two sources must agree before a domestic order is sent (real) or filled (paper):
- Toss `GET /api/v1/market-calendar/KR`: today's regular session. Unlike the US calendar the KR
  sessions sit one level deeper, under the KRX+NXT integrated hours:
  `today.date`, `today.integrated.regularMarket.startTime/endTime` (`integrated` is null on a full
  holiday). If it cannot be read, is for another day, or has no regular session today, the market
  counts as closed.
- The built-in KRX table below: weekday holidays and special session hours (late opens such as the
  first session of the year and the CSAT day). A year missing from the table counts as closed, so
  the table has to be extended each December from the KRX notice.

The order window is the overlap of both sessions, ending 10 minutes before the close so the
closing auction (normally 15:20-15:30) is left out, as before.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.live_watch import KST

log = logging.getLogger(__name__)
CALENDAR_PATH = "/api/v1/market-calendar/KR"
REGULAR = (time(9, 0), time(15, 30))
AUCTION = timedelta(minutes=10)

# KRX weekday holidays (stock market closed). 2026: KRX market-operation notices. 2027: the
# public-holiday calendar (KASA 월력요항) as published in Dec 2026; check it against KRX's own notice.
# An extra day here only blocks trading for that day (fail closed); a missing one is still caught
# by the Toss calendar.
HOLIDAYS = {
    2026: {
        "2026-01-01": "신정", "2026-02-16": "설날", "2026-02-17": "설날", "2026-02-18": "설날",
        "2026-03-02": "삼일절 대체공휴일", "2026-05-01": "노동절", "2026-05-05": "어린이날",
        "2026-05-25": "부처님오신날 대체공휴일", "2026-06-03": "전국동시지방선거",
        "2026-08-17": "광복절 대체공휴일", "2026-09-24": "추석", "2026-09-25": "추석",
        "2026-10-05": "개천절 대체공휴일", "2026-10-09": "한글날", "2026-12-25": "성탄절",
        "2026-12-31": "연말 휴장일",
    },
    2027: {
        "2027-01-01": "신정", "2027-02-08": "설날", "2027-02-09": "설날 대체공휴일",
        "2027-03-01": "삼일절", "2027-05-03": "노동절 대체공휴일", "2027-05-05": "어린이날", "2027-05-13": "부처님오신날",
        "2027-07-19": "제헌절 대체공휴일", "2027-08-16": "광복절 대체공휴일", "2027-09-14": "추석", "2027-09-15": "추석", "2027-09-16": "추석",
        "2027-10-04": "개천절 대체공휴일", "2027-10-11": "한글날 대체공휴일",
        "2027-12-27": "성탄절 대체공휴일", "2027-12-31": "연말 휴장일",
    },
}
# KRX special regular-session hours (open, close).
SPECIAL = {
    "2026-01-02": (time(10, 0), time(15, 30)),    # first session of the year
    "2026-11-19": (time(10, 0), time(16, 30)),    # CSAT (수능)
    "2027-01-04": (time(10, 0), time(15, 30)),    # first session of the year
}


def clock_window(now):
    """Clock-only pre-filter (weekday 09:00-15:20 KST) for loops deciding when to look.
    It knows no holidays: sending or filling needs `session`."""
    local = now.astimezone(KST)
    minutes = local.hour * 60 + local.minute
    return local.weekday() < 5 and 9 * 60 <= minutes < 15 * 60 + 20


@dataclass(frozen=True)
class Session:
    open: bool
    reason: str | None = None


UNREADABLE = "국내 장 운영 일정을 확인하지 못해"


def unreadable(detail):
    return Session(False, f"{UNREADABLE} 주문하지 않습니다({detail}).")


def toss_window(calendar, day):
    """(start, end) of today's regular session per Toss, 'closed', or None when unreadable."""
    if not isinstance(calendar, dict) or "today" not in calendar:
        return None
    today = calendar["today"]
    if today is None:
        return "closed"
    if not isinstance(today, dict) or str(today.get("date")) != day.isoformat():
        return None
    if "integrated" not in today:
        return None     # not the KR shape (e.g. a US-style flat `regularMarket`): unreadable
    hours = today["integrated"]
    if hours is None:
        return "closed"
    if not isinstance(hours, dict):
        return None
    regular = hours.get("regularMarket")
    if regular is None:
        return "closed"
    try:
        start = datetime.fromisoformat(regular["startTime"])
        end = datetime.fromisoformat(regular["endTime"])
    except (KeyError, TypeError, ValueError):
        return None
    if not start.tzinfo or not end.tzinfo or start.astimezone(KST).date() != day or end <= start:
        return None
    return start, end


def session(calendar, now):
    """Session state for domestic orders at `now`, from a Toss KR calendar response (or None)."""
    local = now.astimezone(KST)
    day = local.date()
    if day.year not in HOLIDAYS:
        return Session(False, f"{day.year}년 KRX 휴장일 표가 없어 거래일인지 확인할 수 없습니다.")
    if local.weekday() >= 5:
        return Session(False, "주말이라 국내 장이 열리지 않습니다.")
    holiday = HOLIDAYS[day.year].get(day.isoformat())
    if holiday:
        return Session(False, f"KRX 휴장일({holiday})입니다.")
    toss = toss_window(calendar, day)
    if toss is None:
        return unreadable("토스 장 운영 일정 응답 없음 또는 형식 다름")
    if toss == "closed":
        return Session(False, "토스 장 운영 일정상 오늘은 국내 휴장입니다.")
    krx_open, krx_close = SPECIAL.get(day.isoformat(), REGULAR)
    start = max(datetime.combine(day, krx_open, KST), toss[0].astimezone(KST))
    close = min(datetime.combine(day, krx_close, KST), toss[1].astimezone(KST))
    end = close - AUCTION
    if start <= local < end:
        return Session(True)
    return Session(False, f"국내 정규장({start:%H:%M}~{end:%H:%M}, 종가 단일가 제외) 중에만 주문할 수 있습니다.")


async def kr_session(broker, now):
    """Read Toss's KR calendar (read-only) and decide. Any failure blocks domestic orders."""
    try:
        async with asyncio.timeout(10):
            calendar = await broker.read(CALENDAR_PATH)
    except Exception as exc:
        log.info("KR market calendar read failed: %s", type(exc).__name__)
        return unreadable("조회 실패")
    return session(calendar, now)


CLOSED = Session(False, "국내 장 운영 일정을 확인하지 않았습니다.")
