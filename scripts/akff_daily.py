#!/usr/bin/env python3
"""Alaska's daily CFFDRS fire weather indices (FFMC, DMC, DC, ISI, BUI, FWI) from Alaska Fire & Fuels (AKFF).

AKFF (akff.mesowest.org, run by MesoWest for AICC) is the Alaska interagency FWI database; Alaska's PSA dryness
thresholds are set on its values. Its Download page posts a form back to https://akff.mesowest.org/download/:
    dtype=daily, psa=AK00, daily-startdate=YYYYMMDD, daily-enddate=YYYYMMDD   (+ the date pickers' own fields)
and gets a CSV of every station in that PSA for those days.

Writes
AKFF's daily file: "!" comment lines, then STATIONID, NAME, WIMS_ID, DATE (YYYYMMDD), HR, ATF (temp F), RHP (RH %),
WSM (wind mph), PREC (rain in), FFMC, DMC, DC, ISI, BUI, FWI, DSR, CDSR, adjective ratings; times are UTC (HR 22 is the
afternoon observation, the same Alaska day).
    data/AK/history/akff_stations_<YEAR>.csv   date, psa, station, ffmc, dmc, dc, isi, bui, fwi, temp, rh, wind, precip
    data/AK/history/akff_psa_<YEAR>.csv        date, psa, stations, and the median of each index over the PSA's stations
                                               (the 7-Day Outlook uses PSA medians too)
Progress is kept in data/history.json under "akff". Past years are read once (2015 on); the current season's last
two weeks are read again each run, since AKFF revises recent days. Run by the backfill workflow; on its own:
    python scripts/akff_daily.py
"""
import csv
import re
import io
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

URL = "https://akff.mesowest.org/download/"
FIRST_YEAR = 2015
IDX_PATH = os.path.join(gaccs.DATA, "history.json")
VARS = ["ffmc", "dmc", "dc", "isi", "bui", "fwi", "temp", "rh", "wind", "precip"]
ST_COLS = ["date", "psa", "station"] + VARS
PSA_COLS = ["date", "psa", "stations"] + VARS
# header words -> our names (first match wins; AKFF's exact names are printed in the log the first time)
ALIASES = {
    "station": ["stationid", "stid", "station_id", "stationid", "station", "akff_id", "id"],
    "date": ["date", "obs_date", "valid_date", "day", "date_time", "datetime", "valid"],
    "ffmc": ["ffmc"], "dmc": ["dmc"], "dc": ["dc"], "isi": ["isi"], "bui": ["bui"], "fwi": ["fwi"],
    "temp": ["atf", "temp", "temperature", "air_temp", "t", "temp_f", "tmp"],
    "rh": ["rhp", "rh", "relative_humidity", "relh"],
    "wind": ["wsm", "ws", "wind", "wind_speed", "wspd", "wind_mph"],
    "precip": ["prec", "precip", "rain", "precip_24hr", "pcp", "precipitation", "rn24", "ppt"],
}


class _KeepPost(urllib.request.HTTPRedirectHandler):
    """If AKFF moves (support moved from MesoWest to Synoptic Data on Nov 1, 2026), follow the move and post again,
    instead of urllib's default of turning the form into an empty GET."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        print(f"AKFF: the download page moved to {newurl}; following it (update URL in scripts/akff_daily.py if this keeps appearing)")
        return urllib.request.Request(newurl, data=req.data, method="POST", headers=dict(req.header_items()))


_opener = urllib.request.build_opener(_KeepPost)


# The AKFF form also has hourly and other date pickers, and the server wants their fields filled in even for a daily
# download ("Missing argument sy-h!"). Fields it asked for are remembered here and sent from then on.
_extra = {"sy-h", "sm-h", "sd-h", "sh-h", "ey-h", "em-h", "ed-h", "eh-h"}
_MISSING = re.compile(r"Missing argument\s+([\w\-]+)", re.I)


def _value(name, d0, d1):
    """A value for a date-picker field named like sy-h (start year, hourly) or hourly-enddate."""
    n = name.lower()
    m = re.fullmatch(r"([se])([ymdh])-\w+", n)
    if m:
        d = d0 if m.group(1) == "s" else d1
        return {"y": d.year, "m": d.month, "d": d.day, "h": 0 if m.group(1) == "s" else 23}[m.group(2)]
    if n.endswith("startdate"):
        return d0.strftime("%Y%m%d")
    if n.endswith("enddate"):
        return d1.strftime("%Y%m%d")
    return ""


def _send(f):
    body = urllib.parse.urlencode(f).encode()
    req = urllib.request.Request(URL, data=body, method="POST", headers={
        "User-Agent": "fire-7day-verification", "Content-Type": "application/x-www-form-urlencoded", "Referer": URL})
    for k in range(3):
        try:
            with _opener.open(req, timeout=180) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            if k == 2:
                raise
            time.sleep(5 * (k + 1))


def post(psa, d0, d1):
    f = {"dtype": "daily", "stid": "", "area": "", "fwz": "", "psa": psa,
         "sy-d": d0.year, "sm-d": d0.month, "sd-d": d0.day, "ey-d": d1.year, "em-d": d1.month, "ed-d": d1.day,
         "daily-startdate": d0.strftime("%Y%m%d"), "daily-enddate": d1.strftime("%Y%m%d")}
    for _ in range(25):                        # each answer can name one more missing field
        for name in _extra:
            f.setdefault(name, _value(name, d0, d1))
        text = _send(f)
        m = _MISSING.search(text[:2000])
        if not m or m.group(1) in f:
            return text
        print(f"AKFF: the form also wants '{m.group(1)}'; adding it")
        _extra.add(m.group(1))
    return text


_shown = set()


def parse(text, psa):
    """Rows {date, psa, station, ffmc, ...} from AKFF's CSV, whatever its exact header."""
    if text.lstrip().startswith("<"):
        raise RuntimeError("AKFF answered with a web page, not a CSV: " + " ".join(text.split())[:160])
    lines = [ln for ln in text.splitlines() if ln.strip()]
    hi = next((i for i, ln in enumerate(lines[:40]) if "ffmc" in ln.lower()), None)
    if hi is None:                              # no header: not a data file (or AKFF changed it); don't count it as read
        raise RuntimeError("no FFMC column in AKFF's answer: " + " ".join(text.split())[:160])
    delim = max([",", "\t", ";", "|"], key=lines[hi].count)
    head = [h.strip().strip('"').lower().replace(" ", "_") for h in next(csv.reader([lines[hi]], delimiter=delim))]
    col = {}
    for k, names in ALIASES.items():
        for n in names:
            hit = next((i for i, h in enumerate(head) if h == n), None)
            if hit is None:
                hit = next((i for i, h in enumerate(head) if h.startswith(n + "_") or h.endswith("_" + n)), None)
            if hit is not None:
                col[k] = hit
                break
    if "head" not in _shown:
        _shown.add("head")
        print(f"AKFF: columns {head}")
        print(f"AKFF: using " + ", ".join(f"{k}={head[i]}" for k, i in col.items()))
    if "date" not in col:
        raise RuntimeError(f"no date column in {head}")
    out = []
    for p in csv.reader(lines[hi + 1:], delimiter=delim):
        try:
            raw = p[col["date"]].strip()
        except IndexError:
            continue
        digits = "".join(ch for ch in raw if ch.isdigit())
        if "/" in raw and len(raw.split("/")) == 3:            # m/d/Y
            m, d, y = raw.split()[0].split("/")
            ds = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        elif len(digits) >= 8:
            ds = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
        else:
            continue
        r = {"date": ds, "psa": psa, "station": p[col["station"]].strip() if "station" in col and col["station"] < len(p) else ""}
        for v in VARS:
            try:
                x = p[col[v]].strip() if v in col else ""
                r[v] = round(float(x), 1) if x not in ("", "NA", "nan", "None", "-9999", "M") else ""
            except (ValueError, IndexError):
                r[v] = ""
        if any(r[v] != "" for v in ("ffmc", "dmc", "bui")):
            out.append(r)
    return out


def psa_medians(rows):
    by = defaultdict(list)
    for r in rows:
        by[(r["date"], r["psa"])].append(r)
    out = []
    for (d, p), rs in sorted(by.items()):
        m = {"date": d, "psa": p, "stations": len({r["station"] for r in rs}) or len(rs)}
        for v in VARS:
            xs = [r[v] for r in rs if r[v] != ""]
            m[v] = round(statistics.median(xs), 1) if xs else ""
        out.append(m)
    return out


def write_year(hd, y, psa, rows):
    """Replace this PSA's rows for year y (or the dates covered) in both files."""
    days = {r["date"] for r in rows}
    for name, cols, new in (("akff_stations", ST_COLS, rows), ("akff_psa", PSA_COLS, psa_medians(rows))):
        path = os.path.join(hd, f"{name}_{y}.csv")
        old = [r for r in vw.read_csv(path) if not (r["psa"] == psa and r["date"] in days)] if os.path.exists(path) else []
        vw.write_csv(path, sorted(old + new, key=lambda r: (r["date"], r["psa"], r.get("station", ""))), cols)


def ak_psas():
    codes = set()
    hd = os.path.join(gaccs.gacc_dir("AK"), "history")
    for f in sorted(os.listdir(hd)) if os.path.isdir(hd) else []:
        if f.startswith("forecasts_") and f.endswith(".csv"):
            codes |= {r["psa"].upper() for r in vw.read_csv(os.path.join(hd, f)) if r.get("psa")}
    return sorted(codes)


def run(deadline=None, idx=None):
    own = idx is None
    if own:
        idx = json.load(open(IDX_PATH)) if os.path.exists(IDX_PATH) else {}
    st = idx.setdefault("akff", {})
    done = {p: set(v) for p, v in (st.get("done") or {}).items()}
    psas = ak_psas()
    if not psas:
        print("AKFF: no Alaska forecasts found; skipped")
        return
    hd = os.path.join(gaccs.gacc_dir("AK"), "history")
    os.makedirs(hd, exist_ok=True)
    today = date.today()

    def save():
        st.update(done={p: sorted(v) for p, v in done.items()}, psas=psas,
                  checked_utc=time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()))
        if own:
            with open(IDX_PATH, "w") as fh:
                json.dump(idx, fh, indent=1, sort_keys=True)

    # 1. this season's last two weeks, every run (Apr through Oct)
    if 4 <= today.month <= 10:
        d0, d1 = today - timedelta(days=14), today
        n = 0
        for p in psas:
            if deadline and time.time() > deadline:
                break
            try:
                rows = parse(post(p, d0, d1), p)
            except Exception as e:
                print(f"AKFF: {p} recent days not read ({e})")
                continue
            if rows:
                write_year(hd, today.year, p, rows)
                n += len(rows)
        st["recent_through"] = today.isoformat()
        print(f"AKFF: recent two weeks refreshed ({n} station-days)")
    # 2. past years, one PSA-year per request, oldest first
    cur = st.setdefault("current_read", {})          # the current year is read whole once a day
    todo = [(y, p) for y in range(FIRST_YEAR, today.year + 1) for p in psas
            if y not in done.get(p, set()) and not (y == today.year and cur.get(p) == today.isoformat())]
    got = 0
    for y, p in todo:
        if deadline and time.time() > deadline:
            print("AKFF: out of time this run; the next run continues")
            break
        d0, d1 = date(y, 1, 1), min(date(y, 12, 31), today)
        try:
            rows = parse(post(p, d0, d1), p)
        except Exception as e:
            print(f"AKFF: {p} {y} not read ({e}); will try again next run")
            continue
        write_year(hd, y, p, rows)
        if y < today.year:                     # the current year stays open: it's re-read (daily) until it ends
            done.setdefault(p, set()).add(y)
        else:
            cur[p] = today.isoformat()
        got += 1
        print(f"AKFF: {p} {y}: {len(rows)} station-days from {len({r['station'] for r in rows})} stations")
        save()
    left = sum(1 for y, p in todo if y not in done.get(p, set()) and y < today.year)
    st["left"] = left
    save()
    print(f"AKFF: {got} PSA-years read this run, {left} to go")


if __name__ == "__main__":
    run()
