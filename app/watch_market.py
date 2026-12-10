"""Account holdings and a technical shortlist from Toss read-only market data."""

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from math import ceil, floor
from zoneinfo import ZoneInfo

import httpx

from app import market_flow
from app.live_watch import KST
from app.portfolio import amount

US_ZONE = ZoneInfo("America/New_York")
CANDIDATE_POOL = 15
CANDIDATE_COUNT = 5
CANDIDATE_MAX_DISTANCE = 10
CANDLE_TTL = timedelta(minutes=20)
WATCH_REFRESH_SECONDS = 120
HOLDING_EXIT_BUFFER = 0.02
HOLDING_EXTENDED_DISTANCE = 10
FLOW_FALLBACK = "수급 데이터를 아직 받지 못해 거래대금 상위 종목에서 후보를 찾았습니다."


def market_symbol(symbol, currency):
    if currency not in ("KRW", "USD") or not isinstance(symbol, str):
        return False
    return bool(re.fullmatch(r"[0-9A-Z]{6}" if currency == "KRW" else r"[A-Z][A-Z0-9.-]{0,11}", symbol))


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def completed_daily_bars(response, currency, now):
    """Use prior completed daily bars. Today is excluded even after market close."""
    local_date = now.astimezone(KST if currency == "KRW" else US_ZONE).date()
    by_date = {}
    for row in response.get("candles", []):
        at = timestamp(row.get("timestamp"))
        if not at or row.get("currency") != currency:
            continue
        day = at.astimezone(KST if currency == "KRW" else US_ZONE).date()
        if day >= local_date or day in by_date:
            continue
        low, high, close = (amount(row.get(key)) for key in ("lowPrice", "highPrice", "closePrice"))
        if low and high and close and low <= close <= high:
            by_date[day] = (low, high, close)
    return by_date


def position_level(response, price, currency, now):
    by_date = completed_daily_bars(response, currency, now)
    days = sorted(by_date)[-60:]
    if not days:
        return None
    candles = [by_date[day] for day in days]
    closes = [row[2] for row in candles]
    ma20 = sum(closes[-20:]) / 20 if len(candles) >= 20 else None
    lower = min(row[0] for row in candles)
    upper = max(row[1] for row in candles)
    distance = (price / ma20 - 1) * 100 if price and ma20 else None
    range_percent = (price - lower) / (upper - lower) * 100 if price and upper > lower else None
    return {
        "as_of": days[-1].isoformat(),
        "sessions": len(days),
        "close": float(closes[-1]),
        "low": float(lower),
        "high": float(upper),
        "range_percent": round(float(range_percent), 1) if range_percent is not None else None,
        "ma20": round(float(ma20), 2) if ma20 else None,
        "distance20": round(float(distance), 2) if distance is not None else None,
        "return20": round(float((closes[-1] / closes[-21] - 1) * 100), 2) if len(closes) >= 21 else None,
    }


def holdings_rows(payload):
    rows = {}
    for item in (payload or {}).get("items", []):
        code, currency = item.get("symbol"), item.get("currency")
        if not market_symbol(code, currency) or not amount(item.get("quantity")):
            continue
        rows[code] = item
    return rows


def watch_row(item, group, quote, candles, now):
    quote_at = timestamp(quote.get("timestamp"))
    snapshot_price = amount(item.get("lastPrice"))
    observed = amount(quote.get("lastPrice"))
    price = observed if observed and quote_at else snapshot_price
    cost = amount(item.get("averagePurchasePrice"))
    row = {
        "symbol": item["symbol"],
        "name": item.get("name") or item["symbol"],
        "group": group,
        "currency": item["currency"],
        "quantity": item.get("quantity"),
        "average": float(cost) if cost else None,
        "price": float(price) if price else None,
        "quote_at": quote_at.isoformat() if observed and quote_at else None,
        "return_pct": round(float((price / cost - 1) * 100), 2) if price and cost else None,
        "level": position_level(candles, price, item["currency"], now) if candles else None,
    }
    if item.get("market"):
        row["market"] = item["market"]
    return row


def holding_assessment(row, now, *, holdings_current):
    """Classify price risk using the same observations shown on the holding card."""
    def result(status, reason):
        return {"status": status, "reason": reason}

    if not holdings_current:
        return result("unavailable", "보유내역을 다시 조회하세요.")
    if row["signal"]["action"] == "reduce":
        return result("risk", "완료 5분봉이 저장한 매도 검토 기준가 이하에서 마감했습니다.")

    price, quote_at = row["price"], timestamp(row["at"])
    if not price or not quote_at or not timedelta(minutes=-1) <= now - quote_at <= timedelta(days=4):
        return result("unavailable", "시각을 확인할 수 있는 최근 시세가 필요합니다.")

    exit_price = row["rule"]["exit"]
    if exit_price and price <= exit_price:
        return result("caution", "조회 가격이 저장한 매도 검토 기준가 이하입니다. 완료 5분봉을 확인하세요.")

    level = row["level"]
    zone = KST if row["currency"] == "KRW" else US_ZONE
    if not level or not level.get("ma20") or level.get("return20") is None:
        return result("unavailable", "20거래일 추세를 계산할 일봉이 부족합니다.")
    daily_at = date.fromisoformat(level["as_of"])
    if (now.astimezone(zone).date() - daily_at).days > 7 or quote_at.astimezone(zone).date() < daily_at:
        return result("unavailable", "시세 또는 일봉을 갱신한 뒤 다시 확인하세요.")

    if price < level["low"]:
        return result("risk", f"조회 가격이 최근 {level['sessions']}거래일 저점 아래입니다.")
    distance = level["distance20"]
    trend = level["return20"]
    if distance < 0 and trend < 0:
        return result("risk", "20일선 아래에 있고 최근 20거래일 수익률도 음수입니다.")
    if exit_price and (price - exit_price) / exit_price <= HOLDING_EXIT_BUFFER:
        return result("caution", "조회 가격이 저장한 매도 검토 기준가보다 2% 이내로 높습니다.")
    flow = row.get("flow")
    if flow and flow["sell_streak"] >= market_flow.SELL_STREAK and distance < 0:
        return result("caution", f"외국인·기관이 {flow['sell_streak']}거래일 연속 순매도했고 20일선 아래입니다.")
    if distance >= HOLDING_EXTENDED_DISTANCE:
        return result("caution", "20일선보다 10% 이상 높아 단기 되돌림을 살펴볼 구간입니다.")
    if distance > 0 and trend > 0:
        return result("favorable", "20일선 위에 있고 최근 20거래일 수익률도 양수입니다.")
    return result("neutral", "20일선과 최근 20거래일 수익률에서 같은 방향의 신호가 확인되지 않습니다.")


def reference_price(value, currency):
    decimals = 100 if currency == "USD" else 1
    return floor(Decimal(str(value)) * decimals) / decimals if decimals > 1 else floor(value)


def sell_review_price(row, now):
    """Choose the downside line from the last completed close, before price moves."""
    level = row.get("level")
    currency = row.get("currency", "KRW")
    local_day = now.astimezone(KST if currency == "KRW" else US_ZONE).date()
    if not level or not row.get("price") or not 0 < (local_day - date.fromisoformat(level["as_of"])).days <= 7:
        return None
    average, low = level.get("ma20"), level.get("low")
    if average and level["close"] > average:
        price, basis = average, "20일선 이탈 확인"
    else:
        price, basis = low, f"최근 {level['sessions']}거래일 저점 이탈 확인"
    if price and (reference := reference_price(price, currency)) > 0:
        return {"price": reference, "basis": basis, "as_of": level["as_of"]}
    return None


def sell_target_price(row, now):
    """Use the completed daily high even while the quote is approaching or past it."""
    level = row.get("level")
    currency = row.get("currency", "KRW")
    local_day = now.astimezone(KST if currency == "KRW" else US_ZONE).date()
    if not level or not row.get("price") or not 0 < (local_day - date.fromisoformat(level["as_of"])).days <= 7:
        return None
    high = level.get("high")
    if high and (reference := reference_price(high, currency)) > 0:
        return {"price": reference, "basis": f"최근 {level['sessions']}거래일 고점", "as_of": level["as_of"]}
    return None


def select_candidates(rows, now):
    qualified = []
    for row in rows:
        level = row["level"]
        if not level or (now.astimezone(KST).date() - date.fromisoformat(level["as_of"])).days > 7:
            continue
        distance = level["distance20"]
        trend = level["return20"]
        quote_at = timestamp(row["quote_at"])
        if (
            quote_at and -60 <= (now - quote_at).total_seconds() <= 4 * 86400
            and distance is not None and trend is not None and 0 <= distance <= CANDIDATE_MAX_DISTANCE and trend > 0
        ):
            average = Decimal(str(level["ma20"]))
            lower = ceil(average)
            upper = floor(average * (1 + Decimal(CANDIDATE_MAX_DISTANCE) / 100))
            if 0 < lower <= upper:
                row["buy_review_range"] = {"lower": lower, "upper": upper}
            row["selection_reason"] = f"20일선 위 0~{CANDIDATE_MAX_DISTANCE}% · 최근 20거래일 상승"
            if row.get("flow"):
                row["selection_reason"] = market_flow.flow_reason(row["flow"]) + " · " + row["selection_reason"]
            qualified.append(row)
    # Flow candidates come pre-ranked by foreign + institution buying and trading value growth.
    qualified.sort(key=lambda row: (-(row.get("flow") or {}).get("score", 0), -row["level"]["return20"], row["symbol"]))
    return qualified[:CANDIDATE_COUNT]


async def refresh_watch(broker, now, flow=None):
    errors = {}
    flow = market_flow.scanner if flow is None else flow
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        async def read(path, *, account=False, params=None):
            return await broker.read(path, account=account, client=client, params=params)

        flow_pool = flow.candidates(now)

        async def ranking_request():
            if flow_pool is not None:
                return {"rankedAt": now.isoformat(), "rankings": [
                    {"symbol": row["symbol"], "currency": "KRW"} for row in flow_pool]}
            return await read("/api/v1/rankings", params={
                "type": "MARKET_TRADING_AMOUNT", "marketCountry": "KR", "duration": "1d",
                "count": CANDIDATE_POOL, "excludeInvestmentCaution": "true",
            })

        # Failures are isolated: a watch scan can run even if account permissions are missing.
        holdings, ranking = await asyncio.gather(
            read("/api/v1/holdings", account=True), ranking_request(), return_exceptions=True,
        )
        if isinstance(holdings, Exception):
            errors["holdings"] = "보유종목 조회 실패 · 마지막 확인 내용이 있으면 표시합니다."
            holdings = broker.holdings
        else:
            broker.holdings = holdings
            broker.watch_holdings_at = now.isoformat()
        positions = holdings_rows(holdings)
        flow.poll(now, [code for code, item in positions.items() if item["currency"] == "KRW"])
        if flow_pool is None and flow.configured() and flow.error:
            errors["flow"] = FLOW_FALLBACK
        pool = {}
        ranked = None
        if isinstance(ranking, Exception):
            errors["candidates"] = "거래대금 순위를 조회하지 못했습니다."
        else:
            ranked_at = timestamp(ranking.get("rankedAt"))
            if ranked_at and timedelta(seconds=-60) <= now - ranked_at <= timedelta(days=7):
                ranked = len(ranking["rankings"])
                pool = {
                    row["symbol"]: row for row in ranking["rankings"]
                    if market_symbol(row.get("symbol"), "KRW") and row.get("currency") == "KRW"
                    and row["symbol"] not in positions
                }
        if pool:
            try:
                stocks = await read("/api/v1/stocks", params={"symbols": ",".join(pool)})
                pool = {
                    s["symbol"]: s for s in stocks if s.get("symbol") in pool
                    and s.get("status") == "ACTIVE" and s.get("securityType") == "STOCK"
                    and s.get("isCommonShare") is True
                    and s.get("market") in ("KOSPI", "KOSDAQ")
                    and not any((s.get("koreanMarketDetail") or {}).get(key)
                                for key in ("liquidationTrading", "krxTradingSuspended"))
                }
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                errors["candidates"] = "후보의 종목 정보를 확인하지 못했습니다."
                pool = {}

        universe = {**positions, **pool}
        symbols = list(universe)
        quotes = {}
        for offset in range(0, len(symbols), 200):
            try:
                values = await read("/api/v1/prices", params={
                    "symbols": ",".join(symbols[offset:offset + 200]),
                })
                for q in values:
                    code = q.get("symbol")
                    at = timestamp(q.get("timestamp"))
                    if (code in universe and q.get("currency") == universe[code]["currency"]
                            and at and -60 <= (now - at).total_seconds() <= 7 * 86400):
                        quotes[code] = q
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                errors["prices"] = "일부 현재가를 가져오지 못했습니다."

        # Bound in-flight work and keep recent completed candles across refreshes.
        broker.watch_candles = {
            key: value for key, value in broker.watch_candles.items()
            if key in universe and now - value[0] < CANDLE_TTL
        }
        semaphore = asyncio.Semaphore(3)
        launch = asyncio.Lock()

        async def candles_for(symbol):
            async with semaphore:
                try:
                    async with launch:
                        await asyncio.sleep(0.25)
                    candles = await read("/api/v1/candles", params={
                        "symbol": symbol, "interval": "1d", "count": 65, "adjusted": "true",
                    })
                    broker.watch_candles[symbol] = (now, candles)
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    errors["levels"] = "일부 종목의 일봉을 조회하지 못했습니다."

        try:
            async with asyncio.timeout(22):
                await asyncio.gather(*(
                    candles_for(symbol) for symbol in symbols if symbol not in broker.watch_candles
                ))
        except TimeoutError:
            errors["levels"] = "일부 종목의 일봉 조회가 지연됐습니다. 다음 갱신 때 이어서 조회합니다."

    flows = {row["symbol"]: row["flow"] for row in flow_pool or []}

    def make(row, group):
        symbol = row["symbol"]
        made = watch_row(row, group, quotes.get(symbol, {}), broker.watch_candles.get(symbol, (None, None))[1], now)
        made["flow"] = flows.get(symbol) if group == "candidate" else (
            flow.flow(symbol, now) if made["currency"] == "KRW" else None)
        return made

    rows = [make(row, "holding") for row in positions.values()]
    for row in rows:
        row["sell_review_price"] = sell_review_price(row, now)
        row["sell_target_price"] = sell_target_price(row, now)
    pool_rows = [make(row, "candidate") for row in pool.values()]
    selected = select_candidates(pool_rows, now)
    rows.extend(selected)
    broker.set_watch_symbols([
        row["symbol"] for row in rows if row["currency"] == "KRW" and row["symbol"].isdigit()
    ])
    for row in rows:
        row["stream_supported"] = row["symbol"] in broker.watch_symbols
    broker.watch_data = {
        "items": rows, "errors": errors, "holdings_at": broker.watch_holdings_at, "at": now.isoformat(),
        # Scan coverage for the Telegram candidate report: ranked rows, eligible stocks, missing daily bars.
        "scan": {"pool": CANDIDATE_POOL, "ranked": ranked, "eligible": len(pool_rows),
                 "no_level": sum(1 for row in pool_rows if not row["level"]), "passed": len(selected)},
        "candidate_source": "flow" if flow_pool is not None else "ranking",
    }
    return broker.watch_data


def watch_holdings_current(data, now):
    at = timestamp(data["holdings_at"])
    return "holdings" not in data["errors"] and at is not None and -60 <= (now - at).total_seconds() <= 600


async def refresh_watch_if_due(account):
    broker = account["broker"]
    async with account["lock"]:
        now = datetime.now(timezone.utc)
        previous = timestamp(broker.watch_data["at"])
        if not previous or (now - previous).total_seconds() >= WATCH_REFRESH_SECONDS:
            await refresh_watch(broker, now)
            account["holdings_retrieved_at"] = broker.watch_holdings_at
