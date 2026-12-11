"""Download universe, daily OHLCV (fchart) and investor flows (m.stock trend) from Naver."""
import json, os, sys, time, re
from concurrent.futures import ThreadPoolExecutor
import urllib.request

UA = {"User-Agent": "Mozilla/5.0"}
OUT = sys.argv[1] if len(sys.argv) > 1 else "data/backtest"
START = "20241001"
# Research data only: read-only market data, never broker orders.
os.makedirs(OUT, exist_ok=True)

def get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                return r.read()
        except Exception as e:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(url)

def num(s):
    return float(str(s).replace(",", "").replace("+", "")) if s not in (None, "", "N/A") else None

def universe(n=300):
    rows = []
    for mkt in ("KOSPI", "KOSDAQ"):
        page = 1
        got = []
        while len(got) < n:
            d = json.loads(get(f"https://m.stock.naver.com/api/stocks/marketValue/{mkt}?page={page}&pageSize=100"))
            st = d.get("stocks") or []
            if not st: break
            for s in st:
                if s.get("stockEndType") == "stock":
                    got.append({"code": s["itemCode"], "name": s["stockName"], "market": mkt,
                                "cap_now": num(s["marketValue"]) * 1e8, "close_now": num(s["closePrice"])})
            page += 1
        rows += got[:n]
    return rows

def candles(sym, count=700):
    xml = get(f"https://fchart.stock.naver.com/sise.nhn?symbol={sym}&timeframe=day&count={count}&requestType=0").decode("euc-kr", "ignore")
    out = {}
    for m in re.finditer(r'data="(\d{8})\|([\d.]+)\|([\d.]+)\|([\d.]+)\|([\d.]+)\|(\d+)"', xml):
        d, o, h, l, c, v = m.groups()
        if d >= START:
            out[d] = [float(o), float(h), float(l), float(c), int(v)]
    return out

def flows(code):
    out, cursor = {}, None
    while True:
        url = f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=60" + (f"&bizdate={cursor}" if cursor else "")
        d = json.loads(get(url))
        if not d: break
        for r in d:
            out[r["bizdate"]] = [num(r["foreignerPureBuyQuant"]), num(r["organPureBuyQuant"]), num(r["individualPureBuyQuant"])]
        last = min(r["bizdate"] for r in d)
        if last <= START or len(d) < 2 or last == cursor: break
        cursor = last
        time.sleep(0.05)
    return out

def job(s):
    path = f"{OUT}/{s['code']}.json"
    if os.path.exists(path): return
    try:
        data = {"info": s, "ohlcv": candles(s["code"]), "flow": flows(s["code"])}
    except Exception as e:
        print("fail", s["code"], e, flush=True); return
    with open(path, "w") as f: json.dump(data, f)

if __name__ == "__main__":
    u = universe(int(sys.argv[2]) if len(sys.argv) > 2 else 300)
    json.dump(u, open(f"{OUT}/_universe.json", "w"), ensure_ascii=False)
    for idx in ("KOSPI", "KOSDAQ"):
        json.dump(candles(idx), open(f"{OUT}/_idx_{idx}.json", "w"))
    print("universe", len(u), flush=True)
    with ThreadPoolExecutor(6) as ex:
        for i, _ in enumerate(ex.map(job, u)):
            if i % 50 == 0: print(i, flush=True)
    print("done")
