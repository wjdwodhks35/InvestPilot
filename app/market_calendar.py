"""Verified US release dates, expressed in the issuer's Eastern time zone."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
FED = "https://www.federalreserve.gov/newsevents/2026-december.htm"
CPI = "https://www.bls.gov/schedule/news_release/cpi.htm"
JOBS = "https://www.bls.gov/schedule/news_release/empsit.htm"
PCE = "https://www.bea.gov/news/2026/personal-income-and-outlays-october-2026"
RELEASES = (
    ("2026-12-09T14:00", "FOMC 금리 결정", "기준금리와 내년 금리 전망을 확인하는 일정입니다.", "미 연준", FED),
    ("2026-12-09T14:30", "FOMC 기자회견", "연준 의장이 금리 결정 배경과 통화정책 전망을 설명합니다.", "미 연준", FED),
    ("2026-12-10T08:30", "미국 11월 소비자물가 (CPI)", "상품과 서비스 가격 변화를 발표합니다.", "미 노동통계국", CPI),
    ("2026-12-23T08:30", "미국 11월 개인소비지출 물가 (PCE)", "연준이 정책 판단에 참고하는 물가 지표입니다.", "미 경제분석국", PCE),
    ("2027-01-08T08:30", "미국 12월 고용보고서", "비농업 고용·실업률·임금을 발표합니다.", "미 노동통계국", JOBS),
    ("2027-01-13T08:30", "미국 12월 소비자물가 (CPI)", "상품과 서비스 가격 변화를 발표합니다.", "미 노동통계국", CPI),
    ("2027-02-05T08:30", "미국 1월 고용보고서", "비농업 고용·실업률·임금을 발표합니다.", "미 노동통계국", JOBS),
    ("2027-02-11T08:30", "미국 1월 소비자물가 (CPI)", "상품과 서비스 가격 변화를 발표합니다.", "미 노동통계국", CPI),
)


def market_events(now: datetime) -> list[dict]:
    events = []
    for local_time, title, summary, source, url in RELEASES:
        at = datetime.fromisoformat(local_time).replace(tzinfo=ET)
        if now - timedelta(hours=24) <= at:
            events.append(dict(at=at.isoformat(), upcoming=at >= now, title=title, summary=summary, source=source, url=url))
    return events
