#!/usr/bin/env python3
"""
Each PSA's Large Fire size, as the 7-Day product description defines it: "a fire meeting the size of the
top 5% of historic 'daily largest fires' during a typical fire season for each PSA."

From data/sit209/fire_days_<YEAR>.csv (daily growth of every fire with an ICS-209 report):
  1. for every PSA and day, the daily largest fire = the most acres any one fire grew that day
     (only true one-day growth: reports one day apart, or a fire's first report on or the day after discovery)
  2. those days make up the PSA's fire season (days when a reported fire grew)
  3. the Large Fire size is the 95th percentile of the daily largest fires (the top 5%)

Writes data/sit209/psa_thresholds.csv. Rerun after importing a new year.
"""

import csv
import glob
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402
import verify_weather as vw  # noqa: E402

DIR = os.path.join(vw.DATA, "sit209")
COLS = ["psa", "gacc", "large_fire_acres", "fire_days", "years", "first_year", "last_year", "median_daily_largest",
        "largest_day_acres", "largest_day", "largest_day_fire"]
MIN_DAYS = 20          # fewer active days than this: use the GACC-wide value instead


def pct(vals, p):
    v = sorted(vals)
    if not v:
        return None
    k = max(0, min(len(v) - 1, int(round(p / 100 * len(v) + 0.5)) - 1))     # nearest rank
    return v[k]


def main():
    best = {}                 # (psa, date) -> (acres, fire)
    years = defaultdict(set)
    for path in sorted(glob.glob(os.path.join(DIR, "fire_days_*.csv"))):
        for r in vw.read_csv(path):
            if not r["psa"]:
                continue
            try:
                g, span = float(r["growth_acres"]), int(r["span_days"] or 0)
            except ValueError:
                continue
            if g <= 0 or span != 1:
                continue
            k = (r["psa"], r["date"])
            if g > best.get(k, (0, ""))[0]:
                best[k] = (g, r["name"])
            years[r["psa"]].add(r["date"][:4])
    per = defaultdict(list)
    for (psa, d), (g, name) in best.items():
        per[psa].append((g, d, name))
    by_gacc = defaultdict(list)
    for psa, v in per.items():
        by_gacc[gaccs.gacc_of(psa)] += [x[0] for x in v]
    rows = []
    for psa in sorted(per):
        v = per[psa]
        vals = [x[0] for x in v]
        top = max(v)
        own = len(vals) >= MIN_DAYS
        thr = pct(vals if own else by_gacc[gaccs.gacc_of(psa)], 95)
        ys = sorted(years[psa])
        rows.append({"psa": psa, "gacc": gaccs.gacc_of(psa), "large_fire_acres": int(round(thr)),
                     "fire_days": len(vals) if own else f"{len(vals)} (GACC value used)", "years": len(ys),
                     "first_year": ys[0], "last_year": ys[-1], "median_daily_largest": int(round(pct(vals, 50))),
                     "largest_day_acres": int(round(top[0])), "largest_day": top[1], "largest_day_fire": top[2]})
    vw.write_csv(os.path.join(DIR, "psa_thresholds.csv"), rows, COLS)
    print(f"{len(rows)} PSAs: Large Fire size from {sum(1 for r in rows if isinstance(r['fire_days'], int))} PSAs' own history; "
          f"the rest use their GACC's value (fewer than {MIN_DAYS} fire days)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
