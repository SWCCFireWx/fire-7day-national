#!/usr/bin/env python3
"""Burn Environment heat check: days far above normal, or several days in a row above normal.

Besides its written test (temperatures much above the typical PEAK fire-season max, with low RH), a Burn Environment
day also verifies when the heat is far outside normal FOR THE DATE:
    extreme  a station's max temp 15 F or more above its 1991-2020 normal for the date, with RH at or under the
             trigger's RH limit (15%) that day
    streak   3 days in a row at 7 F or more above normal at the station, with that RH limit met on the third day
A PSA-day counts when at least the trigger's usual number of stations (stations_needed, 2) meet either one.

Normals: NOAA NCEI nClimGrid 1991-2020 monthly gridded normals of max temperature (5 km; CONUS and Alaska files at
https://www.ncei.noaa.gov/pub/data/cirs/climgrid/normals/), taken at the grid point nearest each station and
interpolated to the day between mid-month values. Read once and kept per station in
data/<GACC>/history/station_normals.csv (station_id, lat, lon, m01..m12).

Station values come from the daily station files the site already keeps (data/<GACC>/history/station_days and
data/<GACC>/station_days). Writes data/<GACC>/history/heat_<YEAR>.csv:
    date, psa, extreme, streak, stations   (stations meeting extreme, streak, either)
    max_anom                               (largest departure from normal among the PSA's stations, F)
Run by the backfill workflow (only local files after the normals are saved); on its own: python scripts/heat_check.py
"""
import bisect
import calendar
import json
import os
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

NORMALS = {"us": "https://www.ncei.noaa.gov/pub/data/cirs/climgrid/normals/us_tmax_1991-2020_normal.dat",
           "ak": "https://www.ncei.noaa.gov/pub/data/cirs/climgrid/normals/ak_tmax_1991-2020_normal.dat"}
EXTREME_F, STREAK_F, STREAK_DAYS = 15, 7, 3
NORM_COLS = ["station_id", "lat", "lon"] + [f"m{m:02d}" for m in range(1, 13)]
HEAT_COLS = ["date", "psa", "extreme", "streak", "stations", "max_anom", "p90"]
P90_COLS = ["station_id", "md", "p90", "n"]
P90_Q, P90_WIN, P90_MIN = 0.95, 15, 30        # 95th percentile (top 5%), +-15 days around the date, at least 30 highs
# (the "p90" names in the files are historical: the value is the P90_Q percentile)
SEASON = (4, 9)                                # the top-10% test runs April through September
FORMAT = 1


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "fire-7day-verification"})
    for k in range(3):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.read()
        except Exception:
            if k == 2:
                raise
            time.sleep(5 * (k + 1))


_GRID = {}


def grid(area):
    """{(round(lat*24), round(lon*24)): [12 monthly normals F]} for one area ('us' or 'ak')."""
    if area not in _GRID:
        g = {}
        for line in get(NORMALS[area]).decode("ascii", "replace").splitlines():
            p = line.split()
            if len(p) < 14:
                continue
            try:
                la, lo, vals = float(p[0]), float(p[1]), [float(x) for x in p[2:14]]
            except ValueError:
                continue
            if any(v < -900 for v in vals):
                continue
            g[(round(la * 24), round(lo * 24))] = vals
        _GRID[area] = g
        print(f"Heat check: {area} normals grid read ({len(g):,} points)")
    return _GRID[area]


def nearest(g, la, lo):
    """The nearest grid point's normals, searching outward up to ~1/4 degree (coastal and edge stations)."""
    i, j = round(la * 24), round(lo * 24)
    for r in range(0, 7):
        best, bd = None, None
        for di in range(-r, r + 1):
            for dj in range(-r, r + 1):
                v = g.get((i + di, j + dj))
                if v is not None:
                    d = di * di + dj * dj
                    if bd is None or d < bd:
                        best, bd = v, d
        if best:
            return best
    return None


def station_normals(code):
    """Read or build data/<G>/history/station_normals.csv for the GACC's stations."""
    hd = os.path.join(gaccs.gacc_dir(code), "history")
    path = os.path.join(hd, "station_normals.csv")
    have = {r["station_id"]: r for r in vw.read_csv(path)} if os.path.exists(path) else {}
    st = vw.read_csv(os.path.join(gaccs.gacc_dir(code), "stations.csv"))
    missing = [s for s in st if s.get("station_id") and s["station_id"] not in have and s.get("lat") and s.get("lon")]
    if missing:
        area = "ak" if code == "AK" else "us"
        g = grid(area)
        for s in missing:
            v = nearest(g, float(s["lat"]), float(s["lon"]))
            if v:
                have[s["station_id"]] = {"station_id": s["station_id"], "lat": s["lat"], "lon": s["lon"],
                                         **{f"m{m + 1:02d}": round(v[m], 1) for m in range(12)}}
        os.makedirs(hd, exist_ok=True)
        vw.write_csv(path, sorted(have.values(), key=lambda r: r["station_id"]), NORM_COLS)
        print(f"Heat check: {code}: normals for {len(have)} stations")
    return {k: [float(r[f"m{m:02d}"]) for m in range(1, 13)] for k, r in have.items()}


def daily_normals(months):
    """{'MM-DD': normal} for every day of a leap year, linear between mid-month values (the 15th)."""
    mids = [(date(2023, 12, 15), months[11])] + [(date(2024, m, 15), months[m - 1]) for m in range(1, 13)] + [(date(2025, 1, 15), months[0])]
    keys = [x[0] for x in mids]
    out, d = {}, date(2024, 1, 1)
    while d.year == 2024:
        i = bisect.bisect_right(keys, d)
        (d0, v0), (d1, v1) = mids[i - 1], mids[i]
        out[d.strftime("%m-%d")] = v0 + (v1 - v0) * (d - d0).days / (d1 - d0).days
        d += timedelta(days=1)
    return out


def b_rule(code):
    """(rh_max, stations_needed) for the GACC's Burn Environment trigger, or None when it has none."""
    try:
        cfg = json.load(open(os.path.join(os.path.dirname(gaccs.DATA), "config", "gaccs", f"{code}.json")))
    except (OSError, ValueError):
        return None
    for s in (cfg.get("criteria_sets") or {}).values():
        for t in s.get("triggers") or []:
            if (t.get("letter") or "").upper() == "B":
                months = set(t.get("months") or range(SEASON[0], SEASON[1] + 1))   # e.g. SW: May-July only
                return float(t.get("rh_max") or 15), 2, months
    return None


def station_days(code):
    """{station: {date: (max_temp, min_rh)}} from both station_days folders and the 2015-2022 temperature history."""
    out = defaultdict(dict)
    for base in (os.path.join(gaccs.gacc_dir(code), "history", "climo_days"), os.path.join(gaccs.gacc_dir(code), "history", "station_days"),
                 os.path.join(gaccs.gacc_dir(code), "station_days")):
        if not os.path.isdir(base):
            continue
        for f in sorted(os.listdir(base)):
            if not f.endswith(".csv"):
                continue
            for r in vw.read_csv(os.path.join(base, f)):
                try:
                    t = float(r["max_temp_f"]) if r.get("max_temp_f") not in ("", None) else None
                    h = float(r["min_rh"]) if r.get("min_rh") not in ("", None) else None
                except ValueError:
                    continue
                if t is not None:
                    out[r["station_id"]][r["date"]] = (t, h)
    return out


def station_p90(days):
    """{'MM-DD': (p90, n)} for April through September from a station's {date: (max, rh)}: the 95th percentile of its
    highs within 15 days of that date, over every year on hand."""
    by = defaultdict(list)
    for ds, (t, h) in days.items():
        m = int(ds[5:7])
        if 3 <= m <= 10:
            by[(date(2024, m, min(int(ds[8:10]), calendar.monthrange(2024, m)[1])) - date(2024, 1, 1)).days].append(t)
    out, d = {}, date(2024, SEASON[0], 1)
    while d.month <= SEASON[1]:
        j = (d - date(2024, 1, 1)).days
        vals = sorted(v for k in range(j - P90_WIN, j + P90_WIN + 1) for v in by.get(k, ()))
        if len(vals) >= P90_MIN:
            out[d.strftime("%m-%d")] = (vals[min(len(vals) - 1, int(P90_Q * len(vals)))], len(vals))
        d += timedelta(days=1)
    return out


def run_gacc(code):
    rule = b_rule(code)
    if not rule:
        return 0
    rh_max, need, months = rule
    try:
        norms = station_normals(code)
    except Exception as e:                      # the normals are for the far-above-normal test only; the top-10% test goes on
        print(f"Heat check: {code}: normals unavailable this run ({str(e)[:120]})")
        norms = {}
    psa_of = {s["station_id"]: (s.get("psa") or "").upper() for s in vw.read_csv(os.path.join(gaccs.gacc_dir(code), "stations.csv"))}
    sd = station_days(code)
    per = defaultdict(lambda: {"extreme": 0, "streak": 0, "stations": 0, "max_anom": None, "p90": 0})
    p90rows = []
    for sid, days in sd.items():
        if not psa_of.get(sid):
            continue
        q = station_p90(days)
        p90rows += [{"station_id": sid, "md": md, "p90": round(v), "n": n} for md, (v, n) in sorted(q.items())]
        for ds, (t, h) in days.items():
            if ds < "2023" or int(ds[5:7]) not in months or h is None or h > rh_max:
                continue
            v = q.get(ds[5:])
            if v and t >= v[0]:
                per[(ds, psa_of[sid])]["p90"] += 1
    vw.write_csv(os.path.join(gaccs.gacc_dir(code), "history", "station_p90.csv"), p90rows, P90_COLS)
    for sid, days in sd.items():
        p, nm = psa_of.get(sid), norms.get(sid)
        if not p or not nm:
            continue
        dn = daily_normals(nm)
        anom = {ds: t - dn[ds[5:]] for ds, (t, h) in days.items()}
        for ds, (t, h) in days.items():
            a = anom[ds]
            rec = per[(ds, p)]
            rec["max_anom"] = a if rec["max_anom"] is None else max(rec["max_anom"], a)
            if h is None or h > rh_max:
                continue
            d = date.fromisoformat(ds)
            ext = a >= EXTREME_F
            stk = all(anom.get((d - timedelta(days=i)).isoformat(), -99) >= STREAK_F for i in range(STREAK_DAYS))
            rec["extreme"] += ext
            rec["streak"] += stk
            rec["stations"] += ext or stk
    by_year = defaultdict(list)
    for (ds, p), r in per.items():
        if ds < "2023":
            continue
        by_year[ds[:4]].append({"date": ds, "psa": p, "extreme": r["extreme"], "streak": r["streak"], "stations": r["stations"],
                                "max_anom": "" if r["max_anom"] is None else round(r["max_anom"], 1), "p90": r["p90"]})
    hd = os.path.join(gaccs.gacc_dir(code), "history")
    for y, rows in by_year.items():
        vw.write_csv(os.path.join(hd, f"heat_{y}.csv"), sorted(rows, key=lambda r: (r["date"], r["psa"])), HEAT_COLS)
    met = sum(1 for (ds, p), r in per.items() if ds >= "2023" and r["p90"] >= need)
    print(f"Heat check: {code}: {met:,} PSA-days with {need}+ stations at or above their 95th percentile high, RH {rh_max:g}% or less")
    return met


def run(codes=None, deadline=None, idx=None):
    if not codes:
        codes = sorted(d for d in os.listdir(gaccs.DATA) if os.path.isfile(os.path.join(gaccs.DATA, d, "stations.csv")))
    for c in codes:
        if deadline and time.time() > deadline:
            print("Heat check: out of time this run")
            break
        try:
            run_gacc(c)
        except Exception as e:
            print(f"Heat check: {c} not updated ({e})")
    if idx is not None:
        idx["heat"] = {"checked_utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), "format": FORMAT,
                       "extreme_f": EXTREME_F, "streak_f": STREAK_F, "streak_days": STREAK_DAYS}


if __name__ == "__main__":
    run(sys.argv[1:] or None)
