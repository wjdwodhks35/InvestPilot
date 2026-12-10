"""KRX daily trading data plus KIS investor flows, used to pick KR buy candidates.

KRX Open API gives every KOSPI/KOSDAQ stock's daily close, trading value and market cap.
It has no investor breakdown, so foreign + institution net buying comes from the
Korea Investment & Securities (KIS) Open API. Both are read-only market data.

The scan runs in the background at most every few hours and keeps its result in memory;
the 2-minute watch refresh only reads the stored snapshot and never waits for it.
"""

import asyncio
import json
import os
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from app.live_watch import KST

KRX_URL = "https://data-dbg.krx.co.kr/svc/apis/sto/{}.json"
KRX_MARKETS = {"stk_bydd_trd": "KOSPI", "ksq_bydd_trd": "KOSDAQ"}
KIS_URL = "https://openapi.koreainvestment.com:9443"
KIS_INVESTOR_TR = "FHKST01010900"  # 주식현재가 투자자: about 30 recent sessions per stock

SESSIONS = 20
SHORT = 5
MIN_TRADING_VALUE = Decimal(5_000_000_000)  # 20일 평균 거래대금 50억 원
MIN_VALUE_RATIO = Decimal("1.3")  # 최근 5일 평균 거래대금 / 20일 평균
MIN_BUY_DAYS = 3  # 최근 5거래일 중 외국인+기관 순매수일
SELL_STREAK = 3  # 보유 종목 주의: 외국인+기관 연속 순매도일
FLOW_LOOKUPS = 40  # KIS calls per scan for prefiltered stocks
POOL = 15  # candidates handed to the Toss price/candle checks
REFRESH = timedelta(hours=3)
RETRY = timedelta(minutes=15)
MAX_BODY = 8_000_000
KEY_NAMES = ("KRX_API_KEY", "KIS_APP_KEY", "KIS_APP_SECRET")


class FlowUnavailable(Exception):
    pass


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def short_code(value):
    code = str(value or "").strip()
    if len(code) == 12 and code.startswith("KR"):
        code = code[3:9]
    return code if len(code) == 6 and code.isalnum() and code.upper() == code else None


def krx_rows(body, market):
    """One KRX daily response -> {symbol: row}. Rows that fail to parse are skipped."""
    if not isinstance(body, dict):
        raise FlowUnavailable("KRX 응답 형식을 확인하세요.")
    if body.get("respCode") not in (None, "", "200"):
        raise FlowUnavailable("KRX Open API 인증키 또는 이용 승인을 확인하세요.")
    rows = {}
    for row in body.get("OutBlock_1") or []:
        code = short_code(row.get("ISU_CD"))
        close, value, cap = (number(row.get(k)) for k in ("TDD_CLSPRC", "ACC_TRDVAL", "MKTCAP"))
        if code and close and close > 0 and value is not None and value >= 0 and cap and cap > 0:
            rows[code] = {"name": row.get("ISU_NM") or code, "market": market,
                          "close": close, "value": value, "cap": cap}
    return rows


def prefilter(days):
    """Rank stocks whose trading value is rising while price trends up, from KRX days.

    days: {date: {symbol: row}} with at least SESSIONS + 1 sessions.
    """
    dates = sorted(days)[-(SESSIONS + 1):]
    if len(dates) < SESSIONS + 1:
        return []
    latest = days[dates[-1]]
    picked = []
    for code, last in latest.items():
        series = [days[d].get(code) for d in dates]
        if any(row is None for row in series):
            continue
        closes = [row["close"] for row in series]
        values = [row["value"] for row in series[-SESSIONS:]]
        average = sum(values) / SESSIONS
        recent = sum(values[-SHORT:]) / SHORT
        ma20 = sum(closes[-SESSIONS:]) / SESSIONS
        if average < MIN_TRADING_VALUE or recent < average * MIN_VALUE_RATIO:
            continue
        if not (closes[-1] > ma20 and closes[-1] > closes[0]):
            continue
        picked.append({
            "symbol": code, "name": last["name"], "market": last["market"], "cap": last["cap"],
            "value_ratio": recent / average, "as_of": dates[-1].isoformat(),
        })
    picked.sort(key=lambda row: (-row["value_ratio"], row["symbol"]))
    return picked[:FLOW_LOOKUPS]


def investor_flow(output, today):
    """KIS daily investor rows -> foreign + institution flow over completed sessions.

    Amounts are 백만원 in the response and returned as 억원.
    """
    by_day = {}
    for row in output or []:
        try:
            day = datetime.strptime(str(row.get("stck_bsop_date")), "%Y%m%d").date()
        except ValueError:
            continue
        foreign, institution = number(row.get("frgn_ntby_tr_pbmn")), number(row.get("orgn_ntby_tr_pbmn"))
        if day < today and foreign is not None and institution is not None and day not in by_day:
            by_day[day] = foreign + institution
    days = sorted(by_day)[-SESSIONS:]
    if len(days) < SHORT:
        return None
    net = [by_day[d] for d in days]
    sell_streak = 0
    for value in reversed(net):
        if value >= 0:
            break
        sell_streak += 1
    return {
        "as_of": days[-1].isoformat(),
        "sessions": len(days),
        "net5": float(round(sum(net[-SHORT:]) / 100, 1)),
        "net20": float(round(sum(net) / 100, 1)),
        "net20_million": sum(net),
        "buy_days5": sum(1 for value in net[-SHORT:] if value > 0),
        "sell_streak": sell_streak,
    }


def rank(rows, key):
    ordered = sorted(rows, key=lambda row: row[key])
    return {row["symbol"]: (i + 1) / len(ordered) for i, row in enumerate(ordered)}


def score_candidates(stocks, flows):
    """Keep stocks with sustained foreign + institution buying and rank them."""
    qualified = []
    for stock in stocks:
        flow = flows.get(stock["symbol"])
        if not flow or flow["net5"] <= 0 or flow["net20"] <= 0 or flow["buy_days5"] < MIN_BUY_DAYS:
            continue
        qualified.append({**stock, "intensity": flow["net20_million"] * 1_000_000 / stock["cap"] * 100})
    if not qualified:
        return []
    by_intensity, by_value = rank(qualified, "intensity"), rank(qualified, "value_ratio")
    result = []
    for stock in qualified:
        flow = flows[stock["symbol"]]
        result.append({
            "symbol": stock["symbol"], "name": stock["name"], "market": stock["market"],
            "flow": {
                "as_of": flow["as_of"], "krx_as_of": stock["as_of"],
                "net5": flow["net5"], "net20": flow["net20"], "buy_days5": flow["buy_days5"],
                "intensity_pct": float(round(stock["intensity"], 3)),
                "value_change_pct": float(round((stock["value_ratio"] - 1) * 100, 1)),
                "score": round(by_intensity[stock["symbol"]] + by_value[stock["symbol"]], 4),
            },
        })
    result.sort(key=lambda row: (-row["flow"]["score"], row["symbol"]))
    return result[:POOL]


def flow_reason(flow):
    return (f"외국인·기관 5일 중 {flow['buy_days5']}일 순매수 · 20일 {flow['net20']:+,.1f}억"
            f" · 거래대금 {flow['value_change_pct']:+.0f}%")


class FlowScanner:
    def __init__(self, env=None, client_factory=None):
        self.env = os.environ if env is None else env
        self.client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=15, trust_env=False))
        self.days = {}  # date -> {symbol: row}; past sessions never change
        self.flows = {}  # symbol -> (fetched_at, flow or None)
        self.snapshot = None  # {"at", "candidates"}
        self.token = None  # (access_token, expires_at)
        self.task = None
        self.failed_at = None
        self.error = None
        self.wanted = set()
        self.saved = {}

    def key(self, name):
        """Keys saved on the settings screen win over environment variables."""
        return self.saved.get(name) or self.env.get(name) or ""

    def source(self):
        if not self.configured():
            return "none"
        return "settings" if all(self.saved.get(k) for k in KEY_NAMES) else (
            "environment" if not any(self.saved.get(k) for k in KEY_NAMES) else "mixed")

    def configure(self, saved):
        """Apply new keys and drop anything fetched or cached with the old ones."""
        self.saved = {k: v for k, v in (saved or {}).items() if k in KEY_NAMES and v}
        if self.task and not self.task.done():
            self.task.cancel()
        self.task, self.token, self.snapshot = None, None, None
        self.flows, self.failed_at, self.error = {}, None, None

    def configured(self):
        return all(self.key(k) for k in KEY_NAMES)

    def due(self, now):
        if self.failed_at and now - self.failed_at < RETRY:
            return False
        if not self.snapshot or now - self.snapshot["at"] >= REFRESH:
            return True
        return any(self.stale(symbol, now) for symbol in self.wanted)

    def stale(self, symbol, now):
        cached = self.flows.get(symbol)
        return not cached or now - cached[0] >= REFRESH

    def poll(self, now, holdings=()):
        """Start a background scan when due. Never waits for it."""
        if not self.configured():
            return
        self.wanted = {s for s in holdings if short_code(s)}
        if (self.task is None or self.task.done()) and self.due(now):
            self.task = asyncio.create_task(self.run(now))

    def candidates(self, now):
        if not self.configured() or not self.snapshot or now - self.snapshot["at"] > timedelta(days=2):
            return None
        return self.snapshot["candidates"]

    def flow(self, symbol, now):
        cached = self.flows.get(symbol)
        if not cached or not cached[1] or now - cached[0] > timedelta(days=2):
            return None
        flow = cached[1]
        return {k: v for k, v in flow.items() if k != "net20_million"}

    async def run(self, now):
        try:
            async with self.client_factory() as client:
                refresh = not self.snapshot or now - self.snapshot["at"] >= REFRESH
                stocks = prefilter(await self.krx_days(client, now)) if refresh else []
                symbols = [row["symbol"] for row in stocks]
                symbols += [s for s in sorted(self.wanted) if s not in symbols]
                await self.lookup_flows(client, symbols, now, force=refresh)
                if refresh:
                    flows = {s: self.flows[s][1] for s in symbols if self.flows.get(s, (0, None))[1]}
                    self.snapshot = {"at": now, "candidates": score_candidates(stocks, flows)}
            self.failed_at, self.error = None, None
        except asyncio.CancelledError:
            raise
        except FlowUnavailable as exc:
            self.failed_at, self.error = now, str(exc)
        except Exception:
            self.failed_at, self.error = now, "수급 데이터를 가져오지 못했습니다."

    async def get_json(self, client, method, url, **kwargs):
        async with client.stream(method, url, **kwargs) as response:
            if response.status_code in (401, 403):
                raise FlowUnavailable("수급 데이터 인증키를 확인하세요.")
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BODY:
                    raise FlowUnavailable("수급 데이터 응답 크기를 확인하세요.")
        return json.loads(body)

    async def krx_day(self, client, day):
        merged = {}
        for api_id, market in KRX_MARKETS.items():
            body = await self.get_json(client, "GET", KRX_URL.format(api_id),
                                       params={"basDd": day.strftime("%Y%m%d")},
                                       headers={"AUTH_KEY": self.key("KRX_API_KEY")})
            merged.update(krx_rows(body, market))
        return merged

    async def krx_days(self, client, now):
        """Collect SESSIONS + 1 completed sessions, newest first, before today (KST)."""
        today = now.astimezone(KST).date()
        semaphore = asyncio.Semaphore(4)
        wanted = [today - timedelta(days=n) for n in range(1, 46)]
        wanted = [d for d in wanted if d.weekday() < 5]

        async def load(day):
            if day in self.days:
                return
            async with semaphore:
                rows = await self.krx_day(client, day)
            # An empty day is a holiday, or yesterday before KRX publishes (08:00 KST).
            if rows or (today - day).days > 3:
                self.days[day] = rows

        found = []
        for offset in range(0, len(wanted), 8):
            await asyncio.gather(*(load(d) for d in wanted[offset:offset + 8]))
            found = [d for d in wanted if self.days.get(d)]
            if len(found) >= SESSIONS + 1:
                break
        keep = set(found[:SESSIONS + 1])
        self.days = {d: rows for d, rows in self.days.items() if d in keep or not rows and d >= wanted[-1]}
        if len(keep) < SESSIONS + 1:
            raise FlowUnavailable("KRX 일별 데이터가 20거래일보다 적습니다.")
        return {d: self.days[d] for d in keep}

    async def kis_token(self, client, now):
        if self.token and now < self.token[1]:
            return self.token[0]
        body = await self.get_json(client, "POST", KIS_URL + "/oauth2/tokenP", json={
            "grant_type": "client_credentials",
            "appkey": self.key("KIS_APP_KEY"), "appsecret": self.key("KIS_APP_SECRET"),
        })
        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            raise FlowUnavailable("한국투자증권 Open API 앱키를 확인하세요.")
        lifetime = int(body.get("expires_in") or 86400)
        self.token = (token, now + timedelta(seconds=max(60, lifetime - 600)))
        return token

    async def lookup_flows(self, client, symbols, now, force):
        today = now.astimezone(KST).date()
        token = None
        for symbol in symbols:
            if not force and not self.stale(symbol, now):
                continue
            token = token or await self.kis_token(client, now)
            body = await self.get_json(
                client, "GET", KIS_URL + "/uapi/domestic-stock/v1/quotations/inquire-investor",
                params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
                headers={"authorization": f"Bearer {token}", "appkey": self.key("KIS_APP_KEY"),
                         "appsecret": self.key("KIS_APP_SECRET"), "tr_id": KIS_INVESTOR_TR,
                         "custtype": "P"},
            )
            if not isinstance(body, dict) or body.get("rt_cd") != "0":
                if isinstance(body, dict) and body.get("msg_cd") == "EGW00123":  # expired token
                    self.token = None
                raise FlowUnavailable("한국투자증권 투자자 매매동향을 조회하지 못했습니다.")
            self.flows[symbol] = (now, investor_flow(body.get("output"), today))
            await asyncio.sleep(0.07)  # stay under the per-second request limit
        for symbol in [s for s, (at, _) in self.flows.items() if now - at > timedelta(days=3)]:
            del self.flows[symbol]


scanner = FlowScanner()
