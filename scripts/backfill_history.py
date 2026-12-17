#!/usr/bin/env python3
"""
Backfill past years (2020 up to the start of the nightly archive) for every GACC.

The past forecasts themselves come from the NPSG archive export and are saved once in
data/<GACC>/history/forecasts_<YEAR>.csv (issue_date, lead_day, psa, dryness_code, trigger).
This script fills in what was observed on those days, the same way the nightly run does:

  1. New fire starts (NIFC WFIGS, by discovery day) -> history/starts_<YEAR>.csv
     * Lightning confirmed automatically where a PSA had more than lightning_auto_starts
       lightning starts that day                     -> history/lightning_auto.csv
     * New large fires (final size >= fire_min_acres) on their discovery day -> history/fires_<YEAR>.csv
       (day-by-day growth of older fires can't be rebuilt: NIFC keeps only each fire's latest size)
  2. Weather: hourly RAWS (FEMS), ASOS/AWOS (Iowa Environmental Mesonet) and daily max ERC / BI
     (FEMS), a week at a time, checked against each GACC's current criteria
                                                     -> history/observed_<YEAR>.csv
     Only the daily results are kept (no hourly files), so past years are not re-checked when the
     criteria change later.

Newest weeks go first. Each run works for --minutes and then stops, so the hourly GitHub Action
picks up where the last run left off. When everything is done each run finishes in seconds.
Progress is in data/history.json.

Usage: python scripts/backfill_history.py [--minutes 45] [--gacc SW] [--skip-starts] [--skip-weather]
"""

import argparse
import csv
import io
import json
import os
import sys
import time
import urllib.parse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import update_fires as uf  # noqa: E402
import verify_weather as vw  # noqa: E402

FIRST_YEAR = 2023      # PSA boundaries changed before 2023, so earlier forecasts aren't comparable
LIGHTNING_BASE_FIRST = 2020   # lightning starts only, counted in today's PSAs, to set the high-lightning-day cutoffs
INDEX = os.path.join(vw.DATA, "history.json")
AUTO_COLS = ["date", "psa", "trigger", "notes"]
FC_COLS = ["issue_date", "lead_day", "psa", "dryness_code", "trigger"]
WEEK = 7
NIFC_HISTORY_LAYERS = ["WFIGS_Incident_Locations", "WFIGS_Incident_Locations_YearToDate"]


def hdir(g):
    p = os.path.join(gaccs.gacc_dir(g), "history")
    os.makedirs(p, exist_ok=True)
    return p


def years_of(g, kind):
    d = os.path.join(gaccs.gacc_dir(g), "history")
    if not os.path.isdir(d):
        return []
    return sorted(int(f[len(kind) + 1:-4]) for f in os.listdir(d) if f.startswith(kind + "_") and f.endswith(".csv"))


def load_index():
    try:
        with open(INDEX) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_index(idx, codes):
    idx["gaccs"] = {g: {k: years_of(g, k) for k in ("forecasts", "observed", "starts", "fires", "flashes", "mrms_flashes", "akff_psa", "heat", "rain")} |
                    {"lightning_auto": os.path.exists(os.path.join(gaccs.gacc_dir(g), "history", "lightning_auto.csv"))}
                    for g in codes if os.path.isdir(os.path.join(gaccs.gacc_dir(g), "history"))}
    idx["years"] = sorted({y for v in idx["gaccs"].values() for y in v["forecasts"]})
    idx["updated_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(INDEX, "w") as fh:
        json.dump(idx, fh, indent=1, sort_keys=True)


def prune_before(first_year, codes, idx):
    """Remove past-year files (forecasts, observed, starts, fires) and auto Lightning rows from before first_year."""
    gone = 0
    for g in codes:
        h = os.path.join(gaccs.gacc_dir(g), "history")
        for f in os.listdir(h):
            m = __import__("re").match(r"(forecasts|observed|starts|fires)_(\d{4})\.csv$", f)
            if m and int(m.group(2)) < first_year:
                os.remove(os.path.join(h, f))
                gone += 1
        ap = os.path.join(h, "lightning_auto.csv")
        if os.path.exists(ap):
            rows = vw.read_csv(ap)
            keep = [r for r in rows if r["date"][:4] >= str(first_year)]
            if len(keep) != len(rows):
                vw.write_csv(ap, keep, AUTO_COLS)
    idx["starts_done"] = [y for y in idx.get("starts_done") or [] if y >= first_year]
    if gone:
        print(f"Removed {gone} past-year files from before {first_year}.")


def first_date(path, col="date"):
    ds = [r[col] for r in vw.read_csv(path) if r.get(col)]
    return min(ds) if ds else None


def history_codes():
    return sorted(g for g in os.listdir(vw.DATA) if os.path.isdir(os.path.join(vw.DATA, g, "history")))


# ------------------------------------------------------------------ 1. fire starts, auto Lightning, new large fires
def nifc_month(start, end):
    """Wildfires discovered from start (inclusive) to end (exclusive), from the all-years WFIGS layer."""
    if vw.MOCK_DIR:
        return uf.mock(f"wfigs_hist_{start:%Y-%m}.json", "wfigs.json")
    for layer in NIFC_HISTORY_LAYERS:
        if layer.endswith("YearToDate") and start.year != date.today().year:
            continue                                   # that layer only holds the current year
        rng = f"FireDiscoveryDateTime >= TIMESTAMP '{start} 00:00:00' AND FireDiscoveryDateTime < TIMESTAMP '{end} 00:00:00'"
        for where in [rng + " AND IncidentTypeCategory = 'WF'", rng,
                      f"FireDiscoveryDateTime >= DATE '{start}' AND FireDiscoveryDateTime < DATE '{end}'"]:
            feats = uf.query(layer, where)
            if feats is not None:
                return feats
    return None


def baseline_lightning_starts(psas, idx, codes):
    """Lightning starts for 2020-2022, counted in today's PSA boundaries, used only to set each PSA's
    high-lightning-day cutoffs (no forecasts or verification for those years).
    Writes data/<GACC>/history/lightning_base_<YEAR>.csv (date, psa, lightning)."""
    locate = vw.make_locator(psas)
    done = set(idx.get("lightning_base_done") or [])
    for y in range(LIGHTNING_BASE_FIRST, FIRST_YEAR):
        if y in done:
            continue
        feats, m = [], date(y, 1, 1)
        while m.year == y:
            nm = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
            got = nifc_month(m, nm)
            if got is None:
                print(f"Lightning starts {y} (for cutoffs): NIFC didn't answer for {m:%B}; will try again next run")
                return
            feats += got
            m = nm
        if not feats:
            print(f"Lightning starts {y} (for cutoffs): NIFC returned nothing; will try again next run")
            return
        starts = [x for x in uf.start_list(feats, locate) if x[2] == "lightning"]
        for g in codes:
            cfg = gaccs.load_config(g)
            tz = ZoneInfo(cfg.get("timezone", "America/Denver"))
            g_psas = sorted(p for p in psas if gaccs.gacc_of(p) == g)
            if not g_psas:
                continue
            counts = defaultdict(int)
            for psa, ms, grp in starts:
                if gaccs.gacc_of(psa) == g:
                    counts[(datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(tz).date().isoformat(), psa)] += 1
            rows, d = [], date(y, 1, 1)
            while d.year == y:                         # every day, so quiet days count as zero
                for p in g_psas:
                    rows.append({"date": d.isoformat(), "psa": p, "lightning": counts.get((d.isoformat(), p), 0)})
                d += timedelta(days=1)
            vw.write_csv(os.path.join(hdir(g), f"lightning_base_{y}.csv"), rows, ["date", "psa", "lightning"])
        print(f"Lightning starts {y} (for cutoffs): {len(starts)} lightning-caused starts in a PSA")
        done.add(y)
        idx["lightning_base_done"] = sorted(done)
        save_index(idx, codes)


def backfill_starts(psas, idx, codes, only=None):
    """Whole calendar years at a time, up to the first day the nightly run counted."""
    locate = vw.make_locator(psas)
    live = [first_date(os.path.join(gaccs.gacc_dir(g), "starts.csv")) for g in codes]
    live_from = min([d for d in live if d] or [date.today().isoformat()])
    done = set(idx.get("starts_done") or [])
    # fires are recorded down to each GACC's smallest PSA threshold; when that changes, redo the years
    fmin = {g: gaccs.fire_record_min(g) for g in codes}
    if idx.get("fires_min") != fmin:
        print(f"Fire size thresholds changed ({idx.get('fires_min')} -> {fmin}); fetching past fires again")
        done = set()
    # a GACC that just got PSA boundaries (Alaska) needs its past fires placed too
    have = sorted({gaccs.gacc_of(p) for p in psas} & set(codes))
    prev = idx.get("starts_gaccs") or [g for g in have if g != "AK"]      # before this was kept, Alaska had no boundaries
    if set(have) - set(prev):
        print(f"PSA boundaries now cover {', '.join(sorted(set(have) - set(prev)))}; fetching past fires again")
        done = set()
    for y in range(FIRST_YEAR, int(live_from[:4]) + 1):
        if y in done:
            continue
        stop = min(date(y + 1, 1, 1), date.fromisoformat(live_from))
        feats, m = [], date(y, 1, 1)
        while m < stop:
            nm = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
            got = nifc_month(m, min(nm, stop))
            if got is None:
                print(f"Fire starts {y}: NIFC didn't answer for {m:%B}; will try again next run")
                return
            feats += got
            m = nm
        if not feats:
            print(f"Fire starts {y}: NIFC returned no wildfires for the whole year; will try again next run")
            return
        starts, fires = uf.start_list(feats, locate), uf.incidents(feats, locate)
        print(f"Fire starts {y}: {len(feats)} wildfire records, {len(starts)} located in a PSA")
        for g in codes:
            if only and g != only:
                continue
            cfg = gaccs.load_config(g)
            tz = ZoneInfo(cfg.get("timezone", "America/Denver"))
            g_psas = sorted(p for p in psas if gaccs.gacc_of(p) == g)
            days, d = [], date(y, 1, 1)
            while d < stop:
                days.append(d.isoformat())
                d += timedelta(days=1)
            if not days or not g_psas:
                continue
            counts = {(dd, p): {"date": dd, "psa": p, "starts": 0, "lightning": 0, "human": 0, "other": 0} for dd in days for p in g_psas}
            for psa, ms, grp in starts:
                dd = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(tz).date().isoformat()
                if (dd, psa) in counts:
                    counts[(dd, psa)]["starts"] += 1
                    counts[(dd, psa)][grp] += 1
            vw.write_csv(os.path.join(hdir(g), f"starts_{y}.csv"), sorted(counts.values(), key=lambda r: (r["date"], r["psa"])), uf.START_COLS)

            # Lightning confirmed automatically (same rule as the nightly run)
            has_l = any(t.get("letter") == "L" for st in (cfg.get("criteria_sets") or {}).values() if isinstance(st, dict)
                        for t in st.get("triggers", []))
            limit = cfg.get("lightning_auto_starts", uf.AUTO_L_DEFAULT)
            ap = os.path.join(hdir(g), "lightning_auto.csv")
            auto = [r for r in vw.read_csv(ap) if not r["date"].startswith(str(y))]
            if has_l and limit not in (None, "", False):
                auto += [{"date": c["date"], "psa": c["psa"], "trigger": "L",
                          "notes": f"auto: {c['lightning']} lightning starts that day (NIFC); {c['starts']} starts in all"}
                         for c in counts.values() if c["lightning"] > float(limit)]
            vw.write_csv(ap, sorted(auto, key=lambda r: (r["date"], r["psa"])), AUTO_COLS)

            # new large fires on their discovery day
            min_ac = gaccs.fire_record_min(g, cfg)     # smallest PSA threshold; the website applies each PSA's own
            rows = []
            for f in fires.values():
                if gaccs.gacc_of(f["psa"]) != g or f["acres"] < min_ac:
                    continue
                dd = datetime.fromtimestamp(f["disc_ms"] / 1000, tz=timezone.utc).astimezone(tz).date()
                if dd.year == y and dd < stop:
                    rows.append({"date": dd.isoformat(), "psa": f["psa"], "fire_name": f["name"], "acres": int(round(f["acres"])),
                                 "cause": f["cause"], "source_id": f["sid"], "total_acres": int(round(f["acres"])),
                                 "notes": f"past year: new fire, {int(round(f['acres'])):,} ac final size, counted on its discovery day "
                                          "(day-by-day growth isn't available for past years)"})
            vw.write_csv(os.path.join(hdir(g), f"fires_{y}.csv"), sorted(rows, key=lambda r: (r["date"], r["psa"], r["fire_name"])), uf.COLS)
            n_auto = sum(1 for r in auto if r["date"].startswith(str(y)))
            print(f"  {g} {y}: {sum(c['starts'] for c in counts.values())} starts, {n_auto} auto Lightning days, {len(rows)} new large fires")
        done.add(y)
        idx["starts_done"] = sorted(done)
        if all(yy in done for yy in range(FIRST_YEAR, int(live_from[:4]) + 1)):
            idx["fires_min"] = fmin
            idx["starts_gaccs"] = have
        save_index(idx, codes)
    if all(yy in done for yy in range(FIRST_YEAR, int(live_from[:4]) + 1)):
        idx["fires_min"] = fmin
        idx["starts_gaccs"] = have


# ------------------------------------------------------------------ lightning-start baseline per PSA
PCTS = (70, 75, 80, 85, 90, 95)
BASE_COLS = ["year", "psa", "avg_window_total", "lightning_days", "years_used", "window_days"] + [f"p{q}" for q in PCTS]


def percentile(vals, q):
    v = sorted(vals)
    k = max(0, min(len(v) - 1, int(round(q / 100 * len(v) + 0.5)) - 1))     # nearest rank
    return v[k]


HO = {"gap": 3, "back": 14, "max": 2}      # the same holdover rule as the website (index.html, setStarts)


def without_holdovers(days, flashes=None, flash_last=""):
    """{date: lightning starts} with holdovers set to 0 (fires found days after their storm), as on the website.
    Where NOAA flash counts ({date: flashes}) cover the day: no flashes from HO gap days before to the day after,
    but some within HO back days. Otherwise: HO max or fewer starts, none in the HO gap days before, some within
    HO back days."""
    out = dict(days)
    for ds, n in days.items():
        if not n:
            continue
        d0 = date.fromisoformat(ds)
        if flashes is not None and flash_last and (d0 + timedelta(days=1)).isoformat() <= flash_last:
            fl = lambda i: flashes.get((d0 - timedelta(days=i)).isoformat(), 0)
            if not any(fl(i) for i in range(-1, HO["gap"] + 1)) and any(fl(i) for i in range(HO["gap"] + 1, HO["back"] + 1)):
                out[ds] = 0
            continue
        if n > HO["max"]:
            continue
        at = lambda i: days.get((d0 - timedelta(days=i)).isoformat(), 0)
        if any(at(i) for i in range(1, HO["gap"] + 1)):
            continue
        if any(at(i) for i in range(HO["gap"] + 1, HO["back"] + 1)):
            out[ds] = 0
    return out


def lightning_baseline(codes):
    """Each PSA's cutoffs for a 'high lightning day', set once per fire season from the seasons before it.

    For every PSA and day: the running total of new lightning starts over the window (the day plus the next days).
    'Lightning days' are windows with at least one start. For season Y, the average and percentiles come from the
    lightning days of every earlier year on record (2023 .. Y-1), so a season's yardstick is fixed before it starts
    and each new season makes the next one's slightly more accurate. The first year on record has no earlier
    seasons, so it uses its own days. The row for next year is written too, so it's ready on January 1.
    Writes data/<GACC>/history/lightning_baseline.csv (one row per year and PSA)."""
    next_year = date.today().year + 1
    for g in codes:
        cfg = gaccs.load_config(g)
        win = int(cfg.get("lightning_window_days") or 3)
        h = os.path.join(gaccs.gacc_dir(g), "history")
        files = [os.path.join(h, f) for f in sorted(os.listdir(h)) if f.startswith(("starts_", "lightning_base_"))] if os.path.isdir(h) else []
        files.append(os.path.join(gaccs.gacc_dir(g), "starts.csv"))
        per = defaultdict(dict)
        for f in files:
            for r in vw.read_csv(f):
                try:
                    per[r["psa"]][r["date"]] = int(float(r.get("lightning") or 0))
                except ValueError:
                    pass
        flashes, flash_last = defaultdict(dict), ""
        for f in sorted(os.listdir(h)) if os.path.isdir(h) else []:
            if f.startswith("flashes_"):
                for r in vw.read_csv(os.path.join(h, f)):
                    flashes[r["psa"]][r["date"]] = int(float(r.get("flashes") or 0))
                    flash_last = max(flash_last, r["date"])
        rows = []
        for psa, days in sorted(per.items()):
            days = without_holdovers(days, flashes.get(psa, {}), flash_last)
            by_year = defaultdict(list)                # year -> window totals on lightning days
            for ds in days:
                d0 = date.fromisoformat(ds)
                t = sum(days.get((d0 + timedelta(days=i)).isoformat(), 0) for i in range(win))
                if t > 0:
                    by_year[d0.year].append(t)
            if not days:
                continue
            first = int(min(days)[:4])
            for y in range(first, next_year + 1):
                used = [yy for yy in sorted(by_year) if yy < y] or ([y] if y == first else [])
                tots = [t for yy in used for t in by_year[yy]]
                rows.append({"year": y, "psa": psa, "avg_window_total": round(sum(tots) / len(tots), 2) if tots else 0,
                             "lightning_days": len(tots), "years_used": f"{used[0]}-{used[-1]}" if used else "",
                             "window_days": win, **{f"p{q}": (percentile(tots, q) if tots else "") for q in PCTS}})
        if rows:
            os.makedirs(h, exist_ok=True)
            vw.write_csv(os.path.join(h, "lightning_baseline.csv"), rows, BASE_COLS)
        # the same yardstick for NOAA cloud-to-ground flashes: each PSA's 3-day flash totals on lightning days,
        # season by season from the seasons before it (2015 on)
        frows = []
        for psa, days in sorted(flashes.items()):
            by_year = defaultdict(list)
            for ds in days:
                d0 = date.fromisoformat(ds)
                t = sum(days.get((d0 + timedelta(days=i)).isoformat(), 0) for i in range(win))
                if t > 0:
                    by_year[d0.year].append(t)
            if not by_year:
                continue
            first = min(by_year)
            for y in range(first, next_year + 1):
                used = [yy for yy in sorted(by_year) if yy < y] or ([y] if y == first else [])
                tots = [t for yy in used for t in by_year[yy]]
                frows.append({"year": y, "psa": psa, "avg_window_total": round(sum(tots) / len(tots), 1) if tots else 0,
                              "lightning_days": len(tots), "years_used": f"{used[0]}-{used[-1]}" if used else "",
                              "window_days": win, **{f"p{q}": (percentile(tots, q) if tots else "") for q in PCTS}})
        if frows:
            vw.write_csv(os.path.join(h, "flash_baseline.csv"), frows, BASE_COLS)


# ------------------------------------------------------------------ 2. weather, a week at a time
def utc_range(d0, d1, tz):
    s = datetime(d0.year, d0.month, d0.day, tzinfo=tz).astimezone(timezone.utc)
    e = datetime(d1.year, d1.month, d1.day, tzinfo=tz).astimezone(timezone.utc) + timedelta(days=1)
    return s, e


def raws_week(d0, d1, tz, ids):
    """{day: {station: [[hour, temp, rh, wind, gust], ...]}} from FEMS hourly observations."""
    s, e = utc_range(d0, d1, tz)
    e = e - timedelta(seconds=1)

    def chunk(c):
        return vw.paged(lambda p: f'''query {{ weatherObs(attribute: "temperature",
            startDateTimeRange: "{s:%Y-%m-%dT%H:%M:%SZ}", endDateTimeRange: "{e:%Y-%m-%dT%H:%M:%SZ}",
            stationIds: "{c}", timeZone: "UTC", page: {p}, per_page: 5000) {{
            _metadata {{ page page_count total_count }}
            data {{ station_id observation_time temperature relative_humidity wind_speed peak_gust_speed }} }} }}''', "weatherObs")

    chunks = [",".join(str(x) for x in ids[i:i + 60]) for i in range(0, len(ids), 60)]
    out = defaultdict(lambda: defaultdict(list))
    with ThreadPoolExecutor(4) as ex:
        for rows in ex.map(chunk, chunks):
            for o in rows:
                try:
                    t = datetime.fromisoformat(str(o.get("observation_time")).replace("Z", "+00:00")).astimezone(tz)
                except ValueError:
                    continue
                out[t.date().isoformat()][str(o.get("station_id"))].append(
                    [t.hour, vw.num(o.get("temperature")), vw.num(o.get("relative_humidity")),
                     vw.num(o.get("wind_speed")), vw.num(o.get("peak_gust_speed"))])
    return {k: dict(v) for k, v in out.items()}


def asos_week(d0, d1, tz, ids):
    """{day: {"ASOS-XXX": [[hour, max temp, min rh, max wind, max gust], ...]}} from IEM, winds in mph."""
    s, e = utc_range(d0, d1, tz)
    sids = [i[5:] for i in ids]

    def chunk(part):
        q = [("station", x) for x in part] + [("data", k) for k in ("tmpf", "relh", "sknt", "gust")] + [
            ("year1", s.year), ("month1", s.month), ("day1", s.day), ("hour1", s.hour), ("minute1", 0),
            ("year2", e.year), ("month2", e.month), ("day2", e.day), ("hour2", e.hour), ("minute2", 0),
            ("tz", "Etc/UTC"), ("format", "onlycomma"), ("latlon", "no"), ("elev", "no"), ("missing", "empty"),
            ("trace", "empty"), ("direct", "no"), ("report_type", 3), ("report_type", 4)]
        return vw.iem_get(f"{vw.IEM}/cgi-bin/request/asos.py?" + urllib.parse.urlencode(q))

    per = defaultdict(lambda: defaultdict(dict))
    for text in map(chunk, [sids[i:i + 100] for i in range(0, len(sids), 100)]):   # one at a time: IEM limits requests per IP
        for row in csv.DictReader(io.StringIO(text)):
            try:
                t = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).astimezone(tz)
            except (KeyError, ValueError):
                continue
            tmp, rh = vw.num(row.get("tmpf")), vw.num(row.get("relh"))
            ws, g = vw.num(row.get("sknt")), vw.num(row.get("gust"))
            ws = None if ws is None else round(ws * vw.KT_TO_MPH, 1)
            g = None if g is None else round(g * vw.KT_TO_MPH, 1)
            h = per[t.date().isoformat()]["ASOS-" + row.get("station", "")].setdefault(t.hour, [t.hour, None, None, None, None])
            for i, v, f in ((1, tmp, max), (2, rh, min), (3, ws, max), (4, g, max)):
                if v is not None:
                    h[i] = v if h[i] is None else f(h[i], v)
    return {d: {k: [v[x] for x in sorted(v)] for k, v in st.items()} for d, st in per.items()}


def nfdr_week(d0, d1, ids, fuel_model, fm_out=None):
    """({day: {station: erc}}, {day: {station: bi}}): daily max ERC and BI from FEMS.
    fm_out, when given, collects {day: {station: [fm10, fm100, fm1000]}} daily minimum fuel moistures."""
    a, b = d0.isoformat(), d1.isoformat()

    def rows_for(mode, c):
        if mode == "minmax":
            v = {"startDate": a, "endDate": b, "stationIds": c, "fuelModels": fuel_model, "hasHistoricData": "ALL", "perPage": 5000}
            rows = vw.paged(lambda p: vw._q(vw.NFDR_MINMAX), "nfdrMinMax", v)
            return [(r.get("station_id"), str(r.get("summary_date") or "")[:10], r.get("energy_release_component_max"),
                     r.get("burning_index_max"), (r.get("ten_hr_tl_fuel_moisture_min"), r.get("hun_hr_tl_fuel_moisture_min"),
                                                  r.get("thou_hr_tl_fuel_moisture_min"))) for r in rows if vw._observed(r)]
        v = {"fuelModels": fuel_model, "startDateRange": a, "endDateRange": b, "stationIds": c,
             "hasHistoricData": "ALL", "dateTimeFormat": "LocalStationTime", "perPage": 5000}
        rows = vw.paged(lambda p: vw._q(vw.NFDR_HOURLY), "nfdrsObs", v)
        return [(r.get("station_id"), str(r.get("observation_time_lst") or "")[:10], r.get("energy_release_component"),
                 r.get("burning_index"), (r.get("ten_hr_tl_fuel_moisture"), r.get("hun_hr_tl_fuel_moisture"),
                                          r.get("thou_hr_tl_fuel_moisture"))) for r in rows if vw._observed(r)]

    def rows_for_fm(mode, c):            # FEMS may refuse the fuel moisture fields: then ERC/BI only
        try:
            return rows_for(mode, c)
        except Exception as e:
            if vw._nfdr.get("nofm") or "fuel_moisture" not in str(e):
                raise
            vw._nfdr["nofm"] = True
            print(f"FEMS refused the fuel moisture fields ({str(e)[:200]}); continuing with ERC/BI only")
            return rows_for(mode, c)

    def chunk(c):
        if vw._nfdr["mode"]:
            return rows_for_fm(vw._nfdr["mode"], c)
        last = None
        for mode in ("minmax", "hourly"):
            try:
                r = rows_for(mode, c)
                vw._nfdr["mode"] = mode
                return r
            except Exception as e:
                last = e
        raise last

    erc, bi = defaultdict(dict), defaultdict(dict)
    chunks = [",".join(str(x) for x in ids[i:i + 60]) for i in range(0, len(ids), 60)]
    with ThreadPoolExecutor(4) as ex:
        for rows in ex.map(chunk, chunks):
            for sid, day, e_, b_, fm_ in rows:
                if not (a <= day <= b):
                    continue
                sid = str(sid)
                if fm_out is not None:
                    vw.add_fm(fm_out.setdefault(day, {}), sid, fm_)
                v = vw.num(e_)
                if v is not None and 0 <= v < 200:
                    erc[day][sid] = max(erc[day].get(sid, v), v)
                w = vw.num(b_)
                if w is not None and 0 <= w < 500:
                    bi[day][sid] = max(bi[day].get(sid, w), w)
    return erc, bi


def forecast_days(g, before):
    """Every valid date of the past forecasts for this GACC, earlier than `before`."""
    days = set()
    for y in years_of(g, "forecasts"):
        with open(os.path.join(gaccs.gacc_dir(g), "history", f"forecasts_{y}.csv"), newline="") as fh:
            r = csv.reader(fh)
            next(r, None)
            issues = {(row[0], row[1]) for row in r if row}
        for iss, lead in issues:
            v = (date.fromisoformat(iss) + timedelta(days=int(lead) - 1)).isoformat()
            if v < before:
                days.add(v)
    return days


class ObsFiles:
    """history/observed_<YEAR>.csv for one GACC, kept in memory and written after each week."""

    def __init__(self, g):
        self.g, self.rows = g, defaultdict(dict)        # year -> date -> [rows]
        for y in years_of(g, "observed"):
            for r in vw.read_csv(os.path.join(gaccs.gacc_dir(g), "history", f"observed_{y}.csv")):
                self.rows[y].setdefault(r["date"], []).append(r)

    def done(self):
        return {d for v in self.rows.values() for d in v}

    def put(self, day, rows):
        self.rows[int(day[:4])][day] = rows

    def write(self, years):
        for y in years:
            out = [r for d in sorted(self.rows[y]) for r in sorted(self.rows[y][d], key=lambda x: x["psa"])]
            vw.write_csv(os.path.join(hdir(self.g), f"observed_{y}.csv"), out, vw.OUT_COLS)


# ------------------------------------------------------------------ dryness values for days already checked
# Days checked before the dryness levels were added have no PSA dryness averages. This pass asks FEMS again for
# those days (RAWS only, one GACC-week at a time): fuel moistures, ERC and BI (fuel model Y), and the hourly
# temperature and RH, quality-checked the same way as the weather check, for each RAWS's min RH and min temperature.
DRY_CHECKED = "dryness_checked.csv"


def mark_dryness(g, days):
    p = os.path.join(hdir(g), DRY_CHECKED)
    done = {r["date"] for r in vw.read_csv(p)} | set(days)
    vw.write_csv(p, [{"date": d} for d in sorted(done)], ["date"])


def dryness_pass(stations, codes, deadline, only=None, idx=None):
    st = (idx if idx is not None else {}).setdefault("dryness", {})     # progress for the website's Data status tab
    for g in codes:
        if only and g != only:
            continue
        cfg, files = gaccs.load_config(g), ObsFiles(g)
        checked = {r["date"] for r in vw.read_csv(os.path.join(hdir(g), DRY_CHECKED))}
        todo = sorted(files.done() - checked, reverse=True)
        st[g] = {"days": len(files.done()), "done": len(files.done()) - len(todo)}
        raws = [s for s in stations if gaccs.gacc_of(s["psa"]) == g and s.get("type", "RAWS") != "ASOS"]
        if not todo or not raws:
            continue
        print(f"{g}: {len(todo)} checked days to add dryness values to")
        ids = sorted({str(s["station_id"]) for s in raws})
        by_psa = defaultdict(list)
        for s in raws:
            by_psa[s["psa"]].append(str(s["station_id"]))
        weeks = defaultdict(list)
        for d in todo:
            dd = date.fromisoformat(d)
            weeks[dd - timedelta(days=dd.weekday())].append(d)
        for wk in sorted(weeks, reverse=True):
            if time.time() > deadline:
                print("Out of time for dryness values this run; the next run picks up here.")
                return
            days = weeks[wk]
            d0, d1 = date.fromisoformat(min(days)), date.fromisoformat(max(days))
            fm = {}
            try:
                erc, bi = nfdr_week(d0, d1, ids, cfg.get("erc_fuel_model", "Y"), fm)
                hourly = raws_week(d0, d1, ZoneInfo(cfg.get("timezone", "America/Denver")), ids)
            except Exception as e:
                print(f"{g} {d0}..{d1}: FEMS dryness values unavailable ({str(e)[:200]}); will try again next run")
                continue
            st_rh, st_t = defaultdict(dict), defaultdict(dict)
            for d in days:
                for sid, hours in (hourly.get(d) or {}).items():
                    clean, _ = vw.qc_hours(hours)
                    t = [h[1] for h in clean if h[1] is not None]
                    aft = cfg.get("afternoon_hours") or {"start": 10, "end": 20}      # min RH: afternoon, as in the weather check
                    rh = [h[2] for h in clean if h[2] is not None and aft["start"] <= h[0] <= aft["end"]]
                    if t:
                        st_t[d][str(sid)] = min(t)
                    if rh:
                        st_rh[d][str(sid)] = min(rh)

            def avg(vs):
                vs = [v for v in vs if v is not None]
                return round(sum(vs) / len(vs), 1) if vs else ""
            for d in days:
                for r in files.rows[int(d[:4])].get(d, []):
                    sids = by_psa.get(r["psa"], [])
                    f = fm.get(d, {})
                    r.update({"dl_fm10": avg((f.get(i) or [None] * 3)[0] for i in sids),
                              "dl_fm100": avg((f.get(i) or [None] * 3)[1] for i in sids),
                              "dl_fm1000": avg((f.get(i) or [None] * 3)[2] for i in sids),
                              "dl_erc": avg(erc.get(d, {}).get(i) for i in sids), "dl_bi": avg(bi.get(d, {}).get(i) for i in sids),
                              "dl_rhmin": avg(st_rh[d].get(i) for i in sids), "dl_tmin": avg(st_t[d].get(i) for i in sids),
                              "dl_raws": sum(1 for i in sids if i in st_rh[d] or i in erc.get(d, {}))})
            files.write({int(d[:4]) for d in days})
            mark_dryness(g, days)
            st[g]["done"] += len(days)
        print(f"{g}: dryness values added for {len(todo)} days")


CLIMO_FIRST, CLIMO_LAST = 2015, 2022        # station_days already holds 2023 on
CLIMO_COLS = ["date", "station_id", "max_temp_f", "min_rh"]


def climo_pass(psas, idx, codes, deadline):
    """Daily highs (and min RH) for every RAWS and ASOS/AWOS station, 2015-2022, mid-March to mid-October, so each
    station's top-10% high for the time of year (heat_check.py) rests on about ten seasons instead of three.
    data/<GACC>/history/climo_days/<YEAR>.csv; progress in history.json under "climo" (weeks done per GACC)."""
    stations = [{**s, "type": "RAWS"} for s in vw.load_raws(psas)]
    try:
        stations += vw.load_asos(psas)
    except Exception as e:
        print(f"Temperature history: ASOS/AWOS list unavailable ({e})")
    prog = idx.setdefault("climo", {})
    weeks_all = []
    for y in range(CLIMO_FIRST, CLIMO_LAST + 1):
        d = date(y, 3, 15)
        d -= timedelta(days=d.weekday())
        while d <= date(y, 10, 15):
            weeks_all.append(d.isoformat())
            d += timedelta(days=7)
    gs = [g for g in codes if any(gaccs.gacc_of(p) == g for p in psas)]
    todo = [(w, g) for w in reversed(weeks_all) for g in gs if w not in set((prog.get(g) or {}).get("done", []))]
    if not todo:
        return
    print(f"Temperature history: {len(todo)} GACC-weeks to fetch (2015-2022, mid-March to mid-October)")
    got = fails = 0
    for w, g in todo:
        if time.time() > deadline:
            break
        cfg = gaccs.load_config(g)
        tz = ZoneInfo(cfg.get("timezone", "America/Denver"))
        g_st = [s for s in stations if s.get("gacc") == g]
        ids = [s["station_id"] for s in g_st if s.get("type") != "ASOS"]
        asos_ids = [s["station_id"] for s in g_st if s.get("type") == "ASOS"] if cfg.get("use_asos", True) else []
        d0 = date.fromisoformat(w)
        d1 = d0 + timedelta(days=6)
        try:
            raws = raws_week(d0, d1, tz, ids) if ids else {}
            try:
                asos = asos_week(d0, d1, tz, asos_ids) if asos_ids else {}
            except Exception:
                asos = {}
        except Exception as e:
            fails += 1
            print(f"Temperature history: {g} week of {w} not read ({str(e)[:160]})")
            if fails >= 6:
                break
            continue
        fails = 0
        rows = []
        for src in (raws, asos):
            for ds, per in src.items():
                for sid, hrs in per.items():
                    ts = [h[1] for h in hrs if h[1] is not None]
                    rh = [h[2] for h in hrs if h[2] is not None]
                    if len(ts) >= 6:
                        rows.append({"date": ds, "station_id": sid, "max_temp_f": round(max(ts)), "min_rh": round(min(rh)) if rh else ""})
        path = os.path.join(hdir(g), "climo_days", f"{d0.year}.csv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        days = {r["date"] for r in rows} | {(d0 + timedelta(days=i)).isoformat() for i in range(7)}
        old = [r for r in vw.read_csv(path) if r["date"] not in days] if os.path.exists(path) else []
        vw.write_csv(path, sorted(old + rows, key=lambda r: (r["date"], r["station_id"])), CLIMO_COLS)
        pg = prog.setdefault(g, {"done": []})
        pg["done"] = sorted(set(pg["done"]) | {w})
        pg["weeks"] = len(weeks_all)
        got += 1
    left = sum(1 for w, g in todo if w not in set((prog.get(g) or {}).get("done", [])))
    prog["_left"] = left
    print(f"Temperature history: {got} GACC-weeks read this run, {left} to go")


CRIT_FILE = "criteria_checked.json"


def criteria_sig(g):
    """The station-level parts of a GACC's automatic triggers, which decide the past days' observed W/B."""
    cfg = gaccs.load_config(g) or {}
    keep = ("letter", "method", "wind", "rh_max", "temp_above_typical", "erc_min", "bi_min", "months")
    return {n: {"stations_needed": s.get("stations_needed"),
                "triggers": [{k: t.get(k) for k in keep} for t in s.get("triggers") or [] if t.get("method") == "auto"]}
            for n, s in sorted((cfg.get("criteria_sets") or {}).items())}


def criteria_changed(g):
    """True once when the criteria differ from those the past days were checked with (history/criteria_checked.json).
    A GACC without that file is taken as checked with its current criteria, unless the file says "recheck"."""
    path, now = os.path.join(hdir(g), CRIT_FILE), criteria_sig(g)
    old = json.load(open(path)) if os.path.exists(path) else now
    os.makedirs(hdir(g), exist_ok=True)
    json.dump(now, open(path, "w"), indent=1, sort_keys=True)
    return old != now


def backfill_weather(psas, idx, codes, deadline, only=None):
    stations = [{**s, "type": "RAWS"} for s in vw.load_raws(psas)]
    try:
        stations += vw.load_asos(psas)
    except Exception as e:
        print(f"ASOS/AWOS station list unavailable: {e}")
    plan, files, prog, redo = {}, {}, idx.setdefault("weather", {}), {}
    for g in codes:
        if only and g != only:
            continue
        g_psas = [p for p in psas if gaccs.gacc_of(p) == g]
        if not g_psas:
            continue                                   # no PSA boundaries (e.g. Alaska): nothing to check stations against
        live_from = first_date(os.path.join(gaccs.gacc_dir(g), "observed.csv")) or date.today().isoformat()
        want = forecast_days(g, live_from)
        files[g] = ObsFiles(g)
        done = files[g].done()
        new_days = want - done
        # days checked before station values and the quality check were kept: fetch them again (once), since past
        # days keep no hourly values to re-check
        if criteria_changed(g):          # the station-level criteria changed: check every past day again
            done_before = vw.station_checked(hdir(g))
            vw.write_csv(os.path.join(hdir(g), vw.SD_CHECKED), [], ["date"])
            print(f"{g}: criteria changed; {len(done_before & want)} past days will be fetched and checked again")
        redo[g] = (done & want) - vw.station_checked(hdir(g))
        if redo[g]:
            print(f"{g}: {len(redo[g])} past days to fetch again for station values and the quality check")
        todo = sorted(new_days | redo.get(g, set()), reverse=True)
        prog[g] = {"days": len(want), "done": len(want) - len(new_days), "before": live_from, "station_redo": len(redo[g])}
        if todo:
            plan[g] = todo
    left = sum(len(v) for v in plan.values())
    print(f"Weather: {left} GACC-days still to check" + ("" if left else " (all done)"))
    if not left:
        return
    # newest week first, every GACC in turn, so recent years fill in first everywhere
    weeks = sorted({date.fromisoformat(d) - timedelta(days=date.fromisoformat(d).weekday()) for v in plan.values() for d in v}, reverse=True)
    fails = 0
    for wk in weeks:
        for g, todo in plan.items():
            if time.time() > deadline:
                print("Time's up for this run; the next run continues from here.")
                return
            days = [d for d in todo if wk <= date.fromisoformat(d) < wk + timedelta(days=WEEK)]
            if not days:
                continue
            cfg = gaccs.load_config(g)
            tz = ZoneInfo(cfg.get("timezone", "America/Denver"))
            g_st = [s for s in stations if s.get("gacc") == g]
            ids = [s["station_id"] for s in g_st if s.get("type") != "ASOS"]
            asos_ids = [s["station_id"] for s in g_st if s.get("type") == "ASOS"] if cfg.get("use_asos", True) else []
            d0, d1 = date.fromisoformat(min(days)), date.fromisoformat(max(days))
            t0 = time.time()
            try:
                with ThreadPoolExecutor(2) as ex:
                    f_asos = ex.submit(asos_week, d0, d1, tz, asos_ids) if asos_ids else None
                    try:
                        raws = raws_week(d0, d1, tz, ids)
                        fm = {}
                        erc, bi = nfdr_week(d0, d1, ids, cfg.get("erc_fuel_model", "Y"), fm)
                    except Exception as e:
                        if d0 == d1:
                            raise
                        # FEMS may not like a week at once: fall back to one day at a time, like the nightly run
                        print(f"{g} {d0}..{d1}: week request failed ({str(e)[:160]}); trying day by day")
                        raws, erc, bi, fm = {}, defaultdict(dict), defaultdict(dict), {}
                        for ds in days:
                            dd = date.fromisoformat(ds)
                            raws.update(raws_week(dd, dd, tz, ids))
                            e1, b1 = nfdr_week(dd, dd, ids, cfg.get("erc_fuel_model", "Y"), fm)
                            erc.update(e1); bi.update(b1)
                    try:
                        asos, asos_ok = (f_asos.result(), True) if f_asos else ({}, True)
                    except Exception as e:           # ASOS/AWOS is extra: go on with RAWS, ERC and BI and note it
                        print(f"{g} {d0}..{d1}: ASOS/AWOS unavailable ({str(e)[:160]})")
                        asos, asos_ok = {}, False
            except Exception as e:
                fails += 1
                print(f"{g} {d0}..{d1}: {str(e)[:300]} (will try again next run)")
                if fails >= 6:
                    print("Too many failures in a row; stopping this run.")
                    return
                continue
            fails = 0
            if not raws and not asos:
                print(f"{g} {d0}..{d1}: no weather data returned; will try again next run")
                continue
            by_day = {}
            for ds in days:
                saved = {"raws": raws.get(ds, {}), "asos": asos.get(ds, {}), "erc": erc.get(ds, {}), "bi": bi.get(ds, {}), "fm": fm.get(ds, {}),
                         "missing": [k for k, v in (("raws", raws.get(ds)), ("erc", erc.get(ds))) if not v] + ([] if asos_ok else ["asos"])}
                rows, srows = vw.evaluate(g, cfg, date.fromisoformat(ds), saved, g_st, psas)
                for r in rows:
                    r["checked_at_utc"] = r["checked_at_utc"] + " (backfill)"
                files[g].put(ds, rows)
                by_day[ds] = srows
                todo.remove(ds)
            files[g].write({int(d[:4]) for d in days})
            kept = vw.save_station_days(hdir(g), by_day)
            mark_dryness(g, by_day)                    # these days have their dryness values now
            prog[g]["done"] += sum(1 for d in days if d not in redo.get(g, ()))
            prog[g]["station_redo"] = len(redo[g] - set(by_day)); redo[g] -= set(by_day)
            met = sum(1 for ds in days for r in files[g].rows[int(ds[:4])][ds] if r["observed"])
            print(f"{g} {d0}..{d1}: {len(days)} days checked in {time.time() - t0:.0f}s; {met} PSA-days met a trigger; {kept} station values saved")
        save_index(idx, codes)


def remaining(idx):
    """Work still to do, by kind (for the log, and so the workflow knows whether to start another run)."""
    w, dr = idx.get("weather") or {}, idx.get("dryness") or {}
    left = {
        "weather days": sum(max(0, v.get("days", 0) - v.get("done", 0)) for v in w.values()) + sum(v.get("station_redo", 0) or 0 for v in w.values()),
        "dryness days": sum(max(0, v.get("days", 0) - v.get("done", 0)) for v in dr.values()),
        "NOAA lightning files": len((idx.get("flashes_status") or {}).get("waiting") or []),
        "MRMS days": (idx.get("mrms") or {}).get("left", 0) or 0,
        "AKFF PSA-years": (idx.get("akff") or {}).get("left", 0) or 0,
        "rain days": (idx.get("rain") or {}).get("left", 0) or 0,
        "temperature-history weeks": (idx.get("climo") or {}).get("_left", 0) or 0,
    }
    return {k: v for k, v in left.items() if v}


def tell_workflow(before, after):
    """more=true when work is left AND this run got somewhere (so a source that's down can't loop runs forever)."""
    progressed = sum(after.values()) < sum(before.values()) or set(after) != set(before)
    more = bool(after) and progressed
    print("Still to do: " + (", ".join(f"{v:,} {k}" for k, v in after.items()) if after else "nothing") +
          ("" if more or not after else " (no progress this run, so no follow-up run is started)"))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"more={'true' if more else 'false'}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=45, help="stop starting new weeks after this many minutes")
    ap.add_argument("--gacc", help="only this GACC")
    ap.add_argument("--skip-starts", action="store_true")
    ap.add_argument("--skip-weather", action="store_true")
    args = ap.parse_args()
    start = time.time()
    deadline = start + args.minutes * 60
    share = lambda f: min(deadline, time.time() + f * args.minutes * 60)   # a step's share of this run's minutes
    only = args.gacc.upper() if args.gacc else None
    vw.SAVE_GEO = False
    print("Loading PSA boundaries (national layer, plus AICC for Alaska)...")
    t0 = time.time()
    psas = vw.load_psas()
    print(f"  {len(psas)} PSAs in {time.time() - t0:.0f}s")
    codes = history_codes()
    if not codes:
        print("No past forecasts found (data/<GACC>/history/forecasts_<YEAR>.csv); nothing to backfill.")
        return 0
    idx = load_index()
    before = remaining(idx)
    prune_before(FIRST_YEAR, codes, idx)
    save_index(idx, codes)
    if not args.skip_starts:
        try:
            print("Checking fire starts (NIFC)...")
            t0 = time.time()
            backfill_starts(psas, idx, codes, only)
            print(f"  fire starts checked in {time.time() - t0:.0f}s")
            baseline_lightning_starts(psas, idx, codes)
        except Exception as e:
            print(f"Fire starts not backfilled this run: {e}")
    try:                                        # NOAA cloud-to-ground lightning by PSA (up to 40% of the run; the first run reads 2015 on)
        import lightning_flashes
        print("Checking NOAA lightning files (NCEI)...")
        lightning_flashes.run(lightning_flashes.FIRST_YEAR, share(0.4), idx)
        save_index(idx, codes)
    except Exception as e:
        print(f"Lightning flashes not updated this run: {e}")
    try:                                        # Alaska: AICC's lightning detection files (NOAA's tiles and MRMS stop at the lower 48)
        import lightning_alaska
        lightning_alaska.run(share(0.15), idx)
        save_index(idx, codes)
    except Exception as e:
        print(f"Alaska lightning not updated this run: {e}")
    try:                                        # Alaska: daily FWI indices (FFMC, DMC, DC, ISI, BUI, FWI) from AKFF
        import akff_daily
        akff_daily.run(share(0.15), idx)
        save_index(idx, codes)
    except Exception as e:
        print(f"AKFF indices not updated this run: {e}")
    try:                                        # MRMS lightning density: the recent weeks NCEI hasn't posted yet, and a check on NCEI (up to 30% of the run)
        import lightning_mrms
        lightning_mrms.run(lightning_mrms.FIRST, share(0.3), idx)
        save_index(idx, codes)
    except Exception as e:
        print(f"MRMS lightning not updated this run: {e}")
    try:                                        # MRMS 24-hour rain under the lightning: wet storms aren't dry lightning (up to 15%)
        import rain_mrms
        rain_mrms.run(share(0.15), idx)
        save_index(idx, codes)
    except Exception as e:
        print(f"Rain under lightning not updated this run: {e}")
    try:
        lightning_baseline(codes)
    except Exception as e:
        print(f"Lightning baseline not updated: {e}")
    if not args.skip_weather:
        backfill_weather(psas, idx, codes, deadline, only)
        try:
            dryness_pass([{**s, "type": "RAWS"} for s in vw.load_raws(psas)], codes, deadline, only, idx)
        except Exception as e:
            print(f"Dryness values not added this run: {e}")
    try:                                        # longer temperature history for the Burn Environment percentiles
        climo_pass(psas, idx, codes, time.time() + 0.2 * args.minutes * 60)      # after the weather step: up to 20% more of the run
    except Exception as e:
        print(f"Temperature history not updated this run: {e}")
    try:                                        # Burn Environment heat: far above normal, or 3 days running (local files; quick)
        import heat_check
        heat_check.run(codes, None, idx)
    except Exception as e:
        print(f"Heat check not updated this run: {e}")
    save_index(idx, codes)
    w = idx.get("weather") or {}
    tot, done = sum(v.get("days", 0) for v in w.values()), sum(v.get("done", 0) for v in w.values())
    print(f"Progress: weather {done:,} of {tot:,} GACC-days ({100 * done / max(tot, 1):.0f}%); fire starts done for {idx.get('starts_done') or 'no years yet'}")
    tell_workflow(before, remaining(idx))
    return 0


if __name__ == "__main__":
    sys.exit(main())
