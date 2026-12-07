"""Explain price moves: for every asset and time range, find the biggest
up/down days (or weeks/months) and the news headlines published around them.

Writes one small file per asset (e.g. NASDAQ_NVDA.json), which the detail
popup loads for its "Why it moved" panel, plus cache.json.
Reads assets straight from index.html. An asset can set `news: "..."` there
to change its Google News search; otherwise it searches for "<name>" stock.

Headlines for past moves don't change, so they're cached in cache.json
and only new moves are looked up. Google News rate-limits, so each
run fetches at most MAX_FETCHES new searches; the rest fill in on later runs.
Runs in GitHub Actions (see .github/workflows/moves.yml). Standard library only.
"""
import calendar, json, re, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from fetch_hilo import yahoo_symbol, months_ago

DAY = 86400
MAX_FETCHES = 60       # new Google News searches per run (it throttles after ~20 quick ones)
PAUSE = 4              # seconds between searches
NEWS_PER_MOVE = 3
UA = {"User-Agent": "Mozilla/5.0 (markets-board moves)"}

# range key -> (bar size, how many biggest moves to explain)
PLAN = {"5d": ("1d", 2), "1m": ("1d", 3), "3m": ("1d", 3),
        "12m": ("1d", 3), "60m": ("1wk", 3), "all": ("1mo", 3)}
# daily price-ticker stories that never explain anything
JUNK = re.compile(r"price (today|prediction|forecast|update|range on)|current price|live price|price of .+ (for|on|as of) |"
                  r"\b(today|now)\b.*\bprice\b.*\d{4}$|stock quote|price chart", re.I)


def get(url, tries=3):
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                raise RateLimited() from e
            if attempt == tries - 1:
                raise
        except Exception:
            if attempt == tries - 1:
                raise
        time.sleep(2 + attempt * 3)


class RateLimited(Exception):
    pass


def closes(ysym, rng, interval):
    q = urllib.parse.urlencode({"range": rng, "interval": interval, "includePrePost": "false"})
    res = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ysym)}?{q}"))
    res = res["chart"]["result"][0]
    ts = res.get("timestamp") or []
    cl = res["indicators"]["quote"][0].get("close") or []
    return [(t, c) for t, c in zip(ts, cl) if c is not None and c > 0]


def pct(a, b):
    return round((b / a - 1) * 100, 2)


def biggest(bars, n):
    """Biggest bar-over-bar moves, newest first among the chosen ones."""
    moves = [{"t": bars[i][0], "chg": pct(bars[i - 1][1], bars[i][1])} for i in range(1, len(bars))]
    moves.sort(key=lambda m: abs(m["chg"]), reverse=True)
    return sorted(moves[:n], key=lambda m: m["t"], reverse=True)


def window(t, bar):
    """Dates to search news for a bar starting at t (covers the evening before)."""
    d = datetime.fromtimestamp(t, timezone.utc).date()
    if bar == "1d":
        end = d + timedelta(days=1)
    elif bar == "1wk":
        end = d + timedelta(days=7)
    else:
        end = d.replace(day=calendar.monthrange(d.year, d.month)[1]) + timedelta(days=1)
    return d - timedelta(days=2), end


def news(query, after=None, before=None):
    q = query + (f" after:{after} before:{before}" if after else " when:2d")
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    root = ET.fromstring(get(url))
    lo = hi = None
    if after:
        lo = datetime.combine(after, datetime.min.time(), timezone.utc)
        hi = datetime.combine(before, datetime.min.time(), timezone.utc) + timedelta(days=1)
    out, seen = [], set()
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = (it.findtext("source") or "").strip()
        try:
            when = parsedate_to_datetime(it.findtext("pubDate"))
        except Exception:
            continue
        if lo and not (lo <= when <= hi):
            continue
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        key = title.lower()[:60]
        if not title or not link.startswith("https://") or key in seen or JUNK.search(title):
            continue
        seen.add(key)
        out.append({"h": title, "s": src, "u": link, "t": int(when.timestamp())})
        if len(out) == NEWS_PER_MOVE:
            break
    return out


def assets(html):
    """(name, symbol, news query) for each asset in index.html."""
    out = []
    for m in re.finditer(r'name:\s*"([^"]+)",\s*symbol:\s*"([^"]+)"(.*?)blurb:', html, re.S):
        name, sym, rest = m.groups()
        q = re.search(r'news:\s*"([^"]+)"', rest)
        out.append((name, sym, q.group(1) if q else f'"{name}" stock'))
    return list({a[1]: a for a in out}.values())


class Budget:
    def __init__(self, n):
        self.left, self.blocked, self.waited = n, False, False

    def ok(self):
        return self.left > 0 and not self.blocked


def one(name, sym, query, cache, used, budget):
    ys = yahoo_symbol(sym)
    now = int(time.time())
    daily = closes(ys, "2y", "1d")
    weekly = closes(ys, "5y", "1wk")
    monthly = closes(ys, "max", "1mo")
    out = {}

    def headlines(key, fetch):
        hit = cache.get(key)
        # recent moves can still be getting coverage, so refresh those for 3 days
        fresh = hit and (hit.get("final") or now - hit["at"] < 12 * 3600)
        if fresh:
            used[key] = hit
            return hit["news"]
        if not budget.ok():
            if hit:
                used[key] = hit
            return hit["news"] if hit else None
        try:
            budget.left -= 1
            try:
                items = fetch()
            except RateLimited:
                if budget.waited:
                    raise
                budget.waited = True   # back off once, then give up for this run
                time.sleep(90)
                items = fetch()
            time.sleep(PAUSE)
        except RateLimited:
            budget.blocked = True
            print("Google News rate limit hit; the rest fills in next run", file=sys.stderr)
            if hit:
                used[key] = hit
            return hit["news"] if hit else None
        except Exception as e:
            print(f"news failed {key}: {e}", file=sys.stderr)
            return hit["news"] if hit else None
        used[key] = {"news": items, "at": now, "final": False}
        return items

    # 1D: change on the latest bar and the last two days of headlines
    if len(daily) >= 2:
        out["1d"] = {"chg": pct(daily[-2][1], daily[-1][1]),
                     "news": headlines(f"{sym}|latest", lambda: news(query)) or []}

    for key, (bar, n) in PLAN.items():
        if key == "5d":
            bars = daily[-6:]
        elif key in ("1m", "3m", "12m"):
            start = months_ago(now, {"1m": 1, "3m": 3, "12m": 12}[key])
            i = next((i for i, b in enumerate(daily) if b[0] >= start), None)
            bars = daily[max(i - 1, 0):] if i is not None else []
        elif key == "60m":
            bars = weekly
        else:
            bars = monthly
        if len(bars) < 2:
            continue
        moves = biggest(bars, n)
        for mv in moves:
            a, b = window(mv["t"], bar)
            k = f"{sym}|{bar}|{a}"
            mv["bar"] = bar
            mv["news"] = headlines(k, lambda a=a, b=b: news(query, a, b))
            if k in used and now - mv["t"] > 3 * DAY:
                used[k]["final"] = True
        out[key] = {"chg": pct(bars[0][1], bars[-1][1]), "moves": moves}
    return out


def file_name(sym):
    return re.sub(r"[^A-Za-z0-9]", "_", sym) + ".json"


def main(index_path, prev_path, out_dir):
    html = open(index_path, encoding="utf-8").read()
    try:
        prev = json.load(open(prev_path, encoding="utf-8"))
        cache = prev.get("cache", {})
    except Exception:
        cache = {}
    for hit in cache.values():   # apply the current junk filter to saved headlines too
        hit["news"] = [n for n in hit["news"] if not JUNK.search(n["h"])]
    used, data, failed = {}, {}, []
    budget = Budget(MAX_FETCHES)
    items = assets(html)
    # Start at a different asset each hour so a throttled run doesn't always starve the same ones
    k = (int(time.time()) // 3600) % max(len(items), 1)
    for name, sym, query in items[k:] + items[:k]:
        try:
            data[sym] = one(name, sym, query, cache, used, budget)
        except Exception as e:
            failed.append(sym)
            print(f"FAILED {sym}: {e}", file=sys.stderr)
        time.sleep(0.4)
    if len(failed) > len(items) // 2:
        sys.exit(f"Too many failures ({len(failed)}/{len(items)}); not publishing")
    now = int(time.time())
    for sym, ranges in data.items():
        with open(f"{out_dir}/{file_name(sym)}", "w", encoding="utf-8") as f:
            json.dump({"updated": now, "symbol": sym, "ranges": ranges}, f, separators=(",", ":"))
    with open(f"{out_dir}/cache.json", "w", encoding="utf-8") as f:
        json.dump({"updated": now, "cache": used}, f, separators=(",", ":"))
    print(f"Wrote {len(data)} symbols, {len(failed)} failed, {MAX_FETCHES - budget.left} news searches"
          + (" (rate limited)" if budget.blocked else ""))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "index.html",
         sys.argv[2] if len(sys.argv) > 2 else "prev_cache.json",
         sys.argv[3] if len(sys.argv) > 3 else "moves")
