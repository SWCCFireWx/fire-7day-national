#!/usr/bin/env python3
"""
Import one year of NWCG SIT-209 data (the yearly Access database from wildfire.gov's SIT209 page)
into small CSV files the website can use:

  data/sit209/fire_days_<YEAR>.csv   one row per large fire per day it was reported:
      date, psa, gacc, incident, name, type, cause, acres, growth_acres, span_days, lat, lon
      * date: the day the growth happened (a report ending before noon counts for the day before)
      * acres: fire size at the end of that day; growth_acres: acres added since the previous report
      * span_days: days since the previous report (1 = a true one-day growth)
  data/sit209/pl_<YEAR>.csv          daily preparedness level: date, gacc, pl   (gacc NAT = national)

Works with both layouts NWCG has used: 2010-2013 (IMSR_* tables) and 2014 onward (SIT209_HISTORY_* tables).
Needs mdbtools (mdb-tables / mdb-export) on the PATH, or MDBTOOLS_BIN pointing at them.

Usage:  python scripts/sit209_import.py "path/to/2024 SIT DATA.accdb" [--year 2024]
Then:   python scripts/sit209_thresholds.py      (recomputes each PSA's top-5% large-fire size)
"""

import argparse
import csv
import io
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

csv.field_size_limit(1 << 30)
OUT = os.path.join(vw.DATA, "sit209")
FIRE_COLS = ["date", "psa", "gacc", "incident", "name", "type", "cause", "acres", "growth_acres", "span_days", "lat", "lon"]
PL_COLS = ["date", "gacc", "pl", "reported"]
# coordination-center dispatch ids -> the site's GACC codes (Great Basin was East/West before 2015)
CENTER = {"EACC": "EA", "EAC": "EA", "SWC": "SW", "SWCC": "SW", "NRC": "NR", "NRCC": "NR", "RMC": "RM", "RMCC": "RM",
          "NWC": "NW", "NWCC": "NW", "SAC": "SA", "SACC": "SA", "GBC": "GB", "GBCC": "GB", "EBC": "GB", "EBCC": "GB",
          "WBC": "GB", "WBCC": "GB", "ONC": "NC", "ONCC": "NC", "OSC": "SC", "OSCC": "SC", "ACC": "AK", "AICC": "AK",
          "NIC": "NAT", "NICC": "NAT"}
TO_ACRES = {"ACRES": 1.0, "SQ MILES": 640.0, "HECTARES": 2.47105, "SQUARE MILES": 640.0}


def mdb(cmd, *args):
    b = os.environ.get("MDBTOOLS_BIN", "")
    return subprocess.run([os.path.join(b, cmd) if b else cmd, *args], capture_output=True, check=True).stdout.decode("utf-8", "replace")


def norm(t):
    """Table names vary by year: '18_SIT209_HISTORY_X', 'SIT209_HISTORY_ X', 'SIT209_X', lower case."""
    return re.sub(r"^\d+_", "", t.strip()).replace(" ", "").upper()


_tables = {}


def tables(db):
    if db not in _tables:
        _tables[db] = [t for t in mdb("mdb-tables", "-1", db).split("\n") if t.strip()]
    return _tables[db]


def table(db, *names):
    """Rows of the first table whose name matches one of `names` (or ends with it); column names in upper case."""
    want = [norm(n) for n in names]
    hit = next((t for w in want for t in tables(db) if norm(t) == w), None) or \
        next((t for w in want for t in tables(db) if norm(t).endswith(w)), None)
    if not hit:
        return None
    rows = csv.DictReader(io.StringIO(mdb("mdb-export", db, hit)))
    return [{(k or "").strip().upper(): v for k, v in r.items()} for r in rows]


def xlsx_rows(path):
    """Report rows from NWCG's 2025-style spreadsheet, whose column names are cut to 25 characters."""
    import openpyxl
    full = ["INC209R_IDENTIFIER", "INC_IDENTIFIER", "REPORT_TO_DATE", "CURR_INCIDENT_AREA", "CURR_INC_AREA_UOM_IDENTIFIER",
            "CAUSE_IDENTIFIER", "POO_LATITUDE", "POO_LONGITUDE", "DISCOVERY_DATE", "INCIDENT_NAME", "INCIDENT_NUMBER",
            "INCTYP_IDENTIFIER"]
    wb = openpyxl.load_workbook(path, read_only=True)
    out = []
    for ws in wb.worksheets:
        it = ws.iter_rows(values_only=True)
        head = [str(h or "").strip().upper() for h in next(it, [])]
        col = {f: next((i for i, h in enumerate(head) if h and f.startswith(h)), None) for f in full}
        for row in it:
            out.append({f: ("" if i is None or row[i] is None or str(row[i]) == "None" else str(row[i])) for f, i in col.items()})
    return out


def when(s):
    for f in ("%m/%d/%y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y",
              "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), f)
        except (ValueError, AttributeError):
            pass
    return None


def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def growth_day(t):
    """A report ending before noon mostly covers the previous afternoon's burning."""
    return (t - timedelta(days=1)).date() if t.hour < 12 else t.date()


def reports_new(db, xlsx=None):
    """2014 onward: SIT209_HISTORY_INCIDENT_209_REPORTS (or NWCG's spreadsheet of it) + lookups."""
    rep = xlsx_rows(xlsx) if xlsx else (table(db, "SIT209_HISTORY_INCIDENT_209_REPORTS") or [])
    lk = {r["LUCODES_IDENTIFIER"]: r for r in table(db, "SIT209_HISTORY_SIT209_LOOKUP_CODES", "LOOKUP_CODES") or []}
    out = []
    for r in rep:
        typ = (lk.get(r.get("INCTYP_IDENTIFIER"), {}).get("ABBREVIATION") or "").upper()
        if typ not in ("WF", "CX"):
            continue
        uom = (lk.get(r.get("CURR_INC_AREA_UOM_IDENTIFIER"), {}).get("ABBREVIATION") or "ACRES").upper()
        a, t = num(r.get("CURR_INCIDENT_AREA")), when(r.get("REPORT_TO_DATE") or "")
        if a is None or t is None:
            continue
        out.append({"inc": r.get("INC_IDENTIFIER"), "name": (r.get("INCIDENT_NAME") or "").strip(), "type": typ,
                    "cause": (lk.get(r.get("CAUSE_IDENTIFIER"), {}).get("CODE_NAME") or "").strip(),
                    "t": t, "acres": a * TO_ACRES.get(uom, 1.0), "lat": num(r.get("POO_LATITUDE")), "lon": num(r.get("POO_LONGITUDE")),
                    "disc": when(r.get("DISCOVERY_DATE") or ""), "number": r.get("INCIDENT_NUMBER") or ""})
    return out


def reports_old(db):
    """2010-2013: IMSR_IMSR_209_INCIDENTS (one row per report, HOUR as hhmm)."""
    out = []
    for r in table(db, "IMSR_IMSR_209_INCIDENTS", "IMSR_IMSR_209_INCIDENTS_T") or []:
        typ = (r.get("TYPE_INC") or "").upper()
        if typ not in ("WF", "CX", "WFU"):
            continue
        d, a = when(r.get("REPORT_DATE") or ""), num(r.get("AREA"))
        if d is None or a is None:
            continue
        hh = re.sub(r"\D", "", r.get("HOUR") or "").zfill(4)[-4:]
        t = d.replace(hour=min(23, int(hh[:2] or 0)), minute=min(59, int(hh[2:] or 0)))
        lat, lon = num(r.get("LATITUDE")), num(r.get("LONGITUDE"))
        if lon is not None and lon > 0:
            lon = -lon                                   # stored without the minus sign
        out.append({"inc": r.get("INCIDENT_NUMBER"), "name": (r.get("INCIDENT_NAME") or "").strip(), "type": "WF",
                    "cause": {"L": "Natural", "H": "Human"}.get((r.get("CAUSE") or "").upper(), r.get("CAUSE") or ""),
                    "t": t, "acres": a * TO_ACRES.get((r.get("AREA_MEASUREMENT") or "ACRES").upper(), 1.0),
                    "lat": lat, "lon": lon, "disc": when(r.get("START_DATE") or ""), "number": r.get("INCIDENT_NUMBER") or ""})
    return out


def fire_days(reports, locate):
    by = defaultdict(list)
    for r in reports:
        by[r["inc"]].append(r)
    rows = []
    for inc, rs in by.items():
        rs.sort(key=lambda r: r["t"])
        days = {}
        for r in rs:                                     # the last report of each growth day
            days[growth_day(r["t"])] = r
        loc = next(((r["lat"], r["lon"]) for r in rs if r["lat"] and r["lon"]), (None, None))
        psa = locate(*loc) if loc[0] is not None else None
        prev_d, prev_a = None, 0.0
        first = rs[0]
        for d in sorted(days):
            r = days[d]
            if prev_d is None:
                disc = first["disc"].date() if first["disc"] else None
                span = (d - disc).days + 1 if disc and disc <= d else ""
                grow = r["acres"]                        # first report: everything since discovery
            else:
                span = (d - prev_d).days
                grow = max(0.0, r["acres"] - prev_a)
            rows.append({"date": d.isoformat(), "psa": psa or "", "gacc": gaccs.gacc_of(psa) if psa else "",
                         "incident": r["number"] or inc, "name": r["name"], "type": r["type"], "cause": r["cause"],
                         "acres": round(r["acres"]), "growth_acres": round(grow), "span_days": span,
                         "lat": round(loc[0], 4) if loc[0] is not None else "", "lon": round(loc[1], 4) if loc[1] is not None else ""})
            prev_d, prev_a = d, max(prev_a, r["acres"])
    rows.sort(key=lambda r: (r["date"], r["psa"], r["name"]))
    return rows


def preparedness(db):
    new = table(db, "SIT209_HISTORY_DISPATCH_OFFICES")
    if new is not None:
        offices = {o["DISPOFC_IDENTIFIER"]: o.get("DISPATCHID", "").upper() for o in new}
        daily = [(offices.get(d.get("DISPOFC_IDENTIFIER"), ""), d.get("RDATE"), d.get("PLEVEL"))
                 for d in table(db, "SIT209_HISTORY_DAILY_DISPATCHES", "DAILY_DISPATCHES") or []]
    else:
        daily = [((d.get("DI_DISPATCHID") or "").upper(), d.get("RDATE"), d.get("PLEVEL"))
                 for d in table(db, "IMSR_DAILY_DISPATCHES", "DAILY_DISPATCHES") or []]
    pl = {}
    for center, rd, lvl in daily:
        g, t, v = CENTER.get(center), when(rd or ""), num(lvl)
        if not g or not t or v is None or not 1 <= v <= 5:
            continue
        k = (t.date().isoformat(), g)
        pl[k] = max(pl.get(k, 0), int(v))                # East + West Great Basin -> the higher one
    # a level stays in effect until it's changed, and centers often enter it only when it changes:
    # carry each GACC's last entry forward day by day ("reported" marks the days it was entered)
    out, by = [], defaultdict(dict)
    for (d, g), v in pl.items():
        by[g][d] = v
    for g, days in by.items():
        ds = sorted(days)
        cur, cur_v, end = date.fromisoformat(ds[0]), None, date(int(ds[-1][:4]), 12, 31)
        while cur <= end:
            k = cur.isoformat()
            if k in days:
                cur_v = days[k]
            out.append({"date": k, "gacc": g, "pl": cur_v, "reported": 1 if k in days else ""})
            cur += timedelta(days=1)
    return sorted(out, key=lambda r: (r["date"], r["gacc"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("accdb")
    ap.add_argument("--year", type=int)
    ap.add_argument("--reports-xlsx", help="NWCG's separate spreadsheet of 209 reports (2025 came that way)")
    a = ap.parse_args()
    year = a.year or int(re.search(r"(20\d\d)", os.path.basename(a.accdb)).group(1))
    names = {norm(t) for t in tables(a.accdb)}
    if a.reports_xlsx:
        reports = reports_new(a.accdb, a.reports_xlsx)
    elif any(n.endswith("INCIDENT_209_REPORTS") for n in names):
        reports = reports_new(a.accdb)
    elif any(n.startswith("IMSR_IMSR_209_INCIDENTS") for n in names):
        reports = reports_old(a.accdb)
    else:
        reports = []
        print(f"{year}: this database has no daily 209 report table, so there's no fire growth for this year.")
    locate = vw.make_locator(vw.load_psas())
    rows = fire_days(reports, locate)
    rows = [r for r in rows if r["date"].startswith(str(year))]
    pl = [r for r in preparedness(a.accdb) if r["date"].startswith(str(year))]
    entered = sum(1 for r in pl if r["reported"])
    os.makedirs(OUT, exist_ok=True)
    vw.write_csv(os.path.join(OUT, f"fire_days_{year}.csv"), rows, FIRE_COLS)
    vw.write_csv(os.path.join(OUT, f"pl_{year}.csv"), pl, PL_COLS)
    inpsa = sum(1 for r in rows if r["psa"])
    print(f"{year}: {len(reports)} wildfire 209 reports -> {len(rows)} fire-days ({inpsa} inside a PSA), "
          f"{len({r['incident'] for r in rows})} fires; preparedness levels: {entered} entries, filled to {len(pl)} GACC-days")
    return 0


if __name__ == "__main__":
    sys.exit(main())
