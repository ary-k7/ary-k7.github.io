#!/usr/bin/env python3
"""Build markets.json for the Markets page. Standard library only.

    python3 tools/fetch_markets.py --out markets.json [--previous old-markets.json]
                                   [--config src/data/markets-config.json]

Reads the instruments and calendar settings from src/data/markets-config.json (the page reads
the same file). One request to TradingView's public quote feed returns the last price, the day's
change, the week's change and the 52-week range for every instrument; a second request returns
the economic calendar. Neither needs a key.

The quote feed has no price history, so each instrument's daily history is carried over from
--previous and today's value is added to it on every run. tools/seed_history.mjs fills in the
past year once. If the quotes or the calendar fail, that part is copied from --previous and a
note goes into "warnings". The output is only written when something usable was fetched; the
exit code is non-zero only if nothing was.
"""
import argparse, datetime as dt, json, os, re, sys, time, urllib.error, urllib.request

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
ORIGIN = "https://in.tradingview.com"
COLUMNS = ["close", "change", "change_abs", "Perf.W", "price_52_week_high", "price_52_week_low"]
HISTORY_DAYS = 370
CURVE_DAYS = 400
warnings = []


def get(url, headers=None, data=None, timeout=30, tries=3, backoff=(5, 20, 60)):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as fh:
                return fh.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 - report and retry
            last = e
            if i < tries - 1:
                time.sleep(backoff[i])
    raise RuntimeError(f"{url}: {last}")


def r(x, nd):
    return None if x is None else round(x, nd)


def fetch_quotes(tickers):
    body = json.dumps({"symbols": {"tickers": tickers}, "columns": COLUMNS}).encode()
    raw = get("https://scanner.tradingview.com/global/scan", data=body,
              headers={"Content-Type": "application/json", "Origin": ORIGIN})
    out = {}
    for item in json.loads(raw).get("data", []):
        out[item["s"]] = dict(zip(COLUMNS, item["d"]))
    return out


def add_today(history, today, value, nd):
    """Carry the history forward: replace today's point or append it, and keep about a year."""
    hist = [h for h in (history or []) if h[0] != today]
    weekend = dt.date.fromisoformat(today).weekday() >= 5
    # At weekends most markets are shut: only add a point if the value actually moved.
    if not (weekend and hist and hist[-1][1] == r(value, nd)):
        hist.append([today, r(value, nd)])
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=HISTORY_DAYS)).isoformat()
    return [h for h in hist if h[0] >= cutoff]


def quote_row(spec, q, prev_row, today):
    unit = spec.get("unit", "price")
    last = q["close"]
    if last is None:
        raise RuntimeError("no last price")
    if unit == "yield":
        nd = 3
        chg1d = None if q["change_abs"] is None else q["change_abs"] * 100          # basis points
        # The feed gives the week's move as a percentage of the yield; turn it into basis points.
        chg1w = None if q["Perf.W"] is None else (last - last / (1 + q["Perf.W"] / 100)) * 100
    else:
        nd = 4 if abs(last) < 20 else 2
        chg1d, chg1w = q["change"], q["Perf.W"]
    return {
        "id": spec["id"], "name": spec["name"], "unit": unit,
        "last": r(last, nd), "chg1d": r(chg1d, 2), "chg1w": r(chg1w, 2),
        "hi52": r(q["price_52_week_high"], nd), "lo52": r(q["price_52_week_low"], nd),
        "asOf": today, "freq": "daily",
        "history": add_today((prev_row or {}).get("history"), today, last, nd),
    }


def spread_row(spec, done, prev_row, today):
    """Long yield minus short yield, in basis points."""
    a, b = done[spec["source"]["long"]], done[spec["source"]["short"]]
    last = (a["last"] - b["last"]) * 100
    def diff(key):
        return None if a[key] is None or b[key] is None else a[key] - b[key]
    hist = add_today((prev_row or {}).get("history"), today, last, 1)
    vals = [v for _, v in hist]
    return {
        "id": spec["id"], "name": spec["name"], "unit": "bp",
        "last": r(last, 1), "chg1d": r(diff("chg1d"), 1), "chg1w": r(diff("chg1w"), 1),
        # The 52-week range of a spread comes from its own history, once that has been seeded.
        "hi52": r(max(vals), 1) if len(vals) >= 200 else None,
        "lo52": r(min(vals), 1) if len(vals) >= 200 else None,
        "asOf": today, "freq": "daily", "history": hist,
    }


def fetch_calendar(cfg):
    """Events from daysBack ago to daysForward ahead, asked for a month at a time.

    High-importance events and anything a preset looks for are kept for the whole range.
    Medium-importance events are kept only near today (mediumBack / mediumForward days),
    which keeps the file small.
    """
    now = dt.datetime.now(dt.timezone.utc)
    start = (now - dt.timedelta(days=cfg["daysBack"])).replace(hour=0, minute=0, second=0, microsecond=0)
    end = (now + dt.timedelta(days=cfg["daysForward"])).replace(hour=23, minute=59, second=59, microsecond=0)
    med_from = now - dt.timedelta(days=cfg.get("mediumBack", 28))
    med_to = now + dt.timedelta(days=cfg.get("mediumForward", 14))
    codes = ",".join(c["code"] for c in cfg["countries"])
    pres = [(p["country"], re.compile(p["match"], re.I)) for p in cfg["presets"]]
    seen, out = set(), []
    lo = start
    while lo < end:
        hi = min(lo + dt.timedelta(days=31), end)
        url = ("https://economic-calendar.tradingview.com/events?from=" + lo.strftime("%Y-%m-%dT%H:%M:%S.000Z")
               + "&to=" + hi.strftime("%Y-%m-%dT%H:%M:%S.000Z") + "&countries=" + codes)
        data = json.loads(get(url, headers={"Origin": ORIGIN}))
        if data.get("status") != "ok":
            raise RuntimeError("calendar status " + str(data.get("status")))
        for e in data["result"]:
            if e["id"] in seen:
                continue
            when = dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
            imp = e.get("importance", -1)
            wanted = any(e["country"] == c and rx.search(e["title"]) for c, rx in pres)
            if not (imp >= 1 or wanted or (imp >= 0 and med_from <= when <= med_to)):
                continue
            seen.add(e["id"])
            out.append({
                "id": e["id"], "time": e["date"].replace(".000Z", "Z"), "country": e["country"],
                "title": e["title"], "importance": imp if imp >= 0 else 0,
                "actual": e.get("actual"), "forecast": e.get("forecast"), "previous": e.get("previous"),
                "unit": e.get("unit") or "", "scale": e.get("scale") or "", "period": e.get("period") or "",
            })
        lo = hi
        time.sleep(0.5)
    out.sort(key=lambda x: (x["time"], x["country"], x["title"]))
    return out



# ---------------- Yield curves ----------------

def tenor_years(label):
    n = int(label[:-1])
    return n / 12 if label.endswith("M") else float(n)


def tenor_order(labels):
    return sorted(labels, key=tenor_years)


def trim_curve(dates, rows, today):
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=CURVE_DAYS)).isoformat()
    keep = [i for i, d in enumerate(dates) if d >= cutoff]
    return [dates[i] for i in keep], [rows[i] for i in keep]


def curve_out(spec, tenors, by_date, today, source_note=""):
    tenors = tenor_order(tenors)
    dates = sorted(by_date)
    rows = [[by_date[d].get(t) for t in tenors] for d in dates]
    dates, rows = trim_curve(dates, rows, today)
    if not dates:
        raise RuntimeError("no curve points")
    return {"id": spec["id"], "name": spec["name"], "title": spec.get("title", spec["name"]),
            "note": spec.get("note", ""), "tenors": tenors, "years": [round(tenor_years(t), 4) for t in tenors],
            "dates": dates, "values": rows, "asOf": dates[-1]}


def fetch_treasury(spec, today):
    """US Treasury daily par yield curve, this year and last, straight from the Treasury."""
    import csv, io
    cols = {"1 Mo": "1M", "2 Mo": "2M", "3 Mo": "3M", "4 Mo": "4M", "6 Mo": "6M", "1 Yr": "1Y", "2 Yr": "2Y",
            "3 Yr": "3Y", "5 Yr": "5Y", "7 Yr": "7Y", "10 Yr": "10Y", "20 Yr": "20Y", "30 Yr": "30Y"}
    by_date = {}
    year = int(today[:4])
    for y in (year - 1, year):
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
               f"{y}/all?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv")
        for row in csv.DictReader(io.StringIO(get(url))):
            m, d_, yy = row["Date"].split("/")
            day = f"{yy}-{m}-{d_}"
            by_date[day] = {t: float(row[k]) for k, t in cols.items() if row.get(k) not in (None, "", "N/A")}
    return curve_out(spec, list(cols.values()), by_date, today)


def fetch_fbil_ois(spec, today):
    """FBIL's MIBOR-OIS curve (1 month to 5 years). The public site publishes the history as JSON."""
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=CURVE_DAYS + 5)).isoformat()
    url = f"https://www.fbil.org.in/wasdm/miborois/fetchfiltered?fromDate={start}&toDate={today}&authenticated=false"
    rows = json.loads(get(url, headers={"Referer": "https://www.fbil.org.in/"}))
    by_date, tenors = {}, set()
    for x in rows:
        tenors.add(x["tenorName"])
        by_date.setdefault(x["processRunDate"][:10], {})[x["tenorName"]] = round(float(x["rate"]), 3)
    return curve_out(spec, list(tenors), by_date, today)


def fetch_fbil_fwd(spec, today):
    """FBIL's USD/INR forward premia, 1 to 12 months, as annualised % of spot."""
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=CURVE_DAYS + 5)).isoformat()
    url = f"https://www.fbil.org.in/wasdm/fwdpremia/fetchfiltered?fromDate={start}&toDate={today}&authenticated=false"
    rows = json.loads(get(url, headers={"Referer": "https://www.fbil.org.in/"}))
    by_date, tenors = {}, set()
    for x in rows:
        t = x["tenorName"]
        if not (t.endswith("M") and t[:-1].isdigit()) or x.get("rate") in (None, ""):
            continue
        tenors.add(t)
        by_date.setdefault(x["processRunDate"][:10], {})[t] = round(float(x["rate"]), 4)
    return curve_out(spec, list(tenors), by_date, today)


def fetch_gsec(spec, today, prev):
    """Indian government bond yields. The quote feed has no history, so each run adds today's curve
    to the history carried from --previous (tools/seed_curves.mjs fills in the past once)."""
    tickers = spec["source"]["tickers"]
    q = fetch_quotes(list(tickers.values()))
    now = {t: round(q[tk]["close"], 3) for t, tk in tickers.items() if tk in q and q[tk]["close"] is not None}
    if len(now) < 4:
        raise RuntimeError("too few tenors quoted")
    by_date = {}
    if prev:
        for d_, row in zip(prev["dates"], prev["values"]):
            by_date[d_] = {t: v for t, v in zip(prev["tenors"], row) if v is not None}
    weekend = dt.date.fromisoformat(today).weekday() >= 5
    last = by_date[max(by_date)] if by_date else None
    if not (weekend and last and all(last.get(t) == v for t, v in now.items())):
        by_date[today] = now
    return curve_out(spec, list(tickers), by_date, today)


def build_curves(cfg, prev, today):
    prev_by = {c_["id"]: c_ for c_ in prev.get("curves", [])}
    out = []
    for spec in cfg.get("curves", []):
        kind = spec["source"]["type"]
        try:
            if kind == "treasury":
                out.append(fetch_treasury(spec, today))
            elif kind == "fbil-fwd":
                out.append(fetch_fbil_fwd(spec, today))
            elif kind == "fbil-ois":
                out.append(fetch_fbil_ois(spec, today))
            else:
                out.append(fetch_gsec(spec, today, prev_by.get(spec["id"])))
        except Exception as e:  # noqa: BLE001
            warnings.append(f"curve {spec['id']}: {e}")
            if spec["id"] in prev_by:
                out.append({**prev_by[spec["id"]], "stale": True})
                warnings.append(f"curve {spec['id']}: kept previous curve (as of {prev_by[spec['id']]['asOf']})")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--config", default=os.path.join(here, "..", "src", "data", "markets-config.json"))
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    prev = {}
    if a.previous and os.path.exists(a.previous):
        try:
            prev = json.load(open(a.previous))
        except Exception as e:  # noqa: BLE001
            warnings.append(f"previous file unreadable: {e}")
    prev_rows = {r_["id"]: r_ for b in prev.get("boards", []) for r_ in b["rows"]}
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    specs = [s_ for b in cfg["boards"] for s_ in b["rows"]]

    fetched, quotes = 0, {}
    try:
        quotes = fetch_quotes([s_["source"]["ticker"] for s_ in specs if s_["source"]["type"] == "tv"])
        if not quotes:
            raise RuntimeError("quote feed came back empty")
    except Exception as e:  # noqa: BLE001
        warnings.append(f"quotes: {e}")

    done = {}
    for spec in sorted(specs, key=lambda s_: s_["source"]["type"] == "spread"):   # spreads last
        p_ = prev_rows.get(spec["id"])
        try:
            if spec["source"]["type"] == "spread":
                row = spread_row(spec, done, p_, today)
            else:
                q = quotes.get(spec["source"]["ticker"])
                if q is None:
                    raise RuntimeError(f"no quote for {spec['source']['ticker']}")
                row = quote_row(spec, q, p_, today)
            fetched += 1
        except Exception as e:  # noqa: BLE001
            warnings.append(f"{spec['id']}: {e}")
            if not p_:
                continue
            row = {**p_, "name": spec["name"], "stale": True}
            warnings.append(f"{spec['id']}: kept previous values (as of {row['asOf']})")
        done[spec["id"]] = row
    boards = [{"id": b["id"], "title": b["title"], "note": b.get("note", ""),
               "rows": [done[x["id"]] for x in b["rows"] if x["id"] in done]} for b in cfg["boards"]]

    try:
        calendar = fetch_calendar(cfg["calendar"])
        if not calendar:
            raise RuntimeError("calendar came back empty")
        fetched += 1
    except Exception as e:  # noqa: BLE001
        warnings.append(f"calendar: {e}")
        calendar = prev.get("calendar", [])
        if calendar:
            warnings.append("calendar: kept previous events")

    curves = build_curves(cfg, prev, today)
    if curves:
        fetched += 1

    for w in warnings:
        print("warning:", w, file=sys.stderr)
    if fetched == 0:
        print("nothing could be fetched; not writing", file=sys.stderr)
        return 1
    result = {
        "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "warnings": warnings, "boards": boards, "curves": curves, "calendar": calendar,
    }
    tmp = a.out + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(result, fh, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, a.out)
    print(f"wrote {a.out}: {sum(len(b['rows']) for b in boards)} rows, {len(calendar)} events, {len(curves)} curves, "
          f"{os.path.getsize(a.out) // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
