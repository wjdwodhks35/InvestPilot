"""Daily price history, market-cap universe and annual financials from Naver Finance (read-only).

Same sources as the backtests (fchart daily bars, m.stock market value list and annual finance).
Bars dated today are dropped so signals use the previous close, as in the backtests.
"""

import asyncio
import html
import re

import httpx

from app import strategies

CANDLES = "https://fchart.stock.naver.com/sise.nhn?symbol={symbol}&timeframe=day&count={count}&requestType=0"
UNIVERSE = "https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=100"
ANNUAL = "https://m.stock.naver.com/api/stock/{code}/finance/annual"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; InvestPilot)"}
BAR = re.compile(r'data="(\d{8})\|([\d.]+)\|([\d.]+)\|([\d.]+)\|([\d.]+)\|(\d+)"')
NAME = re.compile(r'<chartdata[^>]*\bname="([^"]*)"')
UNIVERSE_SIZE = 300
CONCURRENCY = 4


class DataError(Exception):
    """Shown to the user as is."""


def num(value):
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def parse_candles(text, before):
    bars = {}
    for match in BAR.finditer(text):
        day, o, h, l, c, v = match.groups()
        if day < before:
            bars[day] = [float(o), float(h), float(l), float(c), int(v)]
    name = NAME.search(text)
    # The name is an XML attribute value: "S&amp;P500" must become "S&P500".
    return (html.unescape(name.group(1)) if name else None), bars


def parse_annual(body):
    info = (body or {}).get("financeInfo") or {}
    actual = [t["key"] for t in info.get("trTitleList", []) if t.get("isConsensus") == "N"]
    out = {key: {} for key in actual}
    for row in info.get("rowList", []):
        if row.get("title") in ("EPS", "BPS", "ROE", "부채비율"):
            for key in actual:
                out[key][row["title"]] = num((row.get("columns", {}).get(key) or {}).get("value"))
    return out


class Naver:
    def __init__(self, client):
        self.client = client
        self.pace = asyncio.Semaphore(CONCURRENCY)

    async def get(self, url):
        async with self.pace:
            response = await self.client.get(url, headers=HEADERS, timeout=20)
            response.raise_for_status()
            await asyncio.sleep(0.1)
            return response

    async def candles(self, symbol, count, before):
        response = await self.get(CANDLES.format(symbol=symbol, count=count))
        return parse_candles(response.content.decode("euc-kr", "ignore"), before)

    async def universe(self, market):
        stocks, page = [], 1
        while len(stocks) < UNIVERSE_SIZE and page <= 10:
            rows = (await self.get(UNIVERSE.format(market=market, page=page))).json().get("stocks") or []
            if not rows:
                break
            stocks += [dict(code=s["itemCode"], name=s.get("stockName")) for s in rows
                       if s.get("stockEndType") == "stock"]
            page += 1
        return stocks[:UNIVERSE_SIZE]

    async def annual(self, code):
        return parse_annual((await self.get(ANNUAL.format(code=code))).json())


async def etf_history(naver, before):
    """Closes for sector ETFs, bond, world, S&P500 and the KOSPI index; plus display names."""
    symbols = [*strategies.SECTORS, strategies.BOND, strategies.WORLD, strategies.SP500, "KOSPI"]
    results = await asyncio.gather(*(naver.candles(s, 300, before) for s in symbols), return_exceptions=True)
    history, names = {}, {}
    for symbol, result in zip(symbols, results):
        if isinstance(result, Exception):
            if symbol in strategies.SECTORS:
                continue  # a missing sector ETF just isn't a candidate this month
            raise DataError(f"{symbol} 가격 이력을 받지 못했습니다.")
        name, bars = result
        history[symbol] = strategies.closes(bars)
        if name:
            names[symbol] = name
    return history, names


async def value_rows(naver, before, progress=None):
    """Universe rows with 20-day average trading value, last close and annual financials."""
    stocks = (await naver.universe("KOSPI")) + (await naver.universe("KOSDAQ"))
    if not stocks:
        raise DataError("시가총액 상위 종목 목록을 받지 못했습니다.")
    done = 0

    async def one(stock):
        nonlocal done
        try:
            _, bars = await naver.candles(stock["code"], 25, before)
            days = sorted(bars)[-20:]
            if len(days) < 20:
                return None
            value = sum(bars[d][3] * bars[d][4] for d in days) / 20
            if value < strategies.MIN_TRADING_VALUE:
                return None  # skip the financials call for illiquid names
            annual = await naver.annual(stock["code"])
            return dict(code=stock["code"], name=stock["name"], close=bars[days[-1]][3], trading_value=value,
                        annual=annual)
        except (httpx.HTTPError, ValueError, KeyError):
            return None
        finally:
            done += 1
            if progress and done % 50 == 0:
                progress(f"가치+퀄리티 종목 데이터 {done}/{len(stocks)}")
    rows = await asyncio.gather(*(one(s) for s in stocks))
    rows = [r for r in rows if r]
    if len(rows) < 50:
        raise DataError("가치+퀄리티 종목 데이터를 충분히 받지 못했습니다.")
    return rows
