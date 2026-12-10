"""Monthly target weights for the backtested strategies. Pure functions, no network, no orders.

Rules follow the pre-registered backtests in the project's backtest reports:
- sector momentum: 14 KRX sector ETFs with 252 sessions of history, score = mean of 3/6/12-month
  (63/126/252-session) returns, equal weight top N.
- market breadth: share of those ETFs closing at or above their own 200-day average.
- balanced (균형형): sector top 5 = 70%, KODEX MSCI World (251350) = 30%, both scaled by breadth;
  what breadth takes away goes to KOSEF 10y treasury (148070).
- value+quality: KOSPI top 300 + KOSDAQ top 300 by market cap, 20-day average trading value
  >= 1bn KRW, EPS > 0, BPS > 0, debt ratio < 200%; rank(low PER) + rank(low PBR) + rank(high ROE),
  top 10, equal slots (unfilled slots stay cash).
- US growth (미국 성장형): fixed Nasdaq-100 40 / S&P500 40 / US 10y treasury 10 / gold 10, KRW-listed
  currency-exposed ETFs, monthly rebalance back to the fixed weights (backtest round 12, O1).
"""

from datetime import date

# Labels from the backtest; display names come from the price source.
SECTORS = {"091160": "반도체", "091170": "은행", "091180": "자동차", "102970": "증권", "117460": "에너지화학",
           "117680": "철강", "117700": "건설", "139230": "중공업", "140710": "운송", "139260": "IT",
           "227540": "헬스케어", "244580": "바이오", "305540": "2차전지", "266360": "미디어엔터"}
BOND, WORLD, SP500 = "148070", "251350", "360750"
NASDAQ, US_BOND, GOLD = "133690", "305080", "411060"
NAMES = {**{c: f"섹터 ETF({label})" for c, label in SECTORS.items()},
         BOND: "KIWOOM 국고채10년", WORLD: "KODEX MSCI선진국", SP500: "TIGER 미국S&P500",
         NASDAQ: "TIGER 미국나스닥100", US_BOND: "TIGER 미국채10년선물", GOLD: "ACE KRX금현물"}
# Strategies whose weights never depend on prices.
FIXED = {"us_growth": {NASDAQ: 0.4, SP500: 0.4, US_BOND: 0.1, GOLD: 0.1}}
LOOKBACKS = (63, 126, 252)
VALUE_SLOTS = 10
MIN_TRADING_VALUE = 1_000_000_000
MAX_DEBT = 200

STRATEGIES = {
    "balanced_sp500": {"name": "균형형 50 + S&P500 50",
                       "summary": "균형형 절반, TIGER 미국S&P500(환노출) 절반, 급락 대응 규칙 포함. 백테스트 연 13.7%, 최대 낙폭 -17% (규칙 없이 14.9%, -22%, 2017~2026)."},
    "balanced": {"name": "균형형",
                 "summary": "섹터 모멘텀 상위 5 70% + MSCI선진국 30%, 시장 폭만큼만 투자하고 나머지는 국고채. 백테스트 연 13.0%, -23% (2016~2026)."},
    "sector_value": {"name": "섹터 50 / 가치+퀄리티 50",
                     "summary": "섹터 모멘텀 상위 3 50% + 저PER·저PBR·고ROE 10종목 50%. 백테스트 +129%, -32% (2.6년, 낙관적)."},
    "us_growth": {"name": "나스닥 40 / S&P500 40 / 미국채·금 20",
                  "summary": "TIGER 미국나스닥100 40%, TIGER 미국S&P500 40%, TIGER 미국채10년선물 10%, ACE KRX금현물 10%(모두 환노출), 매월 비중 복원. 백테스트 연 16.5%, -23% (2017~2026, 기술주 강세 덕이 커서 사후 선택 위험 있음)."},
}


def closes(bars):
    """{yyyymmdd: [o, h, l, c, v]} -> closes in date order."""
    return [bars[d][3] for d in sorted(bars) if bars[d][3]]


def ret(series, n):
    if len(series) <= n or not series[-1 - n]:
        return None
    return series[-1] / series[-1 - n] - 1


def eligible(history):
    return [c for c in SECTORS if len(history.get(c) or []) > max(LOOKBACKS)]


def score(series):
    values = [ret(series, n) for n in LOOKBACKS]
    return None if None in values else sum(values) / len(values)


def top(history, k):
    scored = [(score(history[c]), c) for c in eligible(history)]
    return [c for s, c in sorted((x for x in scored if x[0] is not None), key=lambda x: (-x[0], x[1]))[:k]]


def breadth(history):
    names = eligible(history)
    if not names:
        return None
    above = sum(history[c][-1] >= sum(history[c][-200:]) / 200 for c in names)
    return above / len(names)


def add(weights, extra, scale=1.0):
    for symbol, weight in extra.items():
        weights[symbol] = weights.get(symbol, 0) + weight * scale
    return weights


def balanced(history):
    x = breadth(history)
    picks = top(history, 5)
    if x is None or not picks:
        raise ValueError("섹터 ETF 가격 이력이 부족합니다.")
    weights = {c: 0.7 * x / len(picks) for c in picks}
    if WORLD in history and history[WORLD]:
        weights[WORLD] = 0.3 * x
    else:
        raise ValueError("KODEX MSCI선진국 가격을 확인하지 못했습니다.")
    weights[BOND] = weights.get(BOND, 0) + (1 - x)
    return weights, {"breadth": round(x, 4), "sectors": picks}


def balanced_sp500(history):
    weights, info = balanced(history)
    out = add({}, weights, 0.5)
    out[SP500] = out.get(SP500, 0) + 0.5
    return out, info


def fiscal_row(annual, today):
    """Latest actual fiscal year usable on `today`: figures for FY ending month M from 4 months after M."""
    best = None
    for key in sorted(annual or {}):
        try:
            year, month = int(key[:4]), int(key[4:6])
        except ValueError:
            continue
        month += 4
        year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
        if date(year, month, 1) <= today:
            best = annual[key]
    return best


def value_quality(rows, today):
    """rows: dicts with code, close, trading_value (20d avg), annual {FY: {EPS, BPS, ROE, 부채비율}}."""
    candidates = []
    for row in rows:
        fin = fiscal_row(row.get("annual"), today)
        if not fin or not row.get("close") or (row.get("trading_value") or 0) < MIN_TRADING_VALUE:
            continue
        eps, bps, roe, debt = (fin.get(k) for k in ("EPS", "BPS", "ROE", "부채비율"))
        if eps and eps > 0 and bps and bps > 0 and roe is not None and debt is not None and debt < MAX_DEBT:
            candidates.append(dict(code=row["code"], name=row.get("name") or row["code"],
                                   per=row["close"] / eps, pbr=row["close"] / bps, roe=roe))
    if not candidates:
        return []

    def ranks(key, reverse=False):
        order = sorted(candidates, key=lambda r: (-r[key] if reverse else r[key], r["code"]))
        return {r["code"]: i for i, r in enumerate(order)}
    rp, rb, rr = ranks("per"), ranks("pbr"), ranks("roe", reverse=True)
    for r in candidates:
        r["rank"] = rp[r["code"]] + rb[r["code"]] + rr[r["code"]]
    chosen = sorted(candidates, key=lambda r: (r["rank"], r["code"]))[:VALUE_SLOTS]
    return [dict(code=r["code"], name=r["name"], per=round(r["per"], 2), pbr=round(r["pbr"], 2), roe=r["roe"])
            for r in chosen]


def sector_value(history, picks):
    sectors = top(history, 3)
    if not sectors:
        raise ValueError("섹터 ETF 가격 이력이 부족합니다.")
    weights = {c: 0.5 / len(sectors) for c in sectors}
    for pick in picks:  # fixed 5% slots; fewer than 10 picks leave the rest in cash
        weights[pick["code"]] = weights.get(pick["code"], 0) + 0.5 / VALUE_SLOTS
    return weights, {"sectors": sectors, "value": picks}


def targets(weights):
    """Fractions -> rebalancing target percentages (floored to 0.01 so the sum never passes 100)."""
    return {s: int(w * 10000) / 100 for s, w in weights.items() if w >= 0.0001}


# ---------------------------------------------------------------- crash rule (balanced 50 + S&P500 50 only)

CRASH_STRATEGY = "balanced_sp500"
CRASH_DROP = -0.07     # KOSPI 5-session return at or below this -> escape
CRASH_DAYS = 5
RECOVER_SMA = 20       # back when KOSPI closes above its 20-day average
SAFE = {BOND}


def crash_check(kospi, escaped):
    """C1 from the backtest, on closes up to the previous session (trade the next open).

    Returns (escaped, reason, numbers). Escape: 5-session KOSPI return <= -7%.
    Return: KOSPI close above its 20-day average."""
    if len(kospi) < max(CRASH_DAYS, RECOVER_SMA) + 1:
        return escaped, None, {}
    drop = kospi[-1] / kospi[-1 - CRASH_DAYS] - 1
    sma = sum(kospi[-RECOVER_SMA:]) / RECOVER_SMA
    numbers = dict(close=kospi[-1], drop_5d=round(drop, 4), sma20=round(sma, 2))
    if not escaped and drop <= CRASH_DROP:
        return True, f"코스피가 5거래일 동안 {drop * 100:.1f}% 하락해 국내 위험자산을 국고채로 옮깁니다.", numbers
    if escaped and kospi[-1] > sma:
        return False, f"코스피 종가 {kospi[-1]:,.2f}가 20일선 {sma:,.2f} 위로 돌아와 목표 비중으로 복귀합니다.", numbers
    return escaped, None, numbers


def escape(weights):
    """Move the domestic risk part (sector ETFs, MSCI World) to the bond ETF; S&P500 stays.

    In the backtest the rule ran on the domestic balanced half only (S&P500 had weekly data)."""
    out = {}
    for symbol, weight in weights.items():
        key = symbol if symbol in SAFE or symbol == SP500 else BOND
        out[key] = out.get(key, 0) + weight
    return out
