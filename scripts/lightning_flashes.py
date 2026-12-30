#!/usr/bin/env python3
"""Daily cloud-to-ground lightning flashes per PSA, from NOAA NCEI's public NLDN tile summaries.

NCEI publishes, for the lower 48, the number of cloud-to-ground flashes each day in 0.1-degree tiles
(Severe Weather Data Inventory, https://www.ncei.noaa.gov/pub/data/swdi/database-csv/v2/):
    nldn-tiles-<YEAR>.csv.gz      one file per finished year
    nldn-tiles-<YYYYMM>.csv.gz    one file per month of the current year, about 5 days after the month ends
Each tile is assigned to the PSA its centre falls in, and the day's flashes are added up per PSA.
Days are UTC days, as NCEI counts them (an evening storm in the West can fall on the next UTC day).

Writes data/<GACC>/history/flashes_<YEAR>.csv (date, psa, flashes; days with no flashes are left out),
and from TILE_FIRST on every tile inside a PSA: data/<GACC>/history/flash_tiles/<YYYY-MM>.csv (d = day of month,
lon, lat = tile centre, n = flashes) for the Lightning tab's tile map,
and records in data/history.json which files were read ("flashes_files": name -> size), so a file is only
read again when NCEI updates it. Alaska and Hawaii aren't covered by these tiles.

Run by the backfill workflow; can also be run on its own:  python scripts/lightning_flashes.py [--first 2020]
"""
import argparse
import csv
import gzip
import io
import json
import math
import os
import re
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

BASE = "https://www.ncei.noaa.gov/pub/data/swdi/database-csv/v2/"
FIRST_YEAR = 2015        # ten-plus seasons for each PSA's percentiles, all from the upgraded (post-2013) NLDN
TILE_FIRST = 2023        # tile-by-tile values are kept from here on (the years the forecasts cover), for the tile map
TILE_COLS = ["d", "lon", "lat", "n"]
COLS = ["date", "psa", "flashes", "tiles"]     # tiles: how many 0.1-degree squares in the PSA had lightning that day
FORMAT = 2                                     # bumped when the files gain a column: every file is read again once


def get(url, tries=4, timeout=300):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "fire-7day-verification (GitHub Actions)"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:          # NCEI is mid-migration and sometimes slow: wait and try again
            last = e
            print(f"  NCEI {url.rsplit('/', 1)[-1] or 'file list'}: {e} (try {i + 1} of {tries})", flush=True)
            if i < tries - 1:
                time.sleep(15 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def listing():
    """{file name: last-modified stamp} of the nldn-tiles files NCEI has (the stamp tells when one was updated)."""
    html = get(BASE, tries=2, timeout=60).decode("utf-8", "replace")     # a small page: don't wait long on it
    out = {}
    for m in re.finditer(r'href="(nldn-tiles-(?:\d{4}|\d{6})\.csv\.gz)"(.{0,300}?)(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})', html, re.S):
        out[m.group(1)] = m.group(3)
    for m in re.finditer(r'(nldn-tiles-(?:\d{4}|\d{6})\.csv\.gz)', html):    # names without a readable date
        out.setdefault(m.group(1), "?")
    return out


def wanted(files, first):
    """The files to read: every finished year from `first`, and the months of a year with no yearly file."""
    years = {int(re.search(r"-(\d{4})\.csv", f).group(1)) for f in files if re.search(r"-\d{4}\.csv", f)}
    out = [f for f in files if re.search(r"-(\d{4})\.csv", f) and int(re.search(r"-(\d{4})\.csv", f).group(1)) >= first]
    out += [f for f in files if re.search(r"-(\d{6})\.csv", f) and int(re.search(r"-(\d{4})\d{2}\.csv", f).group(1)) >= first
            and int(re.search(r"-(\d{4})\d{2}\.csv", f).group(1)) not in years]
    return sorted(out)


def read_tiles(raw):
    """Yields (YYYY-MM-DD, lon, lat, flashes) from one gzipped tile file, whatever its exact header."""
    text = gzip.GzipFile(fileobj=io.BytesIO(raw)).read().decode("utf-8", "replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    # NCEI starts each file with "#" description lines; the header is the first line naming lon and lat
    # (it may itself start with "#"), and the data follows it
    hi = next((i for i, ln in enumerate(lines[:50]) if "lon" in ln.lower() and "lat" in ln.lower() and "," in ln), None)
    if hi is None:                              # no header at all: NCEI's documented order is day, lon, lat, count
        hi, head = -1, ["zday", "centerlon", "centerlat", "total_count"]
    else:
        head = [h.strip().lstrip("#").strip().lower() for h in lines[hi].split(",")]
    pick = lambda *names: next((i for i, h in enumerate(head) if any(n in h for n in names)), None)
    i_d, i_x, i_y, i_n = pick("zday", "day", "date"), pick("lon"), pick("lat"), pick("total", "count", "flash", "strike")
    if None in (i_d, i_x, i_y, i_n):
        raise RuntimeError(f"unexpected columns: {lines[hi][:200] if hi >= 0 else lines[0][:200]}")
    for ln in lines[hi + 1:]:
        if ln.startswith("#"):
            continue
        p = ln.split(",")
        try:
            d = re.sub(r"\D", "", p[i_d])[:8]
            yield f"{d[:4]}-{d[4:6]}-{d[6:8]}", float(p[i_x]), float(p[i_y]), int(float(p[i_n]))
        except (ValueError, IndexError):
            continue


TILE_COUNTS = os.path.join(gaccs.DATA, "psa_tile_counts.csv")


def psa_tile_counts(psas):
    """How many 0.1-degree squares (centers on the tenth of a degree, like NCEI's) fall in each PSA, for lightning
    coverage: data/psa_tile_counts.csv (psa, tiles). Written when missing or when the PSAs change."""
    have = {r["psa"] for r in vw.read_csv(TILE_COUNTS)} if os.path.exists(TILE_COUNTS) else set()
    if have == set(psas):
        return
    locate, out = vw.make_locator(psas), []
    for p, g in psas.items():
        x0, y0, x1, y1 = vw.bbox(g)
        n = 0
        for i in range(int(math.floor(x0 * 10)), int(math.ceil(x1 * 10)) + 1):
            for j in range(int(math.floor(y0 * 10)), int(math.ceil(y1 * 10)) + 1):
                lon, lat = i / 10, j / 10
                if any(vw.point_in_ring(lon, lat, poly[0]) and not any(vw.point_in_ring(lon, lat, h) for h in poly[1:])
                       for poly in vw.polys_of(g) if poly):
                    n += 1
        out.append({"psa": p, "tiles": max(n, 1)})
    vw.write_csv(TILE_COUNTS, sorted(out, key=lambda r: r["psa"]), ["psa", "tiles"])
    print(f"Lightning: squares per PSA saved for {len(out)} PSAs")


def run(first=FIRST_YEAR, deadline=None, idx=None):
    """idx: the backfill's history.json contents (it saves them); on its own, this reads and writes the file."""
    idx_path = os.path.join(gaccs.DATA, "history.json")
    own = idx is None
    if own:
        idx = json.load(open(idx_path)) if os.path.exists(idx_path) else {}
    seen = idx.setdefault("flashes_files", {})
    if idx.get("flashes_format") != FORMAT:     # files written before the tiles column: read them all again
        seen.clear()
        idx["flashes_format"] = FORMAT
        print("Lightning flashes: adding the lightning coverage (tiles) column; every NOAA file is read again once")
    try:
        files = listing()
    except Exception as e:
        print(f"Lightning flashes: NCEI file list unavailable ({e}); will try again next run")
        return
    want = wanted(files, first)
    todo = [f for f in want if seen.get(f) != files[f] or files[f] == "?"]

    def status():                      # for the website's Data status tab
        got = [f for f in want if f in seen]
        months = [re.search(r"-(\d{4})(\d{2})?\.csv", f).groups() for f in got]
        last = max((f"{y}-{m or '12'}" for y, m in months), default="")
        idx["flashes_status"] = {"files": len(want), "read": len(got), "through_month": last,
                                 "waiting": [f for f in want if f not in seen], "checked_utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())}
    if not todo:
        status()
        psa_tile_counts(vw.load_psas())     # the website needs these for coverage even when no file is new
        print("Lightning flashes: up to date")
        return
    psas = vw.load_psas()
    locate, tile_psa = vw.make_locator(psas), {}
    psa_tile_counts(psas)
    for f in todo:
        if deadline and time.time() > deadline:
            print("Lightning flashes: out of time this run; the next run continues")
            break
        try:
            raw = get(BASE + f)
            got = list(read_tiles(raw))
        except Exception as e:
            print(f"Lightning flashes: {f} not read ({e}); will try again next run")
            continue
        if not got:
            print(f"Lightning flashes: {f}: no rows read; will try again next run")
            continue
        per = defaultdict(int)                     # (date, psa) -> flashes
        ntile = defaultdict(int)                   # (date, psa) -> squares with lightning
        tiles = defaultdict(list)                  # (gacc, YYYY-MM) -> tile rows
        for d, x, y, n in got:
            k = (round(x, 2), round(y, 2))
            if k not in tile_psa:
                tile_psa[k] = locate(y, x)
            p = tile_psa[k]
            if p:
                per[(d, p)] += n
                if n > 0:
                    ntile[(d, p)] += 1
                if int(d[:4]) >= TILE_FIRST:
                    tiles[(gaccs.gacc_of(p), d[:7])].append({"d": int(d[8:10]), "lon": k[0], "lat": k[1], "n": n})
        for (g, ym), rows in tiles.items():
            tp = os.path.join(gaccs.gacc_dir(g), "history", "flash_tiles", f"{ym}.csv")
            os.makedirs(os.path.dirname(tp), exist_ok=True)
            vw.write_csv(tp, sorted(rows, key=lambda r: (r["d"], r["lat"], r["lon"])), TILE_COLS)
        days = {d for d, _ in per}
        by_gy = defaultdict(list)
        for (d, p), n in per.items():
            by_gy[(gaccs.gacc_of(p), int(d[:4]))].append({"date": d, "psa": p, "flashes": n, "tiles": ntile[(d, p)]})
        span = (min(days), max(days)) if days else None
        for (g, y), rows in by_gy.items():
            path = os.path.join(gaccs.gacc_dir(g), "history", f"flashes_{y}.csv")
            old = [r for r in vw.read_csv(path) if not (span and span[0] <= r["date"] <= span[1])]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            vw.write_csv(path, sorted(old + rows, key=lambda r: (r["date"], r["psa"])), COLS)
        seen[f] = files[f]
        if own:
            with open(idx_path, "w") as fh:
                json.dump(idx, fh, indent=1, sort_keys=True)
        status()
        print(f"Lightning flashes: {f}: {sum(per.values()):,} flashes in {len({p for _, p in per}):,} PSAs over {len(days)} days")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--first", type=int, default=FIRST_YEAR)
    run(ap.parse_args().first)
