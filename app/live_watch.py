"""Read-only price rules evaluated on completed five-minute trade bars."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field, model_validator

WATCH = {
    "005930": "삼성전자",
    "353200": "대덕전자",
    "007660": "이수페타시스",
    "103590": "일진전기",
}
KST = timezone(timedelta(hours=9))
BAR_SECONDS = 300
HISTORY_LIMIT = 40


class WatchRule(BaseModel):
    entry: int | None = Field(default=None, gt=0, le=100_000_000)
    exit: int | None = Field(default=None, gt=0, le=100_000_000)
    held: bool = False

    @model_validator(mode="after")
    def validate_levels(self):
        if self.entry is not None and self.exit is not None and self.exit >= self.entry:
            raise ValueError("축소 확인 가격은 매수 확인 가격보다 낮아야 합니다.")
        return self


def read_setting(connection, key, default):
    row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def write_setting(connection, key, value):
    connection.execute(
        "INSERT INTO settings(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


@dataclass
class Bar:
    bucket: int
    close: int
    volume: int

    @property
    def end(self):
        return datetime.fromtimestamp((self.bucket + 1) * BAR_SECONDS, timezone.utc)


@dataclass
class Instrument:
    at: datetime
    current: Bar
    current_is_complete: bool = False
    previous: Bar | None = None
    signal: dict | None = None


def regular_hours(at):
    local = at.astimezone(KST)
    return local.weekday() < 5 and 540 <= local.hour * 60 + local.minute < 930


def evaluate(rule, previous, bar):
    if rule.held:
        if rule.exit is None:
            return "wait", "보유 종목의 축소 확인 가격을 설정하세요."
        if bar.close <= rule.exit:
            return "reduce", "완료 5분봉이 축소 확인 가격 이하에서 마감했습니다."
        return "hold", "보유 중이며 축소 조건에 아직 해당하지 않습니다."
    if rule.entry is None:
        return "wait", "매수 확인 가격을 설정하세요."
    if previous.close < rule.entry <= bar.close and bar.volume > previous.volume:
        return "buy", "완료 5분봉이 매수 확인 가격을 회복하고 직전 봉보다 거래량이 늘었습니다."
    return "wait", "가격 회복과 거래량 증가가 함께 확인되면 매수를 검토합니다."


class LiveWatch:
    def __init__(self):
        self.instruments: dict[str, Instrument] = {}

    def reset(self):
        self.instruments.clear()

    def trade(self, engine, symbol, price, volume, at):
        if not regular_hours(at):
            return
        bucket = int(at.timestamp()) // BAR_SECONDS
        state = self.instruments.get(symbol)
        if state is None:
            self.instruments[symbol] = Instrument(at, Bar(bucket, price, volume))
            return
        if at < state.at:
            return
        state.at = at
        if bucket == state.current.bucket:
            state.current.close = price
            state.current.volume += volume
            return

        previous = state.previous
        completed = state.current
        continuous = bucket == completed.bucket + 1
        usable = continuous and state.current_is_complete
        state.current = Bar(bucket, price, volume)
        state.current_is_complete = continuous
        state.previous = completed if usable else None
        state.signal = None
        if not usable or previous is None or previous.bucket + 1 != completed.bucket:
            return

        with engine.db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rule_key = f"live_watch_rule:{symbol}"
            stored = read_setting(connection, rule_key, None)
            start = datetime.fromtimestamp(completed.bucket * BAR_SECONDS, timezone.utc)
            if not stored or datetime.fromisoformat(stored["at"]) > start:
                return
            rule = WatchRule.model_validate(stored["rule"])
            action, reason = evaluate(rule, previous, completed)
            signal = {
                "symbol": symbol,
                "action": action,
                "reason": reason,
                "at": completed.end.isoformat(),
                "price": completed.close,
                "volume": completed.volume,
                "previous_volume": previous.volume,
                "rule_at": stored["at"],
            }
            key = f"live_watch_history:{symbol}"
            history = read_setting(connection, key, [])
            if (
                not history
                or history[0]["action"] != action
                or history[0]["rule_at"] != stored["at"]
            ):
                write_setting(connection, key, [signal, *history[:HISTORY_LIMIT - 1]])
        state.signal = signal

    def snapshot(self, engine, connected, now):
        rows = []
        with engine.db() as connection:
            for symbol, name in WATCH.items():
                stored = read_setting(connection, f"live_watch_rule:{symbol}", None)
                history = read_setting(connection, f"live_watch_history:{symbol}", [])
                state = self.instruments.get(symbol)
                age = (now - state.at).total_seconds() if state else float("inf")
                fresh = connected and regular_hours(now) and -5 <= age <= 60
                rule = stored["rule"] if stored else WatchRule().model_dump()
                signal = state.signal if fresh and state and stored else None
                if signal and signal["rule_at"] != stored["at"]:
                    signal = None
                if signal is None:
                    reason = "최근 60초 이내 실시간 체결이 없습니다."
                    if not regular_hours(now):
                        reason = "정규장 시간 범위 밖입니다."
                    if fresh:
                        reason = (
                            "보유 여부와 확인 가격을 설정하세요."
                            if not stored
                            else "설정 후 연속으로 완료된 5분봉을 수집하고 있습니다."
                        )
                    action = "wait" if fresh else "unavailable"
                    signal = {"action": action, "reason": reason}
                rows.append({
                    "symbol": symbol,
                    "name": name,
                    "price": state.current.close if state else None,
                    "at": state.at.isoformat() if state else None,
                    "fresh": fresh,
                    "rule": rule,
                    "signal": signal,
                    "history": history,
                })
        return rows


def save_rule(engine, symbol, rule, now):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        write_setting(
            connection,
            f"live_watch_rule:{symbol}",
            {"rule": rule.model_dump(), "at": now.isoformat()},
        )
