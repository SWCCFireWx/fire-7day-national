#!/usr/bin/env python3
"""
Apply a GACC's settings change submitted from the website's Criteria tab.

The website opens a GitHub issue titled "[criteria XX] ..." whose body holds a ```json block:
  { "gacc": "SW", "criteria_sets": {...}, "schedule": [...], "typical_peak_max_f": {...},
    "typical_max": {...}, "erc_fuel_model": "Y", "editors": [...],
    "confirm_add": [{date, psa, trigger, notes}], "confirm_remove": [...] }

Confirmed by-hand trigger days ({"gacc", "confirm_only": true, "confirm_add", "confirm_remove"}) are
accepted from anyone with a GitHub account; they only touch data/<CODE>/confirmed.csv.

Criteria changes: repository admins (the owner and any collaborators), plus any usernames in that
GACC's "editors" list (empty by default). Everyone else is rejected and asked to email the site owner.
Set OPEN_EDITING = True below to let anyone with a GitHub account change criteria.

Writes config/gaccs/<CODE>.json and data/<CODE>/confirmed.csv, and criteria_result.md for the reply.
Environment: ISSUE_BODY, ISSUE_AUTHOR, ISSUE_ASSOC. Exit 0 = applied, 1 = rejected.
"""

import csv
import json
import os
import re
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaccs  # noqa: E402

RESULT = os.path.join(gaccs.ROOT, "criteria_result.md")
OPEN_EDITING = False
COND_LIMITS = {"sustained_mph": (1, 100), "gust_mph": (1, 150), "gust_hours": (1, 24), "rh_max": (1, 100),
               "temp_above_typical": (-30, 50), "erc_min": (0, 150), "bi_min": (0, 300)}
SN_LIMITS = {"default": (1, 30), "small_psa_station_count": (0, 30), "small_psa_needed": (1, 30)}


def fail(msg):
    with open(RESULT, "w") as fh:
        fh.write(f"**Not applied.** {msg}\n\nNothing was changed.\n")
    print("REJECTED:", msg)
    sys.exit(1)


def text(s, n):
    return re.sub(r"[\x00-\x1f<>`]", "", str(s or "")).strip()[:n]


def number(v, lo, hi, what, integer=False):
    if v is None or v == "":
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        fail(f"{what} isn't a number.")
    if not lo <= v <= hi:
        fail(f"{what} = {v:g} is outside {lo} to {hi}.")
    return int(round(v)) if integer else (int(v) if v == int(v) else round(v, 1))


def clean_trigger(t, where):
    letter = str(t.get("letter", "")).strip().upper()
    if not re.fullmatch(r"[A-Z]", letter):
        fail(f"{where}: trigger letter '{letter}' must be a single letter A-Z.")
    name = text(t.get("name"), 40) or letter
    method = t.get("method")
    if method not in ("auto", "manual"):
        fail(f"{where}: trigger {letter} must be checked automatically or by hand.")
    color = t.get("color") if t.get("color") in ("orange", "red") else "orange"
    out = {"letter": letter, "name": name, "color": color, "method": method, "description": text(t.get("description"), 400)}
    w = t.get("wind")
    out["wind"] = None
    if w:
        out["wind"] = {"sustained_mph": number(w.get("sustained_mph"), *COND_LIMITS["sustained_mph"], f"{where} {letter} sustained wind"),
                       "gust_mph": number(w.get("gust_mph"), *COND_LIMITS["gust_mph"], f"{where} {letter} gusts"),
                       "gust_hours": number(w.get("gust_hours") or 1, *COND_LIMITS["gust_hours"], f"{where} {letter} gust hours", True)}
        for k, lim in (("gust_mph_high", (1, 150)), ("rh_max_high", (1, 100))):     # optional second tier
            v = number(w.get(k), *lim, f"{where} {letter} {k.replace('_', ' ')}")
            if v is not None:
                out["wind"][k] = v
        if out["wind"]["sustained_mph"] is None and out["wind"]["gust_mph"] is None:
            out["wind"] = None
    for k in ("rh_max", "temp_above_typical", "erc_min", "bi_min"):
        out[k] = number(t.get(k), *COND_LIMITS[k], f"{where} {letter} {k.replace('_', ' ')}")
    months = sorted({int(m) for m in (t.get("months") or []) if str(m).isdigit() and 1 <= int(m) <= 12})
    if months:
        out["months"] = months                 # checked automatically only in these months
    if method == "auto" and not (out["wind"] or any(out[k] is not None for k in ("rh_max", "temp_above_typical", "erc_min", "bi_min"))):
        fail(f"{where}: automatic trigger {letter} needs at least one station condition (wind, RH, temperature, ERC or BI).")
    return out


REVIEW_COLS = ["date", "psa", "note", "by"]


def save_review(path, sub, psa_ok, author):
    """Merge review_add / review_remove (notes on misses and false alarms) into review_notes.csv."""
    def items(key):
        out = []
        for it in sub.get(key) or []:
            d = str((it or {}).get("date", ""))
            try:
                if date.fromisoformat(d) > date.today():
                    fail(f"Review note date {d} is in the future.")
            except ValueError:
                fail(f"Review note date '{d}' isn't a valid date.")
            psa = str(it.get("psa", "")).upper()
            if not psa_ok(psa):
                fail(f"{psa} isn't a PSA on this site.")
            note = re.sub(r"[\x00-\x1f<>`]", "", str(it.get("note") or "")).strip()[:150].replace(",", ";")
            if key == "review_add" and not note:
                fail(f"The note for {psa} on {d} is empty.")
            out.append({"date": d, "psa": psa, "note": note, "by": author})
        if len(out) > 300:
            fail("Too many review notes in one save (300 at most).")
        return out
    add, rem = items("review_add"), items("review_remove")
    rows = []
    if os.path.exists(path):
        with open(path, newline="") as fh:
            rows = [r for r in csv.DictReader(fh) if r.get("date")]
    key = lambda r: (r["date"], r["psa"].upper())
    gone = {key(r) for r in rem}
    keep = {key(r): r for r in rows if key(r) not in gone}
    for r in add:
        keep[key(r)] = r
    if add or rem:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=REVIEW_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(sorted(keep.values(), key=key))
    if not add and not rem:
        fail("No review notes were included.")
    lines = ["**Review notes saved** by @" + author + ". The website shows them within a few minutes.", ""]
    lines += [f"- {r['date']} {r['psa']}: {r['note']}" for r in add] + [f"- Removed note: {r['date']} {r['psa']}" for r in rem]
    return lines


def save_confirmed(g, sub, letters):
    """Merge confirm_add / confirm_remove into data/<g>/confirmed.csv. Returns (added, removed)."""
    def conf(key):
        out = []
        for it in sub.get(key) or []:
            d = str((it or {}).get("date", ""))
            try:
                dd = date.fromisoformat(d)
            except ValueError:
                fail(f"Confirmed day '{d}' isn't a valid date.")
            if dd > date.today():
                fail(f"Confirmed day {d} is in the future.")
            psa, tr = str(it.get("psa", "")).upper(), str(it.get("trigger", "")).upper()
            if gaccs.gacc_of(psa) != g or not re.fullmatch(r"[A-Z0-9]{3,8}", psa):
                fail(f"{psa} isn't a {g} PSA.")
            if key == "confirm_add" and tr not in letters:
                fail(f"Trigger '{tr}' isn't defined for {g}.")
            out.append({"date": d, "psa": psa, "trigger": tr, "notes": text(it.get("notes"), 125).replace(",", ";")})
        if len(out) > 500:
            fail("Too many confirmed days in one save (500 at most).")
        return out
    add, rem = conf("confirm_add"), conf("confirm_remove")
    cpath = os.path.join(gaccs.gacc_dir(g), "confirmed.csv")
    rows = []
    if os.path.exists(cpath):
        with open(cpath, newline="") as fh:
            rows = [r for r in csv.DictReader(fh) if r.get("date")]
    key = lambda r: (r["date"], r["psa"].upper(), r["trigger"].upper())
    gone = {key(r) for r in rem}
    keep = {key(r): r for r in rows if key(r) not in gone}
    for r in rows:   # an automatic Lightning day that's removed stays on file as "exclude" so it isn't added back
        if key(r) in gone and (r.get("notes") or "").startswith("auto:"):
            keep[key(r)] = {**r, "notes": "exclude (removed on the website); was " + r["notes"][5:].strip()}
    # automatic Lightning days from the past-years backfill live in history/lightning_auto.csv;
    # removing one records an "exclude" row here so the website stops showing it
    hpath = os.path.join(gaccs.gacc_dir(g), "history", "lightning_auto.csv")
    if os.path.exists(hpath):
        with open(hpath, newline="") as fh:
            hist = {key(r): r for r in csv.DictReader(fh) if r.get("date")}
        have = {key(r) for r in rows}
        for k in gone:
            if k in hist and k not in have:
                keep[k] = {**hist[k], "notes": "exclude (removed on the website); was " + (hist[k].get("notes") or "")[5:].strip()}
    # Lightning days the website works out from lightning starts aren't stored anywhere: removing one records an exclude row
    have = {key(r) for r in rows}
    for k in gone:
        if k not in have and k not in keep and k[2] == "L":
            keep[k] = {"date": k[0], "psa": k[1], "trigger": "L", "notes": "exclude (removed on the website); was auto from lightning starts"}
    for r in add:
        keep[key(r)] = r
    if add or rem:
        with open(cpath, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["date", "psa", "trigger", "notes"], extrasaction="ignore")
            w.writeheader()
            w.writerows(sorted(keep.values(), key=key))
    return add, rem


def save_thresholds(g, given, author):
    """Significant fire thresholds for this GACC's PSAs (data/psa_fire_thresholds.csv); returns summary lines."""
    if not isinstance(given, dict):
        return []
    import csv
    cur = gaccs.psa_fire_thresholds()
    changed = []
    for psa, v in given.items():
        psa = str(psa).strip().upper()
        if gaccs.gacc_of(psa) != g or not re.fullmatch(r"[A-Z0-9]{3,8}", psa) or not isinstance(v, dict):
            fail(f"{psa} isn't a {g} PSA.")
        meth = str(v.get("method") or "").lower()
        if meth not in ("size", "number", ""):
            fail(f"{psa}: the threshold type must be size or number.")
        acres = number(v.get("sig_fire_acres"), 1, 1000000, f"{psa} significant fire size") if meth == "size" else None
        count = number(v.get("sig_fire_count"), 1, 1000, f"{psa} significant fire count", True) if meth == "number" else None
        if meth == "size" and acres is None or meth == "number" and count is None:
            fail(f"{psa}: a {meth} threshold needs a value.")
        old = cur.get(psa, {})
        for k in DRY_KEEP:
            row[k] = old.get(k, "")
        row = {"psa": psa, "gacc": g, "method": meth, "sig_fire_acres": "" if acres is None else (int(acres) if acres == int(acres) else acres),
               "sig_fire_count": "" if count is None else int(count), "notes": text(v.get("notes"), 200)}
        if all(str(old.get(k, "")) == str(row[k]) for k in ("method", "sig_fire_acres", "sig_fire_count", "notes")):
            continue
        row.update({"source": f"Changed on the website by @{author}", "updated": date.today().isoformat()})
        cur[psa] = row
        changed.append(psa + ": " + (f"{row['sig_fire_acres']} ac" if meth == "size" else f"{row['sig_fire_count']} fires in a day" if meth == "number" else "GACC default"))
    if changed:
        with open(gaccs.THRESH_PATH, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=gaccs.THRESH_COLS, lineterminator="\n", extrasaction="ignore")
            w.writeheader()
            w.writerows(sorted(cur.values(), key=lambda r: r["psa"]))
        return ["- Significant fire thresholds changed: " + "; ".join(changed)]
    return []


DRY_PATH = os.path.join(gaccs.DATA, "psa_dryness_thresholds.csv")
DRY_COLS = ["psa", "gacc", "fm_param", "fuel_model", "fm_low", "fm_mod", "erc_low", "erc_mod", "tmin_low", "tmin_mod",
            "bi_low", "bi_mod", "rhmin_low", "rhmin_mod", "ffmc_low", "ffmc_mod", "dmc_low", "dmc_mod",
            "fen_low", "fen_mod", "fen2_low", "fen2_mod", "source", "updated", "notes"]
# True: drier when lower. FFMC and DMC (Alaska, from AKFF) are drier when higher.
DRY_IDX = {"fm": True, "erc": False, "bi": False, "tmin": False, "rhmin": True, "ffmc": False, "dmc": False}
DRY_KEEP = ["fen_low", "fen_mod", "fen2_low", "fen2_mod"]        # kept as given (not editable on the site yet)


def save_dryness(g, given, author):
    """Dryness breakpoints for this GACC's PSAs (data/psa_dryness_thresholds.csv); returns summary lines."""
    if not isinstance(given, dict):
        return []
    import csv
    cur = {}
    if os.path.exists(DRY_PATH):
        with open(DRY_PATH, newline="") as fh:
            cur = {r["psa"].upper(): r for r in csv.DictReader(fh)}
    changed = []
    for psa, v in given.items():
        psa = str(psa).strip().upper()
        if gaccs.gacc_of(psa) != g or not re.fullmatch(r"[A-Z0-9]{3,8}", psa) or not isinstance(v, dict):
            fail(f"{psa} isn't a {g} PSA.")
        row = {"psa": psa, "gacc": g, "fuel_model": (cur.get(psa) or {}).get("fuel_model") or "Y",
               "fm_param": str(v.get("fm_param") or "").upper(), "notes": text(v.get("notes"), 200)}
        if row["fm_param"] not in ("", "10-HR", "100-HR", "1000-HR"):
            fail(f"{psa}: the fuel moisture size must be 10-HR, 100-HR or 1000-HR.")
        for k, lower in DRY_IDX.items():
            lo = number(v.get(k + "_low"), -50, 1000, f"{psa} {k} Low") if v.get(k + "_low") not in ("", None) else None
            mo = number(v.get(k + "_mod"), -50, 1000, f"{psa} {k} Moderate") if v.get(k + "_mod") not in ("", None) else None
            if (lo is None) != (mo is None):
                fail(f"{psa}: enter both the Low and Moderate value for {k.upper()}, or neither.")
            if lo is not None and (lo <= mo if lower else lo >= mo):
                fail(f"{psa} {k.upper()}: Low should be {'higher' if lower else 'lower'} than Moderate.")
            fmt = lambda x: "" if x is None else (int(x) if x == int(x) else x)
            row[k + "_low"], row[k + "_mod"] = fmt(lo), fmt(mo)
        if row["fm_low"] != "" and not row["fm_param"]:
            fail(f"{psa}: pick the fuel moisture size for its fuel moisture breakpoints.")
        old = cur.get(psa, {})
        keys = ["fm_param", "notes"] + [k + s_ for k in DRY_IDX for s_ in ("_low", "_mod")]
        if all(str(old.get(k, "")) == str(row[k]) for k in keys):
            continue
        row.update({"source": f"Changed on the website by @{author}", "updated": date.today().isoformat()})
        cur[psa] = row
        changed.append(psa)
    if changed:
        with open(DRY_PATH, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=DRY_COLS, lineterminator="\n", extrasaction="ignore")
            w.writeheader()
            w.writerows(sorted(cur.values(), key=lambda r: r["psa"]))
        return ["- Dryness thresholds changed: " + ", ".join(changed)]
    return []


def main():
    body = os.environ.get("ISSUE_BODY", "")
    author = os.environ.get("ISSUE_AUTHOR", "").strip()
    admin = os.environ.get("ISSUE_ASSOC", "") in ("OWNER", "MEMBER", "COLLABORATOR")
    m = re.search(r"```json\s*(\{.*?\})\s*```", body, re.S)
    if not m:
        fail("Couldn't find the settings block. Please save from the website rather than editing the issue text.")
    try:
        sub = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        fail(f"The settings block isn't valid ({e}).")
    g = str(sub.get("gacc", "")).upper()
    if not re.fullmatch(r"[A-Z]{2,4}", g) or not os.path.exists(gaccs.config_path(g)):
        fail(f"Unknown GACC '{g}'.")
    cfg = gaccs.load_config(g, create=False)
    editors = [e.lower() for e in cfg.get("editors", [])]

    # ---- review notes on misses / false alarms: open to anyone, criteria untouched
    if sub.get("review_only"):
        lines = save_review(os.path.join(gaccs.gacc_dir(g), "review_notes.csv"), sub, lambda p: gaccs.gacc_of(p) == g and bool(re.fullmatch(r"[A-Z0-9]{3,8}", p)), author)
        with open(RESULT, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        print("\n".join(lines))
        print(f"GACC={g}")
        return 0

    # ---- confirmed days only: open to anyone, criteria untouched
    if sub.get("confirm_only"):
        letters = {t["letter"] for st in (cfg.get("criteria_sets") or {}).values() if isinstance(st, dict)
                   for t in st.get("triggers", [])}
        add, rem = save_confirmed(g, sub, letters)
        if not add and not rem:
            fail("No confirmed days were included.")
        lines = [f"**Confirmed days recorded for {cfg.get('name', g)}** by @{author}. The website, map and verification update within a few minutes.", ""]
        if add:
            lines.append("- Added: " + "; ".join(f"{r['date']} {r['psa']} {r['trigger']}" + (f" ({r['notes']})" if r['notes'] else "") for r in add))
        if rem:
            lines.append("- Removed: " + "; ".join(f"{r['date']} {r['psa']} {r['trigger']}" for r in rem))
        with open(RESULT, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        print("\n".join(lines))
        print(f"GACC={g}")
        return 0

    if not OPEN_EDITING and not admin and author.lower() not in editors:
        fail(f"Only the site owner can change {cfg.get('name', g)}'s criteria. To request a change, email Krista King at krista.king@usda.gov.")

    # ---- editor list (admins only)
    if "editors" in sub:
        new_ed = sorted({text(e, 39).lstrip("@") for e in sub.get("editors") or [] if re.fullmatch(r"@?[A-Za-z0-9-]{1,39}", str(e).strip())}, key=str.lower)
        if [e.lower() for e in new_ed] != sorted(editors):
            if not admin:
                fail("Only repository admins can change the editor list.")
            cfg["editors"] = new_ed

    # ---- criteria sets
    sets_in = sub.get("criteria_sets")
    if not isinstance(sets_in, dict) or not sets_in or len(sets_in) > 20:
        fail("Between 1 and 20 criteria sets are required.")
    sets = {}
    for raw_name, s in sets_in.items():
        name = text(raw_name, 40)
        if not name or name.startswith("_") or name in sets or not isinstance(s, dict):
            fail(f"'{raw_name}' isn't a usable set name (empty, duplicate or malformed).")
        trig = s.get("triggers") or []
        if not isinstance(trig, list) or len(trig) > 12:
            fail(f"Set '{name}': up to 12 triggers.")
        clean = [clean_trigger(t, f"Set '{name}'") for t in trig]
        if len({t["letter"] for t in clean}) != len(clean):
            fail(f"Set '{name}': two triggers use the same letter.")
        sn = s.get("stations_needed") or {}
        sets[name] = {"description": text(s.get("description"), 200),
                      "stations_needed": {k: number(sn.get(k), *v, f"Set '{name}' stations {k.replace('_', ' ')}", True) for k, v in SN_LIMITS.items()},
                      "triggers": clean}
        if None in sets[name]["stations_needed"].values():
            fail(f"Set '{name}': every 'stations needed' value is required.")

    # ---- schedule
    sched, seen = [], set()
    for e in sub.get("schedule") or []:
        frm = str((e or {}).get("from", ""))
        try:
            date.fromisoformat(frm)
        except ValueError:
            fail(f"Schedule date '{frm}' isn't valid.")
        st = text(e.get("set"), 40)
        if st not in sets:
            fail(f"Schedule entry on {frm} uses set '{st}', which doesn't exist.")
        if frm in seen:
            fail(f"Two schedule entries start on {frm}.")
        seen.add(frm)
        sched.append({"from": frm, "set": st, "note": text(e.get("note"), 200)})
    if not sched:
        fail("The schedule needs at least one entry.")
    sched.sort(key=lambda e: e["from"])

    # ---- typical max, fuel model
    tpm = {}
    for psa, v in (sub.get("typical_peak_max_f") or {}).items():
        if psa.startswith("_") or v in (None, ""):
            continue
        if gaccs.gacc_of(psa) != g:
            fail(f"{psa} isn't a {g} PSA.")
        tpm[psa.upper()] = number(v, 40, 130, f"Typical max for {psa}")
    tm = sub.get("typical_max") or cfg.get("typical_max") or {}
    typical = {"base_f_at_1000ft": number(tm.get("base_f_at_1000ft"), 60, 130, "Typical max at 1,000 ft") or 98,
               "drop_per_1000ft": number(tm.get("drop_per_1000ft"), 0, 8, "Typical max drop per 1,000 ft") or 0}
    fm = str(sub.get("erc_fuel_model", cfg.get("erc_fuel_model", "Y"))).upper()
    if fm not in ("V", "W", "X", "Y", "Z"):
        fail("ERC fuel model must be V, W, X, Y or Z.")

    # local lightning threshold (Ignition Trigger): number of lightning starts in a PSA in one day
    lt = number(sub.get("lightning_auto_starts", cfg.get("lightning_auto_starts", 5)), 1, 200, "Lightning starts threshold")
    lq = int(number(sub.get("lightning_percentile", cfg.get("lightning_percentile", 85)), 70, 95, "Lightning percentile") or 85)
    lm = int(number(sub.get("lightning_min_starts", cfg.get("lightning_min_starts", 3)), 1, 50, "Minimum lightning starts") or 3)
    lw = int(number(sub.get("lightning_window_days", cfg.get("lightning_window_days", 3)), 1, 7, "Lightning window") or 3)
    lt_src = "local" if sub.get("lightning_threshold_source", cfg.get("lightning_threshold_source")) == "local" else "default"
    lt_note = text(sub.get("lightning_threshold_note", cfg.get("lightning_threshold_note", "")), 200)

    add, rem = save_confirmed(g, sub, {t["letter"] for st in sets.values() for t in st["triggers"]})
    thr_lines = save_thresholds(g, sub.get("psa_fire_thresholds"), author)
    thr_lines += save_dryness(g, sub.get("psa_dryness_thresholds"), author)

    cfg.update({"criteria_sets": sets, "schedule": sched, "typical_peak_max_f": dict(sorted(tpm.items())),
                "typical_max": typical, "erc_fuel_model": fm,
                "lightning_auto_starts": int(lt) if lt is not None else 5, "lightning_threshold_source": lt_src,
                "lightning_percentile": lq if lq in (70, 75, 80, 85, 90, 95) else 85, "lightning_min_starts": lm, "lightning_window_days": lw,
                "lightning_threshold_note": lt_note})
    gaccs.save_config(g, cfg)

    today = date.today().isoformat()
    active = next((e["set"] for e in reversed(sched) if e["from"] <= today), sched[0]["set"])
    lines = [f"**Applied to {cfg.get('name', g)}** by @{author}. The website shows the changes within a few minutes.", "",
             *([f"- Reason: {text(sub.get('note'), 300)}"] if sub.get("note") else []),
             f"- In use today: **{active}** ({', '.join(t['letter'] + ' ' + t['name'] for t in sets[active]['triggers'])})",
             f"- Sets: {', '.join(sets)}",
             "- Schedule: " + "; ".join(f"{e['set']} from {e['from']}" for e in sched)]
    if add:
        lines.append("- Confirmed days added: " + "; ".join(f"{r['date']} {r['psa']} {r['trigger']}" for r in add))
    if rem:
        lines.append("- Confirmed days removed: " + "; ".join(f"{r['date']} {r['psa']} {r['trigger']}" for r in rem))
    lines += thr_lines
    if "editors" in sub and admin:
        lines.append("- Editors: " + (", ".join("@" + e for e in cfg["editors"]) or "none"))
    with open(RESULT, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"GACC={g}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
