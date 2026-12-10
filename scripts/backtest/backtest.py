"""Backtest InvestPilot KR buy-candidate rules on Naver daily data. Research only."""
import json, os, sys, glob, math

DATA = sys.argv[1] if len(sys.argv) > 1 else "data/backtest"
END = "20261210"  # today's candle is intraday: excluded
SLIP = float(os.environ.get("SLIP", "0.001"))
COMM = float(os.environ.get("COMM", "0.00015"))
def sell_tax(d):   # 증권거래세+농특세
    if os.environ.get("NOTAX"): return 0.0
    return 0.0015 if d < "20260101" else 0.0020
SLOTS = 5
POOL = 15
MIN_VALUE = 5e9
MIN_RATIO = 1.3

idx = {m: {d: v for d, v in json.load(open(f"{DATA}/_idx_{m}.json")).items() if d < END} for m in ("KOSPI", "KOSDAQ")}
dates = sorted(idx["KOSPI"])
D = len(dates)
pos = {d: i for i, d in enumerate(dates)}

stocks = {}
for path in glob.glob(f"{DATA}/[0-9A-Z]*.json"):
    s = json.load(open(path))
    info = s["info"]
    shares = info["cap_now"] / info["close_now"] if info["close_now"] else None
    o = [None] * D; c = [None] * D; val = [None] * D
    fl = {"fi": [None] * D, "f": [None] * D, "i": [None] * D, "p": [None] * D}
    for d, (op, hi, lo, cl, vol) in s["ohlcv"].items():
        if d in pos and cl > 0:
            k = pos[d]; o[k] = op or cl; c[k] = cl; val[k] = cl * vol
    for d, (f, i, p) in s["flow"].items():
        if d in pos and c[pos[d]] and None not in (f, i, p):
            k = pos[d]; px = c[k]
            fl["f"][k] = f * px; fl["i"][k] = i * px; fl["p"][k] = p * px; fl["fi"][k] = (f + i) * px
    stocks[info["code"]] = {"name": info["name"], "market": info["market"], "o": o, "c": c, "val": val, "fl": fl, "shares": shares}

def level(s, t):
    c = s["c"]
    if t < 20 or any(c[k] is None for k in range(t - 20, t + 1)): return None
    ma20 = sum(c[t - 19:t + 1]) / 20
    return {"dist": (c[t] / ma20 - 1) * 100, "ret20": (c[t] / c[t - 20] - 1) * 100}

def ok_level(lv):
    return lv and 0 <= lv["dist"] <= 10 and lv["ret20"] > 0

def pick_ranking(t):
    """기존: 당일 거래대금 상위 15 -> 20일선 위 0~10% & 20일 수익률+ -> 20일 수익률 순 5개."""
    ranked = sorted((s["val"][t], code) for code, s in stocks.items() if s["val"][t])[-POOL:]
    rows = []
    for _, code in ranked:
        lv = level(stocks[code], t)
        if ok_level(lv): rows.append((-lv["ret20"], code))
    return [code for _, code in sorted(rows)[:SLOTS]]

def pick_flow(t, who):
    """PR 49 규칙. who: fi(외국인+기관), f, i, p(개인)."""
    pre = []
    for code, s in stocks.items():
        v = s["val"]
        if t < 20 or any(v[k] is None for k in range(t - 19, t + 1)): continue
        lv = level(s, t)
        if not lv: continue
        avg = sum(v[t - 19:t + 1]) / 20; recent = sum(v[t - 4:t + 1]) / 5
        if avg < MIN_VALUE or recent < avg * MIN_RATIO: continue
        if not (lv["ret20"] > 0 and lv["dist"] > 0): continue
        pre.append((recent / avg, code))
    pre = sorted(pre, key=lambda x: (-x[0], x[1]))[:40]
    q = []
    for ratio, code in pre:
        s = stocks[code]; f = s["fl"][who]
        net = [f[k] for k in range(t - 19, t + 1)]
        if any(x is None for x in net): continue
        n5, n20 = sum(net[-5:]), sum(net)
        if n5 <= 0 or n20 <= 0 or sum(1 for x in net[-5:] if x > 0) < 3: continue
        cap = s["shares"] * s["c"][t]
        q.append({"code": code, "ratio": ratio, "intensity": n20 / cap})
    if not q: return []
    def rank(key):
        o = sorted(q, key=lambda r: r[key]); return {r["code"]: (i + 1) / len(o) for i, r in enumerate(o)}
    ri, rv = rank("intensity"), rank("ratio")
    pool = sorted(q, key=lambda r: (-(ri[r["code"]] + rv[r["code"]]), r["code"]))[:POOL]
    out = [r["code"] for r in pool if ok_level(level(stocks[r["code"]], t))]
    return out[:SLOTS]

def price(s, k, field):
    while k >= 0 and s[field][k] is None: k -= 1
    return s[field][k] if k >= 0 else None

def run(picker, start, every):
    cash, sh, cost_basis = 1.0, {}, {}
    nav = []; trades = []; traded = 0.0; holds = []
    for t in range(start, D):
        # execute at today's open the signal from t-1
        if (t - start) % every == 0 and t - 1 >= 0:
            chosen = picker(t - 1)
            d = dates[t]
            navo = cash + sum(n * price(stocks[c], t, "o") for c, n in sh.items())
            for c in [c for c in sh if c not in chosen]:
                px = price(stocks[c], t, "o") * (1 - SLIP)
                gross = sh[c] * px; fee = gross * (COMM + sell_tax(d))
                cash += gross - fee; traded += gross
                trades.append((gross - fee) / cost_basis[c] - 1)
                del sh[c]; del cost_basis[c]
            for c in chosen:
                if c in sh or stocks[c]["o"][t] is None: continue
                budget = min(navo / SLOTS, cash)
                if budget <= 0: break
                px = stocks[c]["o"][t] * (1 + SLIP)
                spend = budget / (1 + COMM)
                sh[c] = spend / px; cost_basis[c] = budget; cash -= budget; traded += spend
        nav.append(cash + sum(n * price(stocks[c], t, "c") for c, n in sh.items()))
        holds.append(len(sh))
    return nav, trades, traded, holds

def stats(nav, dates_used):
    yrs = len(nav) / 245
    tot = nav[-1] / nav[0] - 1 if nav[0] else 0
    peak, mdd = nav[0], 0
    for v in nav:
        peak = max(peak, v); mdd = min(mdd, v / peak - 1)
    rets = [nav[i] / nav[i - 1] - 1 for i in range(1, len(nav))]
    mu = sum(rets) / len(rets); sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets))
    return {"total": tot, "cagr": (1 + tot) ** (1 / yrs) - 1, "mdd": mdd, "vol": sd * math.sqrt(245),
            "sharpe": mu / sd * math.sqrt(245) if sd else 0}

if __name__ == "__main__":
    every = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    start = 25
    print(f"stocks={len(stocks)} period={dates[start]}~{dates[-1]} days={D-start} rebalance every {every} sessions")
    res = {}
    for m in ("KOSPI", "KOSDAQ"):
        series = [idx[m][dates[t]][3] for t in range(start - 1, D)]
        res[m] = (stats(series, None), None)
    strategies = {"기존(거래대금 상위)": pick_ranking,
                  "기본(외국인+기관)": lambda t: pick_flow(t, "fi"),
                  "외국인": lambda t: pick_flow(t, "f"),
                  "기관": lambda t: pick_flow(t, "i"),
                  "국내(개인)": lambda t: pick_flow(t, "p")}
    rows = []
    for name, fn in strategies.items():
        nav, trades, traded, holds = run(fn, start, every)
        nav = [1.0] + nav
        st = stats(nav, None)
        yrs = (len(nav) - 1) / 245
        win = sum(1 for x in trades if x > 0) / len(trades) if trades else float("nan")
        avg_trade = sum(trades) / len(trades) if trades else float("nan")
        turnover = traded / 2 / (sum(nav) / len(nav)) / yrs
        rows.append((name, st, len(trades), win, avg_trade, turnover, sum(holds) / len(holds)))
        res[name] = (st, nav)
    print(f"{'전략':<16}{'누적':>8}{'연환산':>8}{'MDD':>8}{'샤프':>6}{'매매':>5}{'승률':>7}{'평균매매':>8}{'회전율/년':>9}{'평균보유':>7}")
    for m in ("KOSPI", "KOSDAQ"):
        st = res[m][0]
        print(f"{m:<16}{st['total']*100:8.1f}{st['cagr']*100:8.1f}{st['mdd']*100:8.1f}{st['sharpe']:6.2f}")
    for name, st, n, win, avg, to, h in rows:
        print(f"{name:<16}{st['total']*100:8.1f}{st['cagr']*100:8.1f}{st['mdd']*100:8.1f}{st['sharpe']:6.2f}{n:5d}{win*100:7.1f}{avg*100:8.2f}{to*100:8.0f}%{h:7.1f}")
    json.dump({k: v[1] for k, v in res.items() if v[1]} | {"dates": dates[start - 1:]}, open(f"{DATA}/_nav_{every}.json", "w"))
