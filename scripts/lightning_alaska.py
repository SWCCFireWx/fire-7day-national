#!/usr/bin/env python3
"""Alaska lightning per PSA from AICC's Alaska Lightning Detection System (ALDS) files.

NCEI's tiles and MRMS cover only the lower 48, so Alaska uses the strike files AICC posts on
https://fire.ak.blm.gov/predsvcs/maps.php:
    Historical_Lightning_2012_forward_as_txt.zip   every strike since 2012 (re-read when AICC updates it)
    CurrentYearLightning_TXT.zip                   this season's strikes (re-read whenever it changes)
Cloud-to-ground strikes are counted per PSA per Alaska day (midnight to midnight Alaska time, which suits
afternoon storms better than a UTC day) and written in the same files the rest of the site uses, so the Lightning
tab, high flash days and holdovers work for Alaska the same way:
    data/AK/history/flashes_<YEAR>.csv        date, psa, flashes   (2015 on)
    data/AK/history/flash_tiles/<YYYY-MM>.csv  d, lon, lat, n       (0.1-degree tiles, 2023 on)
AICC's column names are found from each file's header; the first lines of the log say which columns were used.
Run by the backfill workflow; on its own:  python scripts/lightning_alaska.py
"""
import csv
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

BASE = "https://fire.ak.blm.gov/content/maps/aicc/Data/Data%20(zipped%20text)/"
FILES = ["Historical_Lightning_2012_forward_as_txt.zip", "CurrentYearLightning_TXT.zip"]
FIRST_YEAR = 2015
TILE_FIRST = 2023
AKT = ZoneInfo("America/Anchorage")
COLS = ["date", "psa", "flashes", "tiles"]
TILE_COLS = ["d", "lon", "lat", "n"]


def stamp(url):
    """When the file last changed, without downloading it (a 1-byte request if the server refuses HEAD)."""
    for req in (urllib.request.Request(url, method="HEAD", headers={"User-Agent": "fire-7day-verification"}),
                urllib.request.Request(url, headers={"User-Agent": "fire-7day-verification", "Range": "bytes=0-0"})):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                h = r.headers
                return h.get("Last-Modified") or h.get("ETag") or (h.get("Content-Range") or "").split("/")[-1] or h.get("Content-Length") or "?"
        except Exception as e:
            err = e
    raise err


def download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": "fire-7day-verification"})
    with urllib.request.urlopen(req, timeout=600) as r, open(path, "wb") as fh:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            fh.write(b)


def pick(header, *names, avoid=()):
    h = [c.strip().lower() for c in header]
    for n in names:
        for i, c in enumerate(h):
            if re.fullmatch(n, c) and not any(a in c for a in avoid):
                return i
    return None


FMTS = ["%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%Y/%m/%d %H:%M:%S",
        "%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M", "%Y%m%d%H%M%S"]


def parse_time(s):
    s = s.strip().rstrip("Z").split(".")[0].replace("T", " ") if "T" in s else s.strip().rstrip("Z").split(".")[0]
    for f in FMTS:
        try:
            return datetime.strptime(s, f.replace("T", " "))
        except ValueError:
            continue
    try:                                    # epoch milliseconds or seconds
        v = float(s)
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def strikes(zpath):
    """(Alaska date 'YYYY-MM-DD', lat, lon) for every cloud-to-ground strike in a zip of text files."""
    with zipfile.ZipFile(zpath) as z:
        for name in z.namelist():
            if not name.lower().endswith((".txt", ".csv")) or "/." in name or name.lower().endswith("readme.txt"):
                continue
            with z.open(name) as fh:
                text = io.TextIOWrapper(fh, encoding="utf-8", errors="replace", newline="")
                first = text.readline()
                delim = max([",", "\t", "|", ";"], key=first.count)
                header = next(csv.reader([first], delimiter=delim))
                ila = pick(header, r"lat(itude)?", r".*latitude.*", r"y")
                ilo = pick(header, r"lon(g|gitude)?", r".*longitude.*", r"x")
                split = ("year", "month", "day", "hour", "min", "sec", "yr", "julian")
                iutc = pick(header, r".*utc.*(date|time).*", r"(date|time).*utc.*", r"utc.*", avoid=split)
                iloc = pick(header, r".*local.*(date|time).*", r".*(akdt|akst).*", avoid=split)
                iany = pick(header, r"(strike)?_?(date)?_?time", r"datetime", r"date_?time", r"timestamp", r".*date.*", avoid=("local", "utc") + split)
                itime = pick(header, r"time", avoid=("date", "local", "utc"))
                ityp = pick(header, r".*(strike_?type|stroketype|type|cloud|cg|ic).*", avoid=("lat", "lon", "date", "time"))
                it, utc = (iutc, True) if iutc is not None else (iloc, False) if iloc is not None else (iany, True)
                # or the time split over several columns (YEAR, MONTH, DAY, HOUR ...), UTC or local by their names
                parts = None
                if it is None:
                    for pre, u in (("utc_?|gmt_?", True), ("local_?", False), ("", True)):
                        iy, im_, id_ = (pick(header, rf"({pre}){n}") for n in ("year|yr", "month|mon|mo", "day|dy"))
                        if None not in (iy, im_, id_):
                            ih = pick(header, rf"({pre})(hour|hr)")
                            parts, utc = (iy, im_, id_, ih), u
                            it = iy
                            break
                if ila is None or ilo is None or it is None:
                    print(f"Alaska lightning: {name}: can't find latitude/longitude/time in {header}; skipped")
                    continue
                print(f"Alaska lightning: {name}: columns {header}")
                print(f"Alaska lightning: {name}: using {header[ila]}, {header[ilo]}, {'/'.join(header[i] for i in parts if i is not None) if parts else header[it]}"
                      f"{' + ' + header[itime] if itime is not None and it == iany else ''} ({'UTC' if utc else 'Alaska time'})"
                      f"{', type ' + header[ityp] if ityp is not None else ''}")
                for row in csv.reader(text, delimiter=delim):
                    try:
                        lat, lon = float(row[ila]), float(row[ilo])
                    except (ValueError, IndexError):
                        continue
                    if ityp is not None and ityp < len(row):
                        t = row[ityp].strip().lower()
                        if "cloud" in t or t in ("ic", "cc", "c"):
                            continue
                    if parts:
                        try:
                            dt = datetime(int(float(row[parts[0]])), int(float(row[parts[1]])), int(float(row[parts[2]])),
                                          int(float(row[parts[3]])) if parts[3] is not None and row[parts[3]].strip() else 12)
                        except (ValueError, IndexError):
                            continue
                    else:
                        ts = row[it] + (" " + row[itime] if itime is not None and it == iany and len(row[it].strip()) <= 10 else "")
                        dt = parse_time(ts)
                    if not dt:
                        continue
                    if utc:
                        dt = dt.replace(tzinfo=timezone.utc).astimezone(AKT)
                    if dt.year < FIRST_YEAR:
                        continue
                    yield dt.strftime("%Y-%m-%d"), lat, lon


def run(deadline=None, idx=None):
    idx_path = os.path.join(gaccs.DATA, "history.json")
    own = idx is None
    if own:
        idx = json.load(open(idx_path)) if os.path.exists(idx_path) else {}
    seen = idx.setdefault("ak_lightning_files", {})
    if idx.get("ak_lightning_format") != 2:
        seen.clear()
        idx["ak_lightning_format"] = 2
    psas = {k: v for k, v in vw.load_psas().items() if k.startswith("AK")}
    if not psas:
        print("Alaska lightning: no Alaska PSA boundaries yet; skipped")
        return
    locate, tile_psa = vw.make_locator(psas), {}
    hd = os.path.join(gaccs.gacc_dir("AK"), "history")
    for f in FILES:
        if deadline and time.time() > deadline:
            print("Alaska lightning: out of time this run; the next run continues")
            break
        try:
            st = stamp(BASE + f)
        except Exception as e:
            print(f"Alaska lightning: {f} unavailable ({e}); will try again next run")
            continue
        if seen.get(f) == st and st != "?":
            continue
        with tempfile.TemporaryDirectory() as tmp:
            zp = os.path.join(tmp, f)
            try:
                download(BASE + f, zp)
            except Exception as e:
                print(f"Alaska lightning: {f} download failed ({e}); will try again next run")
                continue
            per, tiles, days, sq = defaultdict(int), defaultdict(lambda: defaultdict(int)), set(), defaultdict(set)
            for d, lat, lon in strikes(zp):
                k = (math.floor(lon * 10) / 10 + 0.05, math.floor(lat * 10) / 10 + 0.05)
                k = (round(k[0], 2), round(k[1], 2))
                if k not in tile_psa:
                    tile_psa[k] = locate(k[1], k[0])
                p = tile_psa[k]
                days.add(d)
                if p:
                    per[(d, p)] += 1
                    sq[(d, p)].add(k)
                    if int(d[:4]) >= TILE_FIRST:
                        tiles[d[:7]][(int(d[8:10]), k[0], k[1])] += 1
        if not days:
            print(f"Alaska lightning: {f}: no strikes read; check the column names above")
            continue
        years = sorted({int(d[:4]) for d in days})
        span = (min(days), max(days))
        os.makedirs(hd, exist_ok=True)
        for y in years:
            path = os.path.join(hd, f"flashes_{y}.csv")
            old = [r for r in vw.read_csv(path) if not (span[0] <= r["date"] <= span[1])] if os.path.exists(path) else []
            rows = [{"date": d, "psa": p, "flashes": n, "tiles": len(sq[(d, p)])} for (d, p), n in per.items() if d.startswith(str(y))]
            vw.write_csv(path, sorted(old + rows, key=lambda r: (r["date"], r["psa"])), COLS)
        for ym, t in tiles.items():
            tp = os.path.join(hd, "flash_tiles", f"{ym}.csv")
            os.makedirs(os.path.dirname(tp), exist_ok=True)
            vw.write_csv(tp, [{"d": d, "lon": lo, "lat": la, "n": n} for (d, lo, la), n in sorted(t.items())], TILE_COLS)
        seen[f] = st
        old = idx.get("ak_lightning_status") or {}
        idx["ak_lightning_status"] = {"through": max(max(days), old.get("through", "")), "first": min([min(days)] + [old["first"]] if old.get("first") else [min(days)]), "checked_utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())}
        if own:
            with open(idx_path, "w") as fh:
                json.dump(idx, fh, indent=1, sort_keys=True)
        print(f"Alaska lightning: {f}: {sum(per.values()):,} cloud-to-ground strikes in {len({p for _, p in per})} PSAs, {span[0]} to {span[1]}")


if __name__ == "__main__":
    run()
