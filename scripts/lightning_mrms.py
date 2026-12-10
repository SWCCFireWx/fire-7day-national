#!/usr/bin/env python3
"""Cloud-to-ground lightning per PSA from NOAA's MRMS lightning density (a check on, and a stand-in for, NCEI's counts).

NCEI's NLDN tile counts (lightning_flashes.py) arrive about 5 days after each month ends, so the last few weeks have
none. MRMS publishes "NLDN_CG_030min_AvgDensity" every 2 minutes: the average cloud-to-ground flash density
(flashes per km2 per minute) over the last 30 minutes on a 0.01-degree grid, from the same NLDN network.
Taking the grids at :00 and :30 of every hour and multiplying by 30 minutes and each cell's area gives an estimate of
the flashes that fell in each half hour; 48 of those make a UTC day (the same day NCEI uses, so the two compare).

Where both cover a day the website compares them (Lightning tab and Data status), which checks both sources: a big
difference in a PSA points to a gap in one of them. Where only MRMS covers a day, the Lightning tab uses it, marked
as preliminary, until NCEI's counts arrive.

Files come from NOAA's open-data archive on AWS (noaa-mrms-pds, kept for years), or for the last day or so from
mrms.ncep.noaa.gov when the archive hasn't caught up.

Writes
    data/<GACC>/history/mrms_flashes_<YEAR>.csv     date, psa, flashes, halfhours (how many of the 48 grids were read)
    data/<GACC>/history/mrms_tiles/<YYYY-MM>.csv     d, lon, lat, n  (0.1-degree tiles, like NCEI's)
    data/mrms_status.json                            which days are done, which are incomplete, last run
Run by the backfill workflow every hour (up to 30% of each run); on its own:  python scripts/lightning_mrms.py
"""
import argparse
import gzip
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

PRODUCT = "NLDN_CG_030min_AvgDensity"
AWS = "https://noaa-mrms-pds.s3.amazonaws.com/"
AWS_PREFIX = f"CONUS/{PRODUCT}_00.00/"
LIVE = f"https://mrms.ncep.noaa.gov/2D/{PRODUCT}/"
FIRST = "2025-05-01"       # one full season before today, so there's plenty of overlap with NCEI to compare
WINDOW_MIN = 30
IDX_PATH = os.path.join(gaccs.DATA, "history.json")       # progress is kept in history.json under "mrms" (the backfill saves it)
COLS = ["date", "psa", "flashes", "halfhours", "tiles"]
TILE_COLS = ["d", "lon", "lat", "n"]
KM_PER_DEG = 111.195


def get(url, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "fire-7day-verification"}), timeout=60) as r:
                return r.read()
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(3 * (k + 1))


def pygrib():
    try:
        import pygrib as pg
    except ImportError:                     # not in the workflow's Python yet: install it once (wheels include eccodes)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "pygrib", "numpy"], check=True)
        import pygrib as pg
    return pg


def aws_files(day):
    """{HHMMSS: url} for one UTC day in the AWS archive."""
    out, token = {}, ""
    while True:
        q = f"?list-type=2&prefix={AWS_PREFIX}{day:%Y%m%d}/" + (f"&continuation-token={urllib.request.quote(token)}" if token else "")
        x = get(AWS + q).decode()
        for k in re.findall(r"<Key>([^<]+)</Key>", x):
            m = re.search(r"_(\d{8})-(\d{6})\.grib2\.gz$", k)
            if m:
                out[m.group(2)] = AWS + k
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", x)
        if not m:
            return out
        token = m.group(1)


def live_files(day):
    try:
        x = get(LIVE).decode()
    except Exception:
        return {}
    out = {}
    for name in set(re.findall(rf'href="(MRMS_{PRODUCT}_00\.00_{day:%Y%m%d}-(\d{{6}})\.grib2\.gz)"', x)):
        out[name[1]] = LIVE + name[0]
    return out


def pick_halfhours(files, day):
    """The file closest to each :00 and :30 (within 4 minutes), so the 48 windows tile the day without overlap.
    The window ending at 00:00 the next day belongs to this day; the one ending at 00:00 this day doesn't."""
    stamps = sorted(files)
    secs = {s: int(s[:2]) * 3600 + int(s[2:4]) * 60 + int(s[4:]) for s in stamps}
    picks = []
    for k in range(1, 49):                  # window ends 00:30 ... 24:00
        end = k * 1800
        best = None
        for s, t in secs.items():
            if abs(t - end) <= 240 and (best is None or abs(t - end) < abs(secs[best] - end)):
                best = s
        if best is not None:
            picks.append(files[best])
        elif end == 86400:
            picks.append(("next", day + timedelta(days=1)))   # 00:00 of the next day
    return picks


def read_grid(pg, raw):
    """(lat, lon, flashes) for every cell with lightning in one 30-minute grid."""
    import numpy as np
    with tempfile.NamedTemporaryFile(suffix=".grib2") as fh:
        fh.write(gzip.decompress(raw))
        fh.flush()
        g = pg.open(fh.name).message(1)
        v = g.values
        v = np.ma.filled(v, 0) if np.ma.isMaskedArray(v) else v
        nj, ni = v.shape
        la0, lo0 = g["latitudeOfFirstGridPointInDegrees"], g["longitudeOfFirstGridPointInDegrees"]
        dla, dlo = g["jDirectionIncrementInDegrees"], g["iDirectionIncrementInDegrees"]
        south_up = g["jScansPositively"] == 1
    j, i = np.nonzero(v > 0)
    if not len(j):
        return []
    lat = la0 + (j * dla if south_up else -j * dla)
    lon = lo0 + i * dlo
    lon = np.where(lon > 180, lon - 360, lon)
    area = (KM_PER_DEG * dla) * (KM_PER_DEG * dlo * np.cos(np.radians(lat)))
    n = v[j, i] * WINDOW_MIN * area
    return list(zip(lat.tolist(), lon.tolist(), n.tolist()))


def run(first=FIRST, deadline=None, idx=None):
    own = idx is None
    if own:
        idx = json.load(open(IDX_PATH)) if os.path.exists(IDX_PATH) else {}
    st = idx.setdefault("mrms", {})
    if st.get("format") != 2:                # rows before the tiles column: read those days again once
        st.update(done=[], partial={}, format=2)
    if not st.get("done"):                  # an older version kept it in its own file
        try:
            st.update(json.load(open(os.path.join(gaccs.DATA, "mrms_status.json"))))
        except (OSError, ValueError):
            pass

    def save():
        if own:
            with open(IDX_PATH, "w") as fh:
                json.dump(idx, fh, indent=1, sort_keys=True)
    done = set(st.get("done", []))
    part = st.get("partial", {})                 # day -> half hours read, for days the archive was missing grids
    today = datetime.now(timezone.utc).date()
    last = today - timedelta(days=1)             # the most recent full UTC day
    days = []
    d = date.fromisoformat(first)
    while d <= last:
        if d.isoformat() not in done:
            days.append(d)
        d += timedelta(days=1)
    days.sort(reverse=True)                      # newest first: the days NCEI doesn't cover yet matter most
    if not days:
        print("MRMS lightning: up to date")
        return
    pg = pygrib()
    psas = vw.load_psas()
    locate, tile_psa = vw.make_locator(psas), {}
    n_done = empty = 0
    for day in days:
        if deadline and time.time() > deadline:
            print("MRMS lightning: out of time this run; the next run continues")
            break
        ds = day.isoformat()
        try:
            files = aws_files(day)
            if len(files) < 600 and (today - day).days <= 2:     # archive not caught up: the live server keeps about a day
                files = {**live_files(day), **files}
            picks = pick_halfhours(files, day)
            if picks and isinstance(picks[-1], tuple):
                nd = picks[-1][1]
                nf = aws_files(nd) or live_files(nd)
                first_next = min(nf) if nf else None
                if first_next and int(first_next[:2]) * 3600 + int(first_next[2:4]) * 60 + int(first_next[4:]) <= 240:
                    picks[-1] = nf[first_next]
                else:
                    picks.pop()
        except Exception as e:
            print(f"MRMS lightning: {ds} file list unavailable ({e}); will try again next run")
            continue
        if len(picks) < 40 and (today - day).days <= 3:
            print(f"MRMS lightning: {ds} has only {len(picks)} of 48 half hours so far; will try again next run")
            continue
        if len(picks) < 24:                       # under half the day: not worth a partial count
            empty += 1
            if empty >= 3 and not n_done and not done:
                print(f"MRMS lightning: no {PRODUCT} grids found for {empty} days in a row; the archive may not carry it. Nothing marked done.")
                return
            if (today - day).days > 3 and done:     # older day missing from an archive that has others: note it and move on
                part[ds] = 0
                done.add(ds)
                print(f"MRMS lightning: {ds} not in the archive ({len(picks)} of 48 half hours)")
            continue
        tiles = defaultdict(float)
        read = 0
        from concurrent.futures import ThreadPoolExecutor
        def fetch(url):                          # downloads run 8 at a time; reading the grids stays one at a time
            try:
                return get(url)
            except Exception as e:
                return e
        with ThreadPoolExecutor(8) as ex:
            raws = list(ex.map(fetch, picks))
        for raw in raws:
            try:
                if isinstance(raw, Exception):
                    raise raw
                for la, lo, n in read_grid(pg, raw):
                    tiles[(math.floor(lo * 10) / 10 + 0.05, math.floor(la * 10) / 10 + 0.05)] += n
                read += 1
            except Exception as e:
                print(f"MRMS lightning: {ds}: skipped one grid ({e})")
        per, trows, ntile = defaultdict(float), defaultdict(list), defaultdict(int)
        for (lo, la), n in tiles.items():
            k = (round(lo, 2), round(la, 2))
            if k not in tile_psa:
                tile_psa[k] = locate(k[1], k[0])
            p = tile_psa[k]
            if p and n >= 0.5:
                per[p] += n
                ntile[p] += 1
                trows[gaccs.gacc_of(p)].append({"d": day.day, "lon": k[0], "lat": k[1], "n": int(round(n))})
        by_g = defaultdict(list)
        for p, n in per.items():
            by_g[gaccs.gacc_of(p)].append({"date": ds, "psa": p, "flashes": int(round(n)), "halfhours": read, "tiles": ntile[p]})
        for g in {gaccs.gacc_of(p) for p in psas}:
            hd = os.path.join(gaccs.gacc_dir(g), "history")
            path = os.path.join(hd, f"mrms_flashes_{day.year}.csv")
            old = [r for r in vw.read_csv(path) if r["date"] != ds]
            if by_g.get(g) or old:
                os.makedirs(hd, exist_ok=True)
                # a day with no lightning in a GACC still gets a row with 0 for one PSA, so "read, none" differs from "not read"
                rows = by_g.get(g) or [{"date": ds, "psa": "", "flashes": 0, "halfhours": read}]
                vw.write_csv(path, sorted(old + rows, key=lambda r: (r["date"], r["psa"])), COLS)
            tp = os.path.join(hd, "mrms_tiles", f"{ds[:7]}.csv")
            oldt = [r for r in vw.read_csv(tp) if int(r["d"]) != day.day] if os.path.exists(tp) else []
            if trows.get(g) or oldt:
                os.makedirs(os.path.dirname(tp), exist_ok=True)
                vw.write_csv(tp, sorted(oldt + trows.get(g, []), key=lambda r: (int(r["d"]), float(r["lat"]), float(r["lon"]))), TILE_COLS)
        done.add(ds)
        if read < 48:
            part[ds] = read
        else:
            part.pop(ds, None)
        n_done += 1
        st.update(done=sorted(done), partial=part, first=first, checked_utc=time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()))
        save()
        print(f"MRMS lightning: {ds}: {sum(per.values()):,.0f} flashes in {len(per)} PSAs ({read} of 48 half hours)")
    left = sum(1 for d in days if d.isoformat() not in done)
    st.update(done=sorted(done), partial=part, first=first, left=left, checked_utc=time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()))
    save()
    print(f"MRMS lightning: {n_done} days read this run, {left} to go")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--first", default=FIRST)
    ap.add_argument("--minutes", type=float, default=0)
    a = ap.parse_args()
    run(a.first, time.time() + a.minutes * 60 if a.minutes else None)
