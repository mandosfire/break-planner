"""Offline V11.4.9 regression tests: speed, wrong-shift guards, WB70 checks, small fixes.

Run: python test_hotfix_v1149.py   (no Streamlit, Google or Plotly needed)
"""
from __future__ import annotations
import ast
import random
import time as _time
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np

import optimizer
import planning_guards
import roster
from planning_guards import (
    fixed_wb70_feasibility, next_shift_target, password_matches,
    plan_input_fingerprint, unmatched_wb70_for_plan,
)
from roster import canonical_shift, normalize_name, parse_shift_code, validate_roster

HERE = Path(__file__).parent
script = (HERE / "app.py").read_text(encoding="utf-8")
tree = ast.parse(script)
MORNING_SHIFT_CODES = ("0730-1630", "0800-1700", "0900-1800")
from planning_core import shift_rule_defaults  # moved out of app.py in V12.0

# 1. All modules come from the same release --------------------------------
app_version = next(n.value.value for n in tree.body if isinstance(n, ast.Assign)
                   and getattr(n.targets[0], "id", "") == "APP_VERSION")
import optimizer_v12, planning_core
versions = {m.__name__: m.MODULE_VERSION for m in (roster, optimizer, planning_guards, optimizer_v12, planning_core)}
assert set(versions.values()) == {app_version}, (app_version, versions)
assert f'page_title=f"Live Break Planner · V{{APP_VERSION}}"' in script
print("PASS one release version across all modules:", app_version)

# 2. Password gate accepts Turkish characters ------------------------------
assert password_matches("Şifre-ığü 2026", "Şifre-ığü 2026")
assert not password_matches("Sifre-igu 2026", "Şifre-ığü 2026")
assert not password_matches("", "x") and password_matches("abc", "abc")
assert "hmac.compare_digest(code" not in script
print("PASS password gate works with non-ASCII passwords")

# 3. Next shift in Istanbul time -------------------------------------------
cases = {
    datetime(2026, 12, 7, 6, 0): ("2026-12-07", "0730-1630"),
    datetime(2026, 12, 7, 7, 30): ("2026-12-07", "1500-0000"),   # Morning already started
    datetime(2026, 12, 7, 14, 59): ("2026-12-07", "1500-0000"),
    datetime(2026, 12, 7, 19, 24): ("2026-12-07", "2330-0800"),
    datetime(2026, 12, 7, 23, 45): ("2026-12-08", "0730-1630"),
    datetime(2026, 12, 8, 1, 0): ("2026-12-08", "0730-1630"),
}
for now, expected in cases.items():
    got = next_shift_target(now)[:2]
    assert got == expected, (now, got, expected)
assert "date.today().isoformat()" not in script.split("def break_planner")[1].split("def storage_help")[0]
print("PASS next-shift preselection (Istanbul time), incl. after-midnight cases")

# 4. Input fingerprint: stable, sensitive, NaN-safe ------------------------
rule = {"earliest": "08:15", "final": "15:45", "min_gap": 45, "max_gap": 105,
        "durations": {"Short": 15, "Meal": 30, "WB20": 20, "WB70": 70}}
recs = [{"Name": "A", "Include": True, "WB70": False, "Fixed WB70 Start": float("nan")},
        {"Name": "B", "Include": np.bool_(True), "WB70": True, "Fixed WB70 Start": "10:00"}]
fp = plan_input_fingerprint("2026-12-13", "HLC", "1500-0000", recs, rule, "snapR", "snapW")
same = [{"Name": "A", "Include": True, "WB70": False, "Fixed WB70 Start": None},
        {"Name": "B", "Include": True, "WB70": True, "Fixed WB70 Start": "10:00"}]
assert fp == plan_input_fingerprint("2026-12-13", "HLC", "1500-0000", same, rule, "snapR", "snapW")
variants = [
    ("2026-12-14", "HLC", "1500-0000", recs, rule, "snapR", "snapW"),
    ("2026-12-13", "AZ", "1500-0000", recs, rule, "snapR", "snapW"),
    ("2026-12-13", "HLC", "2330-0800", recs, rule, "snapR", "snapW"),
    ("2026-12-13", "HLC", "1500-0000", [dict(recs[0], Include=False), recs[1]], rule, "snapR", "snapW"),
    ("2026-12-13", "HLC", "1500-0000", recs, dict(rule, final="16:10"), "snapR", "snapW"),
    ("2026-12-13", "HLC", "1500-0000", recs, rule, "snapR2", "snapW"),
]
assert all(plan_input_fingerprint(*v) != fp for v in variants)
assert 'payload.get("input_fingerprint")!=current_fingerprint' in script
print("PASS plan input fingerprint detects date/PU/shift/table/rule/snapshot changes")


# 5. Roster validation: identical result to the V11.4.8 quadratic loop, fast ----
def reference_pair_issues(rows):
    """V11.4.8 algorithm for duplicate active assignments (pairwise)."""
    timed = defaultdict(list)
    for row in rows:
        if parse_shift_code(str(row.get("shift_code", "")).strip().upper()):
            timed[row.get("date", "")].append(row)
    seen, out = set(), []
    for day, group in timed.items():
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                same_email = a.get("email") and b.get("email") and str(a["email"]).casefold() == str(b["email"]).casefold()
                same_name = normalize_name(a.get("name")) and normalize_name(a.get("name")) == normalize_name(b.get("name"))
                if not (same_email or same_name):
                    continue
                locs = sorted([f"{a['pu']} ({a['shift_code']})", f"{b['pu']} ({b['shift_code']})"])
                desc = ("Active in multiple PUs" if a["pu"] != b["pu"] else "Duplicate active assignment in same PU") + ": " + " + ".join(locs)
                ident = (day, normalize_name(a["name"]), desc)
                if ident in seen:
                    continue
                seen.add(ident)
                out.append({"Severity": "Error", "Date": day, "PU": " / ".join(sorted({a["pu"], b["pu"]})), "Issue": desc, "Moderator": a["name"]})
    # validate_roster returns issues stably sorted by (Date, PU, Moderator).
    return sorted(out, key=lambda x: (x["Date"], x["PU"], x["Moderator"]))


rng = random.Random(1149)
codes = ["0730-1630", "0800-1700", "0900-1800", "1500-0000", "2330-0800", "OFF", "ATT", "MEDICAL", "Tİ", "YI"]
rows = []
for person in range(140):
    pu = roster.PUS[person % 5]
    for d in range(60):
        day = (date(2026, 11, 4) + timedelta(days=d)).isoformat()
        rows.append({"date": day, "pu": pu, "name": f"Moderatör {person} Çağrı", "email": f"m{person}@example.com",
                     "wd_id": str(1000 + person), "shift_code": rng.choice(codes)})
timed_rows = [r for r in rows if parse_shift_code(r["shift_code"])]
for r in rng.sample(timed_rows, 20):     # same person in another PU
    rows.append(dict(r, pu=rng.choice([p for p in roster.PUS if p != r["pu"]])))
for r in rng.sample(timed_rows, 10):     # duplicate row, same PU
    rows.append(dict(r))
for r in rng.sample(timed_rows, 6):      # name-only match (different email)
    rows.append(dict(r, email="other." + r["email"], pu=rng.choice([p for p in roster.PUS if p != r["pu"]])))
for r in rng.sample(timed_rows, 6):      # email-only match (different spelling)
    rows.append(dict(r, name=r["name"] + " X"))
start = _time.perf_counter()
issues = validate_roster(rows)
elapsed = _time.perf_counter() - start
errors = [i for i in issues if i["Severity"] == "Error"]
assert errors == reference_pair_issues(rows), "duplicate-assignment issues differ from V11.4.8"
assert len(errors) >= 30
assert not any(i["Issue"].startswith("Unrecognized shift/status code") for i in issues), "MEDICAL/Tİ/YI still warn"
assert elapsed < 1.5, f"validate_roster too slow: {elapsed:.2f}s for {len(rows)} rows"
some = errors[0]
pu_code = next(canonical_shift(r["shift_code"]) for r in rows
               if r["date"] == some["Date"] and normalize_name(r["name"]) == normalize_name(some["Moderator"]) and parse_shift_code(r["shift_code"]))
pu_of = next(r["pu"] for r in rows if r["date"] == some["Date"] and normalize_name(r["name"]) == normalize_name(some["Moderator"]) and canonical_shift(r["shift_code"]) == pu_code)
assert roster.affected_conflicts(rows, some["Date"], pu_of, pu_code) == roster.affected_conflicts(rows, some["Date"], pu_of, pu_code, issues=issues)
assert "issues=cached_roster_issues(" in script
print(f"PASS roster validation identical to V11.4.8 ({len(errors)} conflicts), {len(rows)} rows in {elapsed*1000:.0f} ms")

# 6. Fixed WB70 feasibility at upload time --------------------------------
plan_rows = [
    {"date": "2026-12-08", "pu": "HLC", "name": "Late Fixed", "shift_code": "0730-1630"},
    {"date": "2026-12-08", "pu": "HLC", "name": "Good Fixed", "shift_code": "0730-1630"},
    {"date": "2026-12-08", "pu": "Agent", "name": "Nine Start", "shift_code": "0900-1800"},
    {"date": "2026-12-08", "pu": "Agent", "name": "Nine Too Early", "shift_code": "0900-1800"},
    {"date": "2026-12-08", "pu": "HLC", "name": "Mid Fixed", "shift_code": "1500-0000"},
]
entries = [
    {"date": "2026-12-08", "pu": "HLC", "shift": "Morning", "name": "Late Fixed", "fixed_start": "15:00", "duration": ""},
    {"date": "2026-12-08", "pu": "HLC", "shift": "Morning", "name": "Good Fixed", "fixed_start": "10:00", "duration": ""},
    {"date": "2026-12-08", "pu": "Agent", "shift": "Morning", "name": "Nine Start", "fixed_start": "11:15", "duration": ""},
    # 09:00 start, WB70 at 11:00: no Short fits before it within 60-90 min inside time.
    {"date": "2026-12-08", "pu": "Agent", "shift": "Morning", "name": "Nine Too Early", "fixed_start": "11:00", "duration": ""},
    {"date": "2026-12-08", "pu": "HLC", "shift": "Mid", "name": "Mid Fixed", "fixed_start": "18:00", "duration": "50"},
    {"date": "2026-12-08", "pu": "HLC", "shift": "Mid", "name": "Nobody", "fixed_start": "18:00", "duration": ""},
    {"date": "2026-12-08", "pu": "HLC", "shift": "Morning", "name": "Good Fixed No Time", "fixed_start": "", "duration": ""},
]
unfixable, relaxed, checked = fixed_wb70_feasibility(entries, plan_rows, shift_rule_defaults)
assert checked == 5, checked
# HLC Morning 07:30-16:30, meeting 15:00-16:10: only 20 min left before shift end (< 45) -> cannot be planned.
assert [p["Moderator"] for p in unfixable] == ["Late Fixed"], unfixable
assert "20 min before the shift ends" in unfixable[0]["Problem"]
# Agent 09:00 start, meeting 11:00: planned with a per-person relaxation (inside >= 45 kept).
assert [r["Moderator"] for r in relaxed] == ["Nine Too Early"], relaxed
print("PASS fixed WB70 upload check: impossible meetings flagged, relaxable ones listed with the relaxation")

# 7. WB70 entries that match nobody in the plan -----------------------------
orphans = unmatched_wb70_for_plan(entries, "2026-12-08", "HLC", "1500-0000", ["Mid Fixed"])
assert [e["name"] for e in orphans] == ["Nobody"]
assert unmatched_wb70_for_plan(entries, "2026-12-08", "HLC", "0730-1630", ["late fixed", "GOOD FIXED"]) == [entries[6]]
print("PASS plan-time warning for WB70 assignments that match nobody in the plan")

# 8. Solver status: MILP plan is no longer labelled as fallback -------------
dur = {"Short": 15, "Meal": 30, "WB20": 20, "WB70": 70}
counts = {"Short": 3, "Meal": 1, "WB20": 1, "WB70": 0}
pats = optimizer.build_candidate_patterns(counts, dur, 540, 60, 480, 270, 420, 60, 90, None, True, max_patterns=40)
timeline = list(range(0, 541, 5))
cols = [optimizer.pattern_vectors(p, dur, timeline) for p in pats]
vec = (np.stack([a for a, _ in cols], 1), np.stack([w for _, w in cols], 1))
mods = [{"Counts": counts, "TicketModerator": False} for _ in range(6)]
res = optimizer.optimize_pattern_selection(mods, [pats] * 6, [vec] * 6, timeline, np.ones(len(timeline)))
assert res["SolverStatus"] == "optimal" and res["UsedFallback"] is False, res["SolverStatus"]
assert '"solver_status": result.get("SolverStatus"' in (HERE / "planning_core.py").read_text(encoding="utf-8")
print("PASS solver status reported separately from greedy fallback")
print("ALL V11.4.9 HOTFIX TESTS PASSED")
