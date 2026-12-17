#!/usr/bin/env python3
"""Rain under the lightning: was it dry lightning? (MRMS gauge-corrected 24-hour precipitation)

A Lightning trigger is about dry storms, so a day when storms covered 30%+ of a PSA but most of the lightning squares
got a wetting rain shouldn't count as Lightning trigger weather. For each day when some PSA had lightning in 30% or
more of its 0.1-degree (about 6-mile) squares, this reads MRMS's "MultiSensor_QPE_24H_Pass2" grid (radar estimates
corrected with rain gauges, 0.01 degree) for the 24 hours ending 12Z the next morning (5 AM MST to 5 AM MST), which
takes in the afternoon and evening storms of the lightning day. For every PSA with lightning that day it counts the
squares that had lightning and how many of those averaged a wetting rain (0.10 inch or more).

The website treats the storms as wet, so not Lightning trigger weather, when more than half of the lightning squares
got a wetting rain (WET_IN and WET_SHARE in index.html match the values here).

Lower 48 only (MRMS doesn't cover Alaska); the archive on AWS starts in October 2020.

Writes
    data/<GACC>/history/rain_<YEAR>.csv     date, psa, lit, wet, mean_in
    history.json under "rain"                which days are done, which had no file, how many are left
Run by the backfill workflow every hour; on its own:  python scripts/rain_mrms.py
"""
import gzip
import json
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402
import lightning_mrms as lm  # noqa: E402

PRODUCT = "MultiSensor_QPE_24H_Pass2_00.00"
PREFIX = f"CONUS/{PRODUCT}/"
FIRST = "2020-10-15"            # first day in the AWS archive
COVER = 0.30                    # days are read when some PSA had lightning in this share of its squares
WET_IN = 0.10                   # a wetting rain, inches in 24 hours
COLS = ["date", "psa", "lit", "wet", "mean_in"]
IDX_PATH = os.path.join(gaccs.DATA, "history.json")
TILES = os.path.join(gaccs.DATA, "psa_tile_counts.csv")


def hdir(g):
    return os.path.join(gaccs.DATA, g, "history")


def tile_counts():
    return {r["psa"].upper(): int(r["tiles"]) for r in vw.read_csv(TILES) if str(r.get("tiles", "")).isdigit()} \
        if os.path.exists(TILES) else {}


def lightning_days(codes, first):
    """{date: {gacc}} for days when some PSA had lightning in COVER or more of its squares (NCEI, else MRMS counts)."""
    total, out = tile_counts(), defaultdict(set)
    for g in codes:
        seen = set()
        for kind in ("flashes", "mrms_flashes"):            # NCEI first; MRMS only for days NCEI doesn't have yet
            for f in sorted(os.listdir(hdir(g))) if os.path.isdir(hdir(g)) else []:
                if not re.fullmatch(rf"{kind}_\d{{4}}\.csv", f):
                    continue
                these = set()
                for r in vw.read_csv(os.path.join(hdir(g), f)):
                    d, p = r.get("date", ""), r.get("psa", "").upper()
                    if d < first or (kind == "mrms_flashes" and d in seen):
                        continue
                    these.add(d)
                    n, t = str(r.get("tiles", "")), total.get(p)
                    if n.isdigit() and t and int(n) / t >= COVER:
                        out[d].add(g)
                seen |= these
    return out


def lit_tiles(g, ds):
    """(lon, lat) centers of the squares with lightning on one day: NCEI's tiles, else MRMS's."""
    for sub in ("flash_tiles", "mrms_tiles"):
        p = os.path.join(hdir(g), sub, f"{ds[:7]}.csv")
        if os.path.exists(p):
            rows = [(float(r["lon"]), float(r["lat"])) for r in vw.read_csv(p) if int(r["d"]) == int(ds[8:]) and float(r.get("n") or 0) > 0]
            if rows:
                return rows
    return []


def qpe_url(day_after):
    """The 12Z file on the morning after the lightning day (or the one nearest 12Z), or None if not posted."""
    x = lm.get(lm.AWS + f"?list-type=2&prefix={PREFIX}{day_after:%Y%m%d}/").decode()
    best = None
    for k in re.findall(r"<Key>([^<]+)</Key>", x):
        m = re.search(r"_(\d{8})-(\d{2})(\d{2})\d{2}\.grib2\.gz$", k)
        if m:
            off = abs(int(m.group(2)) * 60 + int(m.group(3)) - 12 * 60)
            if off <= 30 and (best is None or off < best[0]):
                best = (off, k)
    return lm.AWS + best[1] if best else None


def read_qpe(raw):
    """(values in inches, lat0, lon0, dlat, dlon, south_up); missing cells are NaN."""
    pg = lm.pygrib()                       # installs pygrib and numpy the first time
    import numpy as np
    with tempfile.NamedTemporaryFile(suffix=".grib2") as fh:
        fh.write(gzip.decompress(raw))
        fh.flush()
        g = pg.open(fh.name).message(1)
        v = g.values
        v = np.ma.filled(v.astype("float32"), np.nan) if np.ma.isMaskedArray(v) else v.astype("float32")
        v[v < 0] = np.nan                                   # -3 = no radar coverage
        lo0 = g["longitudeOfFirstGridPointInDegrees"]
        return (v / 25.4, g["latitudeOfFirstGridPointInDegrees"], lo0 - 360 if lo0 > 180 else lo0,
                g["jDirectionIncrementInDegrees"], g["iDirectionIncrementInDegrees"], g["jScansPositively"] == 1)


def square_mean(q, lon, lat):
    """Mean rain (inches) over the 0.1-degree square centered at lon, lat, or None if the grid has nothing there."""
    import numpy as np
    v, la0, lo0, dla, dlo, up = q
    i0, i1 = int(round((lon - 0.05 - lo0) / dlo)), int(round((lon + 0.05 - lo0) / dlo))
    if up:
        j0, j1 = int(round((lat - 0.05 - la0) / dla)), int(round((lat + 0.05 - la0) / dla))
    else:
        j0, j1 = int(round((la0 - lat - 0.05) / dla)), int(round((la0 - lat + 0.05) / dla))
    j0, i0 = max(j0, 0), max(i0, 0)
    if j1 <= j0 or i1 <= i0 or j0 >= v.shape[0] or i0 >= v.shape[1]:
        return None
    cell = v[j0:j1, i0:i1]
    if not np.isfinite(cell).any():
        return None
    return float(np.nanmean(cell))


def load_idx():
    return json.load(open(IDX_PATH)) if os.path.exists(IDX_PATH) else {}


def run(deadline=None, idx=None):
    own = idx is None
    idx = load_idx() if own else idx
    st = idx.setdefault("rain", {})
    done, nofile = set(st.get("done", [])), set(st.get("nofile", []))
    cfgd = os.path.join(os.path.dirname(gaccs.DATA), "config", "gaccs")
    codes = [f[:-5] for f in sorted(os.listdir(cfgd)) if f.endswith(".json") and f[:-5] != "AK"
             and os.path.isdir(os.path.join(gaccs.DATA, f[:-5], "history"))]
    days = lightning_days(codes, FIRST)
    today = datetime.now(timezone.utc).date()
    todo = sorted((d for d in days if d not in done and d not in nofile and date.fromisoformat(d) < today - timedelta(days=1)), reverse=True)
    if not todo:
        st.update({"left": 0, "checked_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        print("Rain under lightning: up to date")
        return
    print(f"Rain under lightning: {len(todo)} lightning days to read (newest first)")
    try:
        lm.pygrib()                         # installs pygrib and numpy if this run hasn't yet
    except Exception as e:
        print(f"Rain under lightning: couldn't install the GRIB reader ({e}); will try again next run")
        return
    psas = vw.load_psas()
    locate, where = vw.make_locator(psas), {}
    n_read, t0 = 0, time.time()
    for ds in todo:
        if deadline and time.time() > deadline:
            break
        d = date.fromisoformat(ds)
        try:
            url = qpe_url(d + timedelta(days=1))
            if not url:
                if d < today - timedelta(days=10):          # old and still missing: the archive doesn't have it
                    nofile.add(ds)
                print(f"  {ds}: no MRMS 24-hour rain file yet")
                continue
            q = read_qpe(lm.get(url))
        except Exception as e:
            print(f"  {ds}: rain not read ({e}); will try again next run")
            continue
        by_g = defaultdict(list)
        for g in sorted(days[ds]):
            per = defaultdict(lambda: [0, 0, 0.0])
            for lon, lat in lit_tiles(g, ds):
                k = (round(lon, 2), round(lat, 2))
                if k not in where:
                    where[k] = locate(lat, lon)
                p = where[k]
                if not p or gaccs.gacc_of(p) != g:
                    continue
                m = square_mean(q, lon, lat)
                if m is None:
                    continue
                per[p][0] += 1
                per[p][1] += m >= WET_IN
                per[p][2] += m
            for p, (lit, wet, tot) in sorted(per.items()):
                by_g[g].append({"date": ds, "psa": p, "lit": lit, "wet": wet, "mean_in": f"{tot / lit:.2f}"})
        for g, rows in by_g.items():
            path = os.path.join(hdir(g), f"rain_{ds[:4]}.csv")
            old = [r for r in vw.read_csv(path) if r["date"] != ds] if os.path.exists(path) else []
            vw.write_csv(path, sorted(old + rows, key=lambda r: (r["date"], r["psa"])), COLS)
        done.add(ds)
        n_read += 1
    st.update({"done": sorted(done), "nofile": sorted(nofile), "left": len([d for d in todo if d not in done and d not in nofile]),
               "total": len(days), "checked_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    print(f"Rain under lightning: {n_read} days read in {(time.time() - t0) / 60:.0f} min, {st['left']} to go")
    if own:
        json.dump(idx, open(IDX_PATH, "w"), indent=1, sort_keys=True)


if __name__ == "__main__":
    run()
