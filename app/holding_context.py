"""Public KRX issuer context and matched-session comparisons for held stocks."""

import asyncio
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from html.parser import HTMLParser
from time import monotonic

import httpx

from app.live_watch import KST
from app.portfolio import amount
from app.watch_market import completed_daily_bars, timestamp

KIND = "https://kind.krx.co.kr"
CANDIDATE_LIMIT = 6
MIN_PEERS = 3
SESSIONS = 21
DAYS_OF_FILINGS = 30
PROVIDER_ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, IndexError)


class TableRows(HTMLParser):
    """Read text and link attributes from table cells without accepting HTML as output."""

    def __init__(self, document):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None
        self.feed(document)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        if tag in {"td", "th"} and self.row is not None:
            self.cell = ([], [])
        if tag == "a" and self.cell is not None:
            self.cell[1].append(dict(attrs))

    def handle_data(self, data):
        if self.cell is not None:
            self.cell[0].append(data)

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None:
            parts, links = self.cell
            self.row.append((" ".join("".join(parts).split()), links))
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = self.cell = None


def kind_directory(body):
    directory = {}
    for row in TableRows(body.decode("cp949")).rows:
        if len(row) < 4:
            continue
        name, market, symbol, industry = (cell[0] for cell in row[:4])
        if market in {"유가", "유가증권", "코스닥"} and re.fullmatch(r"[A-Z0-9]{6}", symbol):
            directory[symbol] = (name, industry if industry and industry != "-" else None)
    if not directory:
        raise ValueError("KIND listing table missing")
    return directory


def kind_filings(body, symbol, issuer, now):
    document = body.decode("utf-8")
    records = {}
    if 'summary="번호, 시간, 회사명, 공시제목, 제출인, 차트/주가"' not in document:
        raise ValueError("KIND filings table missing")
    has_items = False
    issuer_verified = False
    for row in TableRows(document).rows:
        if len(row) < 4:
            continue
        published, company, filing = row[1:4]
        for link in filing[1]:
            match = re.search(r"openDisclsViewer\('([0-9]{14})',''\)", link.get("onclick") or "")
            if not match:
                continue
            has_items = True
            if company[0] != issuer or not any(
                re.search(r"companysummary_open\('" + re.escape(symbol[:5]) + r"'\)", item.get("onclick") or "")
                for item in company[1]
            ):
                continue
            issuer_verified = True
            at = datetime.strptime(published[0], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
            if now - timedelta(days=DAYS_OF_FILINGS) <= at <= now and filing[0]:
                receipt = match[1]
                records[receipt] = {
                    "title": filing[0], "published_at": at.isoformat(),
                    "url": f"{KIND}/common/disclsviewer.do?method=searchInitInfo&acptNo={receipt}",
                }
    if not has_items and not re.search(r"(조회|검색).{0,25}없습니다", document):
        raise ValueError("KIND filing result unrecognized")
    if has_items and not issuer_verified:
        raise ValueError("KIND issuer not verified")
    return sorted(records.values(), key=lambda row: row["published_at"], reverse=True)[:5]


def relative_performance(held, peers, now):
    days = sorted(held)[-SESSIONS:]
    if len(days) < SESSIONS or (now.astimezone(KST).date() - days[-1]).days > 7:
        return None

    # Use the same complete 21-session window for the holding and every peer.
    end = days[-1]
    eligible = {code: bars for code, bars in peers.items() if all(day in bars for day in days) and max(bars) == end}
    if len(eligible) < MIN_PEERS:
        return None

    def price_return(bars, sessions):
        return (bars[end][2] / bars[days[-1 - sessions]][2] - 1) * 100

    windows = []
    for sessions in (5, 20):
        stock = price_return(held, sessions)
        benchmark = sum(price_return(bars, sessions) for bars in eligible.values()) / len(eligible)
        windows.append({"sessions": sessions, "stock": round(float(stock), 2),
                        "industry": round(float(benchmark), 2), "excess": round(float(stock - benchmark), 2)})
    return {"as_of": end.isoformat(), "peers": list(eligible), "windows": windows}


async def kind_response(client, path, *, form=None):
    async with client.stream("POST" if form else "GET", KIND + path, data=form) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > 2_000_000:
                raise ValueError("KIND response too large")
    return bytes(body)


class HoldingContext:
    def __init__(self):
        self.cache = OrderedDict()
        self.requests = asyncio.Semaphore(2)
        self.candle_pace = asyncio.Lock()

    async def cached(self, key, seconds, load):
        found = self.cache.get(key)
        if found and monotonic() - found[0] < seconds:
            return found[1]
        value = await load()
        self.cache[key] = (monotonic(), value)
        self.cache.move_to_end(key)
        if len(self.cache) > 512:
            self.cache.popitem(last=False)
        return value

    async def describe(self, broker, holding, now):
        try:
            async with asyncio.timeout(24), self.requests:
                async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                    return await self.load_context(client, broker, holding, now)
        except TimeoutError:
            return self.unavailable("업종·공시 조회가 지연됐습니다. 잠시 후 다시 열어주세요.")

    @staticmethod
    def unavailable(reason):
        return {"sector": {"reason": reason}, "filings": {"reason": reason}}

    async def load_context(self, client, broker, holding, now):
        code = holding["symbol"]
        if holding["currency"] != "KRW":
            return self.unavailable("업종 비교와 공시는 코스피·코스닥 상장사부터 지원합니다.")
        try:
            directory = await self.cached("directory", 12 * 3600, lambda: self.directory(client))
        except PROVIDER_ERRORS:
            return self.unavailable("KRX KIND에서 상장사 정보를 조회하지 못했습니다.")
        if code not in directory:
            return self.unavailable("KRX KIND 상장법인목록에서 이 종목코드를 확인하지 못했습니다.")
        issuer, industry = directory[code]
        sector, records = await asyncio.gather(
            self.sector(client, broker, directory, code, industry, now),
            self.filings(client, code, issuer, now),
        )
        return {"sector": sector, "filings": records}

    async def directory(self, client):
        body = await kind_response(client, "/corpgeneral/corpList.do?method=download&searchType=13")
        return await asyncio.to_thread(kind_directory, body)

    async def filings(self, client, code, issuer, now):
        async def load():
            local = now.astimezone(KST)
            start = (local - timedelta(days=DAYS_OF_FILINGS)).date().isoformat()
            end = local.date().isoformat()
            body = await kind_response(client, "/disclosure/searchdisclosurebycorp.do", form={
                "method": "searchDisclosureByCorpSub", "forward": "searchdisclosurebycorp_sub",
                "repIsuSrtCd": "A" + code, "searchCorpName": issuer, "fromDate": start, "toDate": end,
                "currentPageSize": "15", "pageIndex": "1", "orderMode": "1", "orderStat": "D",
            })
            return {"items": kind_filings(body, code, issuer, now), "checked_at": now.isoformat()}

        try:
            return await self.cached(("filings", code, now.astimezone(KST).date()), 300, load)
        except PROVIDER_ERRORS:
            return {"reason": "KRX KIND 공시를 확인하지 못했습니다."}

    async def sector(self, client, broker, directory, code, industry, now):
        if not industry:
            return {"reason": "KRX KIND 업종 분류를 확인할 수 없습니다."}
        try:
            async with asyncio.timeout(15):
                ranked = await self.cached(("rank", industry), 3600,
                                           lambda: self.rank_peers(client, broker, directory, industry, now))
                symbols = [symbol for symbol in ranked if symbol != code][:CANDIDATE_LIMIT]
                if len(symbols) >= MIN_PEERS:
                    held, *peers = await asyncio.gather(*(
                        self.daily(client, broker, symbol, now) for symbol in (code, *symbols)
                    ))
                    comparison = relative_performance(held, dict(zip(symbols, peers, strict=True)), now)
                    if comparison:
                        return {"name": industry, **comparison,
                                "peers": [{"symbol": peer, "name": directory[peer][0]} for peer in comparison["peers"]]}
            return {"name": industry, "reason": "같은 기간을 비교할 수 있는 업종 내 종목이 3개 미만이거나 일봉이 부족합니다."}
        except (*PROVIDER_ERRORS, TimeoutError):
            return {"name": industry, "reason": "업종 비교에 필요한 토스 시세를 조회하지 못했습니다."}

    async def rank_peers(self, client, broker, directory, industry, now):
        symbols = [code for code, (_, label) in directory.items() if label == industry]
        ranked = []
        for offset in range(0, len(symbols), 200):
            batch = symbols[offset:offset + 200]
            params = {"symbols": ",".join(batch)}
            stocks, quotes = await asyncio.gather(*(
                broker.read(path, client=client, params=params) for path in ("/api/v1/stocks", "/api/v1/prices")
            ))
            prices = {}
            for quote in quotes:
                at = timestamp(quote.get("timestamp"))
                last = amount(quote.get("lastPrice"))
                if last and quote.get("currency") == "KRW" and at and timedelta(minutes=-1) <= now - at <= timedelta(days=4):
                    prices[quote["symbol"]] = last
            for stock in stocks:
                code = stock["symbol"]
                shares = amount(stock.get("sharesOutstanding"))
                if (code in batch and code in prices and shares and stock.get("status") == "ACTIVE"
                        and stock.get("market") in {"KOSPI", "KOSDAQ"}
                        and stock.get("securityType") == "STOCK" and stock.get("isCommonShare") is True
                        and not any((stock.get("koreanMarketDetail") or {}).get(key)
                                    for key in ("liquidationTrading", "krxTradingSuspended"))):
                    ranked.append((shares * prices[code], code))
        return [code for _, code in sorted(ranked, key=lambda item: (-item[0], item[1]))[:CANDIDATE_LIMIT + 1]]

    async def daily(self, client, broker, code, now):
        stored = broker.watch_candles.get(code)
        if stored and timedelta(0) <= now - stored[0] < timedelta(minutes=20):
            return completed_daily_bars(stored[1], "KRW", now)

        async def load():
            async with self.candle_pace:
                await asyncio.sleep(0.25)
            return await broker.read("/api/v1/candles", client=client, params={
                "symbol": code, "interval": "1d", "count": 30, "adjusted": "true",
            })

        try:
            candles = await self.cached(("daily", code), 20 * 60, load)
            return completed_daily_bars(candles, "KRW", now)
        except PROVIDER_ERRORS:
            return {}
