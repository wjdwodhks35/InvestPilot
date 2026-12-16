"""Price movements and review levels for the signed-in account's holdings."""

from datetime import timedelta
from decimal import Decimal

from app.alerts import review_events
from app.live_watch import KST
from app.watch_market import US_ZONE, completed_daily_bars, timestamp

MOVE_PERCENT = 5
MAX_QUOTE_AGE = timedelta(days=4)


def session_change(price, quote_at, currency, candles):
    zone = KST if currency == "KRW" else US_ZONE
    session = quote_at.astimezone(zone).date()
    # The current quote's own daily candle is excluded, including on weekends.
    completed = completed_daily_bars(candles, currency, quote_at)
    if not completed:
        return None
    previous = max(completed)
    if (session - previous).days > MAX_QUOTE_AGE.days:
        return None
    return (Decimal(str(price)) / completed[previous][2] - 1) * 100


def dashboard_signals(rows, candles, now, near_percent):
    groups = {kind: [] for kind in ("up", "down", "exit", "target")}
    quote_count = movement_count = 0
    review_counts = {"exit": 0, "target": 0}
    for row in rows:
        if row["group"] != "holding":
            continue
        price = row["price"]
        at = timestamp(row["at"])
        if not price or not at or not timedelta(minutes=-1) <= now - at <= MAX_QUOTE_AGE:
            continue
        code, currency = row["symbol"], row["currency"]
        zone = KST if currency == "KRW" else US_ZONE
        session = at.astimezone(zone).date().isoformat()
        if (row.get("level") or {}).get("as_of", "") > session:
            continue
        quote_count += 1
        base = {"symbol": code, "name": row["name"], "price": price, "currency": currency,
                "quote_at": at.isoformat(), "session": session}
        change = session_change(price, at, currency, candles.get(code, (None, {}))[1])
        if change is not None:
            movement_count += 1
            if abs(change) >= MOVE_PERCENT:
                groups["up" if change > 0 else "down"].append({**base, "change": round(float(change), 2)})
        if row["rule"].get("exit") or row.get("sell_review_price"):
            review_counts["exit"] += 1
        if row.get("sell_target_price"):
            review_counts["target"] += 1
        for event in review_events(row, price, row["rule"], near_percent):
            groups[event["kind"]].append({**base, **event})
    for movement in ("up", "down"):
        groups[movement].sort(key=lambda row: (-abs(row["change"]), row["symbol"]))
    for kind in ("exit", "target"):
        groups[kind].sort(key=lambda row: (not row["reached"], abs(row["gap"]), row["symbol"]))
    return {"groups": groups, "quote_count": quote_count, "movement_count": movement_count, "review_counts": review_counts}
