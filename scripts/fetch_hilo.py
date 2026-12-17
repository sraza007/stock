"""Fetch high/low prices for every asset on the board and write hilo.json.

Reads the TradingView symbols straight from index.html, so adding a stock
there is enough. Crypto and metals need an entry in YAHOO below.
Runs in GitHub Actions (see .github/workflows/hilo.yml). Standard library only.
"""
import calendar, json, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

# TradingView symbol -> Yahoo Finance symbol, for anything that isn't a plain stock/ETF
YAHOO = {
    "BITSTAMP:BTCUSD": "BTC-USD",
    "BITSTAMP:ETHUSD": "ETH-USD",
    "COINBASE:SOLUSD": "SOL-USD",
    "BITSTAMP:XRPUSD": "XRP-USD",
    "BYBIT:HYPEUSDT": "HYPE32196-USD",
    "COINBASE:ZECUSD": "ZEC-USD",
    "TVC:GOLD": "GC=F",    # gold futures; tracks spot closely
    "TVC:SILVER": "SI=F",  # silver futures
}
CRYPTO = {"BITSTAMP:BTCUSD", "BITSTAMP:ETHUSD", "COINBASE:SOLUSD", "BITSTAMP:XRPUSD",
          "BYBIT:HYPEUSDT", "COINBASE:ZECUSD"}

DAY = 86400


def yahoo_symbol(tv):
    return YAHOO.get(tv) or tv.split(":", 1)[1].replace(".", "-")


def candles(ysym, rng, interval):
    q = urllib.parse.urlencode({"range": rng, "interval": interval, "includePrePost": "false"})
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ysym)}?{q}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (markets-board hilo)"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.load(r)["chart"]["result"][0]
            break
        except Exception as e:
            if attempt == 2:
                raise
            time.sleep(2 + attempt * 3)
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    out = []
    for t, h, l in zip(ts, q.get("high") or [], q.get("low") or []):
        if h is not None and l is not None and h > 0 and l > 0:
            out.append((t, h, l))
    return out


def hilo(rows, since=None):
    if since is not None:
        rows = [r for r in rows if r[0] >= since]
    if not rows:
        return None
    hi = max(rows, key=lambda r: r[1])
    lo = min(rows, key=lambda r: r[2])
    return {"hi": hi[1], "hiT": hi[0], "lo": lo[2], "loT": lo[0]}


def months_ago(now, n):
    d = datetime.fromtimestamp(now, timezone.utc)
    m = d.month - n
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return int(d.replace(year=y, month=m, day=day).timestamp())


def one(tv):
    ys = yahoo_symbol(tv)
    now = int(time.time())
    out = {}
    # 1D: crypto is the last 24 hours; stocks and metals are the latest session
    if tv in CRYPTO:
        out["1d"] = hilo(candles(ys, "2d", "5m"), now - DAY)
    else:
        out["1d"] = hilo(candles(ys, "1d", "5m"))
    out["5d"] = hilo(candles(ys, "5d", "15m"))
    daily = candles(ys, "1y", "1d")
    out["1m"] = hilo(daily, months_ago(now, 1))
    out["3m"] = hilo(daily, months_ago(now, 3))
    out["12m"] = hilo(daily)
    out["60m"] = hilo(candles(ys, "5y", "1wk"))
    full = candles(ys, "max", "1mo")
    out["all"] = hilo(full)
    if out["all"] and full:
        out["all"]["since"] = full[0][0]
    return {k: v for k, v in out.items() if v}


def main(index_path, out_path, extra_path=None):
    html = open(index_path, encoding="utf-8").read()
    symbols = re.findall(r'symbol:\s*"([^"]+)"', html)
    if extra_path:   # stocks from the Under $5 screen (under5.json), if it has run
        try:
            symbols += [s["sym"] for s in json.load(open(extra_path, encoding="utf-8")).get("stocks", [])]
        except Exception as e:
            print(f"no extra symbols from {extra_path}: {e}", file=sys.stderr)
    symbols = list(dict.fromkeys(symbols))
    data, failed = {}, []
    for tv in symbols:
        try:
            data[tv] = one(tv)
        except Exception as e:
            failed.append(tv)
            print(f"FAILED {tv}: {e}", file=sys.stderr)
        time.sleep(0.4)
    if len(failed) > len(symbols) // 2:
        sys.exit(f"Too many failures ({len(failed)}/{len(symbols)}); not publishing")
    doc = {"updated": int(time.time()), "symbols": data}
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    print(f"Wrote {len(data)} symbols, {len(failed)} failed")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "index.html",
         sys.argv[2] if len(sys.argv) > 2 else "hilo.json",
         sys.argv[3] if len(sys.argv) > 3 else None)
