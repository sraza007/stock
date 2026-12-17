"""Screen US-listed stocks under $5 for the "Under $5" tab and write under5.json.

Two lists, rebuilt on every run so new companies show up on their own:
  growth  priced $1-$5, market cap and volume above a floor, and revenue up
          at least MIN_REV_GROWTH % on a year earlier
  new     started trading in the last NEW_DAYS days and priced under $5

Sources (all free, no API keys):
  Nasdaq stock screener   every US-listed stock: price, market cap, volume, IPO year
  Nasdaq revenue tables   quarterly revenue by fiscal year, from company filings
  Yahoo chart             first trading day and 3-month change (same endpoint as fetch_hilo)
  Nasdaq company profile  what the company does
  Google News RSS         latest headlines

The previous under5.json is read so each stock keeps the date it first joined
the list, and descriptions don't have to be fetched again.
Runs in GitHub Actions (see .github/workflows/under5.yml). Standard library only.
"""
import gzip, json, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from fetch_hilo import yahoo_symbol

# ---- Screen settings: change these to widen or tighten the list ----
MIN_PRICE, MAX_PRICE = 1.00, 5.00   # under $1 risks delisting, so the growth list starts at $1
MIN_CAP = 100e6                     # market cap floor for the growth list (filters out shells)
MIN_VOLUME = 200_000                # shares traded on the last session, so it can actually be bought and sold
MIN_REV_GROWTH = 25                 # % revenue growth vs. a year earlier
MIN_QTR_REVENUE = 10e6              # latest quarter; Nasdaq rounds to whole $ millions, so small
MIN_QTR_REVENUE_AGO = 3e6           # bases would give rough growth figures
MAX_GROWTH = 24                     # cards in the growth list
NEW_DAYS = 365                      # "new listing" window
NEW_MIN_CAP = 25e6
MAX_NEW = 12
NEWS_PER_STOCK = 5
NEWS_PAUSE = 6                    # seconds between Google News searches (it throttles quick bursts)
CACHE_VERSION = 2                 # bump when the revenue rules change, to drop old lookups
REV_CACHE_DAYS = 5               # revenue only changes quarterly, so reuse lookups for a few days
REVENUE_MINUTES = 9                # time limit for that step
MAX_REVENUE_LOOKUPS = 450        # biggest first; keeps a run to a few minutes
# ---------------------------------------------------------------------

DAY = 86400
BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/131.0 Safari/537.36",
           "Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9",
           "Accept-Encoding": "gzip", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"}
YAHOO = {"User-Agent": "Mozilla/5.0 (markets-board under5)"}
EXCHANGES = {"nasdaq": "NASDAQ", "nyse": "NYSE", "amex": "AMEX"}
# warrants, rights, units, preferreds and notes trade under their own symbols; skip them
NOT_COMMON = re.compile(r"\b(warrants?|rights?|units?|preferred|notes? due|debentures?|subordinated)\b|%", re.I)
JUNK_NEWS = re.compile(r"price (today|prediction|forecast|target)|stock quote|price chart|penny stocks? to (buy|watch)", re.I)


class RateLimited(Exception):
    pass


def get(url, headers, tries=3, timeout=30):
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                return gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503) and "news.google" in url:
                raise RateLimited() from e
            if attempt == tries - 1:
                raise
        except Exception:
            if attempt == tries - 1:
                raise
        time.sleep(2 + attempt * 4)


def num(s):
    s = re.sub(r"[^0-9.\-]", "", str(s or ""))
    try:
        return float(s)
    except ValueError:
        return None


def clean_name(name):
    """'Acme Corp. Class A Common Stock' -> 'Acme Corp.'"""
    n = re.sub(r"\s+(Class [A-Z] )?(Common Stock|Ordinary Shares?|American Depositary Shares?|ADS|"
               r"Common Shares?|Shares of Beneficial Interest|Subordinate Voting Shares).*$", "", name, flags=re.I)
    return n.strip(" ,") or name


# ---------------- universe ----------------
def universe():
    out = {}
    for ex, tv_ex in EXCHANGES.items():
        url = f"https://api.nasdaq.com/api/screener/stocks?tableonly=true&download=true&exchange={ex}"
        rows = json.loads(get(url, BROWSER, timeout=60))["data"]["rows"]
        for r in rows:
            sym = (r.get("symbol") or "").strip().replace("/", ".")
            name = (r.get("name") or "").strip()
            price = num(r.get("lastsale"))
            if not sym or not price or "^" in sym or NOT_COMMON.search(name):
                continue
            out[sym] = {"t": sym, "sym": f"{tv_ex}:{sym}", "name": clean_name(name), "price": price,
                        "cap": num(r.get("marketCap")) or 0, "vol": num(r.get("volume")) or 0,
                        "ipo": int(num(r.get("ipoyear")) or 0), "country": r.get("country") or "",
                        "industry": r.get("industry") or "", "sector": r.get("sector") or ""}
        print(f"{ex}: {len(rows)} rows")
        time.sleep(1)
    return out


# ---------------- revenue growth (Nasdaq's revenue tables, from company filings) ----------------
def nasdaq(path):
    body = get("https://api.nasdaq.com/api" + path, BROWSER, tries=2, timeout=12)
    time.sleep(0.35)
    return json.loads(body) if body else {}


def money(v):
    """'$12,345' / '$1.2B' / '$345.6M' / '12,345(m)' -> float (units only need to be consistent)"""
    v = str(v or "").strip()
    n = num(v.split("(")[0])
    if n is None:
        return None
    u = v.upper()
    return n * (1e9 if "B" in u else 1e6 if "M" in u else 1e3 if "K" in u else 1)


DEBUG_LEFT = [2]


def revenue(t):
    """{"g": % growth, "now": latest revenue, "per": label} from the latest quarter vs. a year earlier,
    falling back to the last two fiscal years."""
    d = nasdaq(f"/company/{urllib.parse.quote(t)}/revenue?limit=1")
    if DEBUG_LEFT[0] > 0:
        DEBUG_LEFT[0] -= 1
        print(f"sample revenue response for {t}: {json.dumps(d)[:1500]}")
    table = ((d or {}).get("data") or {}).get("revenueTable") or {}
    headers = table.get("headers") or {}
    cols = [k for k in headers if k != "value1"]   # one column per fiscal year, newest first
    quarter, revs = None, []
    for row in table.get("rows") or []:
        label = (row.get("value1") or "").strip()
        if label.lower().startswith("revenue") and quarter:
            revs.append((quarter, [money(row.get(c)) for c in cols]))
        elif label and not re.match(r"(eps|dividends?)", label, re.I):
            quarter = label
    revs = [(q, v) for q, v in revs if not re.match(r"(ttm|totals?)\b", q, re.I)]
    year = lambda c: (re.search(r"\d{4}", str(headers.get(c))) or [headers.get(c)])[0]
    for yi in range(len(cols) - 1):   # newest fiscal year that has a reported quarter
        for q, vals in reversed(revs):
            now, ago = vals[yi], vals[yi + 1]
            if now and ago and ago >= MIN_QTR_REVENUE_AGO:
                label = re.sub(r"\s*\(.*?\)", "", q).strip()
                return {"g": round((now / ago - 1) * 100, 1), "now": now, "q": True,
                        "per": f"{label} quarter, FY{year(cols[yi])} vs FY{year(cols[yi + 1])}"}
    # fallback: annual income statement
    d = nasdaq(f"/company/{urllib.parse.quote(t)}/financials?frequency=1")
    inc = ((d or {}).get("data") or {}).get("incomeStatementTable") or {}
    h = inc.get("headers") or {}
    for row in inc.get("rows") or []:
        if (row.get("value1") or "").strip().lower() == "total revenue":
            a, b = money(row.get("value2")), money(row.get("value3"))
            if a and b and b > 0:
                return {"g": round((a / b - 1) * 100, 1), "now": a * 1000, "q": False,
                        "per": f"fiscal year to {h.get('value2', '')} vs prior year"}
    return None


# ---------------- per-stock details ----------------
def chart(t):
    q = urllib.parse.urlencode({"range": "6mo", "interval": "1d"})
    body = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_symbol('X:' + t))}?{q}", YAHOO)
    res = json.loads(body)["chart"]["result"][0]
    cl = [c for c in (res["indicators"]["quote"][0].get("close") or []) if c]
    meta = res.get("meta", {})
    out = {"first": meta.get("firstTradeDate"), "last": meta.get("regularMarketPrice") or (cl[-1] if cl else None)}
    ts = res.get("timestamp") or []
    if cl and ts:
        start = ts[-1] - 91 * DAY
        base = next((c for t0, c in zip(ts, res["indicators"]["quote"][0]["close"]) if c and t0 >= start), None)
        if base and len(cl) > 40:
            out["chg3m"] = round((cl[-1] / base - 1) * 100, 1)
    return out


def profile(t):
    body = get(f"https://api.nasdaq.com/api/company/{urllib.parse.quote(t)}/company-profile", BROWSER, tries=2, timeout=12)
    d = (json.loads(body) or {}).get("data") or {} if body else {}
    desc = ((d.get("CompanyDescription") or {}).get("value") or "").strip()
    return re.sub(r"\s+", " ", desc)


def news(name):
    q = f'"{name}" stock when:14d'
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    root = ET.fromstring(get(url, YAHOO))
    out, seen = [], set()
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = (it.findtext("source") or "").strip()
        try:
            when = int(parsedate_to_datetime(it.findtext("pubDate")).timestamp())
        except Exception:
            continue
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        key = title.lower()[:60]
        if not title or not link.startswith("https://") or key in seen or JUNK_NEWS.search(title):
            continue
        seen.add(key)
        out.append({"h": title, "s": src, "u": link, "t": when})
    out.sort(key=lambda n: n["t"], reverse=True)
    return out[:NEWS_PER_STOCK]


# ---------------- main ----------------
def main(prev_path, out_path, prev_cache_path="prev_rev_cache.json", cache_out="rev_cache.json"):
    now = int(time.time())
    try:
        old = json.load(open(prev_cache_path, encoding="utf-8"))
        rcache = old.get("rev", {}) if old.get("v") == CACHE_VERSION else {}
    except Exception:
        rcache = {}
    rcache = {k: v for k, v in rcache.items() if now - v.get("at", 0) < REV_CACHE_DAYS * DAY}

    def cached_revenue(t):
        if t in rcache:
            return rcache[t]["r"]
        r = revenue(t)   # exceptions aren't cached, so failures are retried next run
        rcache[t] = {"r": r, "at": now}
        return r

    try:
        prev = {s["sym"]: s for s in json.load(open(prev_path, encoding="utf-8")).get("stocks", [])}
    except Exception:
        prev = {}

    stocks = universe()
    if len(stocks) < 2000:
        sys.exit(f"Only {len(stocks)} stocks from the Nasdaq screener; not publishing")
    # Growth list: cheap, liquid enough, and revenue rising fast
    pool = [s for s in stocks.values()
            if MIN_PRICE <= s["price"] < MAX_PRICE and s["cap"] >= MIN_CAP and s["vol"] >= MIN_VOLUME]
    pool.sort(key=lambda s: -s["cap"])
    pool = pool[:MAX_REVENUE_LOOKUPS]
    print(f"revenue for {len(pool)} stocks, {sum(1 for s in pool if s['t'] in rcache)} already cached")
    g_cands, rev_ok, rev_fail, skipped = [], 0, 0, 0
    t0 = time.time()
    for i, s in enumerate(pool):
        if i and i % 25 == 0:
            print(f"  {i}/{len(pool)} looked up, {rev_ok} with revenue, {rev_fail} failed, {time.time() - t0:.0f}s")
        if i == 15 and rev_ok == 0 and not rcache:
            sys.exit("First 15 revenue lookups found nothing; not publishing")
        if time.time() - t0 > REVENUE_MINUTES * 60 and s["t"] not in rcache:
            skipped += 1   # out of time: the rest get looked up next run
            continue
        try:
            rev = cached_revenue(s["t"])
        except Exception as e:
            rev_fail += 1
            print(f"revenue failed {s['t']}: {e}", file=sys.stderr)
            continue
        if not rev:
            continue
        rev_ok += 1
        small = rev["now"] < (MIN_QTR_REVENUE if rev["q"] else MIN_QTR_REVENUE * 4)
        if rev["g"] >= MIN_REV_GROWTH and not small:
            g_cands.append({**s, "rev": rev})
    print(f"revenue found for {rev_ok}, failed {rev_fail}, left for next run {skipped}; growth candidates: {len(g_cands)}")
    if rev_ok < (len(pool) - skipped) // 4:
        sys.exit("Too few revenue lookups worked; not publishing")
    g_cands.sort(key=lambda s: s["rev"]["g"], reverse=True)

    # New listings: IPO year this year or last, then confirmed by the first trading day
    this_year = datetime.fromtimestamp(now, timezone.utc).year
    n_cands = [s for s in stocks.values()
               if s["ipo"] >= this_year - 1 and 0 < s["price"] < MAX_PRICE and s["cap"] >= NEW_MIN_CAP]
    print(f"new-listing candidates: {len(n_cands)}")

    picked, failed = {}, 0
    def details(s):
        nonlocal failed
        try:
            c = chart(s["t"])
        except Exception as e:
            failed += 1
            print(f"chart failed {s['t']}: {e}", file=sys.stderr)
            return None
        time.sleep(0.3)
        if c.get("last"):
            s["price"] = round(c["last"], 4)
        s["first"], s["chg3m"] = c.get("first"), c.get("chg3m")
        return s

    for s in g_cands:
        if sum(1 for p in picked.values() if p.get("growth")) >= MAX_GROWTH:
            break
        s = details(s)
        if s and MIN_PRICE <= s["price"] < MAX_PRICE:
            s["growth"] = True
            picked[s["sym"]] = s
    for s in sorted(n_cands, key=lambda s: -s["cap"]):
        if sum(1 for p in picked.values() if p.get("new")) >= MAX_NEW:
            break
        if s["sym"] in picked:
            p = picked[s["sym"]]
            if p.get("first") and now - p["first"] <= NEW_DAYS * DAY:
                p["new"] = True
            continue
        s = details(s)
        if s and s.get("first") and now - s["first"] <= NEW_DAYS * DAY and s["price"] < MAX_PRICE:
            s["new"] = True
            try:
                s["rev"] = cached_revenue(s["t"])
            except Exception:
                s["rev"] = None
            picked[s["sym"]] = s
    if failed > 20 and failed > len(picked):
        sys.exit(f"Yahoo chart failed for {failed} stocks; not publishing")

    # Descriptions (kept from the last run for a week) and fresh headlines
    blocked = waited = False
    # stocks without headlines yet go first, in case Google News cuts the run short
    for s in sorted(picked.values(), key=lambda s: bool(prev.get(s["sym"], {}).get("news"))):
        old = prev.get(s["sym"], {})
        s["since"] = old.get("since", now if prev else 0)   # first-ever run: nothing is "just added"
        if old.get("desc") and now - old.get("descAt", 0) < 7 * DAY:
            s["desc"], s["descAt"] = old["desc"], old["descAt"]
        else:
            try:
                s["desc"], s["descAt"] = profile(s["t"]), now
            except Exception as e:
                s["desc"], s["descAt"] = old.get("desc", ""), old.get("descAt", 0)
                print(f"profile failed {s['t']}: {e}", file=sys.stderr)
            time.sleep(0.5)
        s["news"] = old.get("news", [])
        if not blocked:
            try:
                try:
                    s["news"] = news(s["name"])
                except RateLimited:
                    if waited:
                        raise
                    waited = True   # back off once, then give up for this run
                    print("Google News rate limit hit; waiting 90s", file=sys.stderr)
                    time.sleep(90)
                    s["news"] = news(s["name"])
                time.sleep(NEWS_PAUSE)
            except RateLimited:
                blocked = True
                print("Google News still rate limited; keeping older headlines", file=sys.stderr)
            except Exception as e:
                print(f"news failed {s['t']}: {e}", file=sys.stderr)
        for k in ("ipo", "t"):
            s.pop(k, None)
        s["desc"] = s["desc"][:1200]

    out = sorted(picked.values(), key=lambda s: (not s.get("new"), -(s.get("rev") or {}).get("g", 0)))
    doc = {"updated": now, "screened": len(stocks),
           "rules": {"minPrice": MIN_PRICE, "maxPrice": MAX_PRICE, "minCap": MIN_CAP, "minVolume": MIN_VOLUME,
                     "minRevGrowth": MIN_REV_GROWTH, "newDays": NEW_DAYS},
           "stocks": out}
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    with open(cache_out, "w", encoding="utf-8") as f:
        json.dump({"v": CACHE_VERSION, "updated": now, "rev": rcache}, f, separators=(",", ":"))
    print(f"Wrote {len(out)} stocks ({sum(1 for s in out if s.get('growth'))} growth, "
          f"{sum(1 for s in out if s.get('new'))} new) from {len(stocks)} screened")


if __name__ == "__main__":
    a = sys.argv[1:] + [None] * 4
    main(a[0] or "prev_under5.json", a[1] or "under5.json", a[2] or "prev_rev_cache.json", a[3] or "rev_cache.json")
