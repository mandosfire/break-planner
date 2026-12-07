"""Offline tests for the V12 headcount engine (no Streamlit, Google or Plotly needed).

Run: python test_v12_engine.py
"""
from __future__ import annotations
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta

import numpy as np

import roster
from optimizer import build_candidate_patterns, pattern_vectors
from optimizer_v12 import ABS_MIN_INSIDE, Profile, best_pattern, relax_fixed_wb70, solve
from planning_core import compute_breaks, neighbor_context, shift_rule_defaults


def mk(total=540, wb70=False, fixed=None, e=45, f=495, ms=270, me=420, mn=45, mx=105, allow=True, mode="strict", d70=70):
    return Profile(total, (("Short", 3), ("Meal", 1), ("WB20", 0 if wb70 else 1), ("WB70", 1 if wb70 else 0)),
                   (("Short", 15), ("Meal", 30), ("WB20", 20), ("WB70", d70)), e, f, ms, me, mn, mx, fixed, allow,
                   None, None, mode)


def audit(p, pat):
    """Independent check of one day against every individual rule."""
    dur, cnt = dict(p.durations), dict(p.counts)
    order, starts = pat["Order"], pat["Starts"]
    assert Counter(order) == {k: v for k, v in cnt.items() if v}
    assert order[0] != "Meal"
    ends = [s + dur[t] for t, s in zip(order, starts)]
    gaps = [starts[0]] + [starts[i] - ends[i - 1] for i in range(1, len(order))] + [p.total - ends[-1]]
    assert all(max(p.min_inside, ABS_MIN_INSIDE) <= g <= p.max_inside for g in gaps), gaps
    assert starts[0] >= p.earliest and max(ends) <= p.final
    for t, s in zip(order, starts):
        if t == "Meal" and not cnt.get("WB70"):
            assert p.meal_start <= s and s + dur[t] <= p.meal_end
        if t == "WB70" and p.fixed_wb70 is not None:
            assert s == p.fixed_wb70
        if t == "WB70" and p.fixed_wb70 is None and not p.allow_wb70_second_half:
            assert s + dur[t] <= p.total / 2
    n = len(order)

    def exc(i):
        if p.long_mode == "all":
            return True
        if p.long_mode == "neighbor":
            return (i > 0 and order[i - 1] == "WB70") or (i < n and order[i] == "WB70")
        return False
    for i in range(len(gaps) - 1):
        if gaps[i] >= 90 and gaps[i + 1] >= 90:
            assert exc(i) or exc(i + 1), gaps


# 1. Exact per-person DP agrees with the V11 generator and never loses to it ---
profiles = [mk(), mk(mn=60, mx=90, e=60, f=480), mk(wb70=True), mk(wb70=True, allow=False), mk(wb70=True, fixed=150),
            mk(wb70=True, fixed=150, mn=60, mx=90, e=60, f=480), mk(total=510, e=45, f=465, ms=150, me=330),
            mk(wb70=True, fixed=450), mk(wb70=True, fixed=450, mode="neighbor"), mk(wb70=True, fixed=450, mode="all"),
            mk(wb70=True, fixed=120, mn=60, mx=90, e=60, f=480), mk(wb70=True, fixed=135, mn=60, mx=90, e=60, f=480),
            mk(wb70=True, d70=50, fixed=200)]
rng = np.random.default_rng(12)
checks = 0
for p in profiles:
    legacy = build_candidate_patterns(dict(p.counts), dict(p.durations), p.total, p.earliest, p.final, p.meal_start,
                                      p.meal_end, p.min_inside, p.max_inside, p.fixed_wb70, p.allow_wb70_second_half,
                                      max_patterns=400, wb70_priority_mode=p.long_mode)
    got = best_pattern(p)
    assert (got is not None) == bool(legacy), p
    if got is None:
        continue
    audit(p, got[1])
    timeline = list(range(0, p.total + 1, 5))
    for _ in range(4):
        cost = rng.random(len(timeline)) * 50
        value, pattern = best_pattern(p, cost, 0)
        audit(p, pattern)
        assert value <= min(float(pattern_vectors(q, dict(p.durations), timeline)[0] @ cost) for q in legacy) + 1e-9
        checks += 1
print(f"PASS exact DP: feasibility matches V11 generator on {len(profiles)} profiles; {checks} optimisations audited and never worse")

# 2. Fixed WB70 (Team Meeting) relaxation: minimal, per person, never below 45 --
p = mk(wb70=True, fixed=120, mn=60, mx=90, e=60, f=480)          # 09:00 shift, meeting 11:00
assert best_pattern(p) is None
q, notes = relax_fixed_wb70(p)
assert q is not None and q.min_inside >= ABS_MIN_INSIDE and q.fixed_wb70 == 120 and notes
audit(q, best_pattern(q)[1])
late = mk(wb70=True, fixed=450)                                     # meeting ends 20 min before shift end
q, reason = relax_fixed_wb70(late)
assert q is None and "20 min before the shift ends" in reason
early = mk(wb70=True, fixed=30)
q, reason = relax_fixed_wb70(early)
assert q is None and "starts 30 min after the shift starts" in reason
fits = mk(wb70=True, fixed=150)
q, notes = relax_fixed_wb70(fits)
assert q == fits and notes == []
print("PASS fixed WB70 relaxation: only when needed, meeting never moves, 45-minute floor, clear reason when impossible")


# 3. Full engine on a small Agent Morning plan --------------------------------
def person(name, code, wb70=False, fixed="", ticket=False):
    return {"Name": name, "Email": name.replace(" ", "").lower() + "@example.com", "ShiftCode": code, "Include": True,
            "WB70": wb70, "Ticket Moderator": ticket, "Fixed WB70 Start": fixed, "WB70 Duration (mins)": ""}


DAY, PU, CODE = "2026-12-10", "Agent", "0730-1630"
d = shift_rule_defaults(DAY, CODE, PU)
rule = {"earliest": d["earliest"].strftime("%H:%M"), "final": d["final"].strftime("%H:%M"),
        "meal_start": d["meal_start"].strftime("%H:%M"), "meal_end": d["meal_end"].strftime("%H:%M"),
        "min_gap": 60, "max_gap": 90, "allow_wb70_second_half": True,
        "durations": {"Short": 15, "Meal": 30, "WB20": 20, "WB70": 70}}
people = [person("A One", "0730-1630"), person("B Two", "0730-1630"), person("C Three", "0800-1700", wb70=True),
          person("D Four", "0900-1800", wb70=True, fixed="11:00")]
plan = compute_breaks(DAY, PU, CODE, people, rule)
assert plan["engine"] == "v12" and len(plan["schedule"]) == 20
assert plan["working_ceiling"] is not None and plan["min_working"] == plan["working_ceiling"], plan["min_working"]
assert [r["Moderator"] for r in plan["relaxations"]] == ["D Four"]
d4 = sorted((b for b in plan["schedule"] if b["Name"] == "D Four"), key=lambda b: b["Start"])
assert any(b["Resource"] == "WB70" and b["Start"].strftime("%H:%M") == "11:00" for b in d4)
gaps = [(b["Start"] - a["Finish"]).total_seconds() / 60 for a, b in zip(d4, d4[1:])]
assert min(gaps) >= ABS_MIN_INSIDE
assert len(plan["break_counts"]) == (plan["shift_end_dt"] - plan["shift_start_dt"]).seconds // 300
legacy_plan = compute_breaks(DAY, PU, CODE, [dict(x, **{"Fixed WB70 Start": ""}) if x["Name"] == "D Four" else x for x in people],
                             dict(rule, engine="v11"))
assert "engine" not in legacy_plan and len(legacy_plan["schedule"]) == 20
try:
    compute_breaks(DAY, PU, CODE, people, dict(rule, min_gap=40))
except ValueError as exc:
    assert "45" in str(exc)
else:
    raise AssertionError("min inside below 45 accepted")
print("PASS V12 plan: proven-best headcount, meeting kept with per-person relaxation, 45-min floor, V11 still selectable")

# 4. Neighbouring shift counts: breaks move to where the neighbour works ---------
roster_rows = [{"date": DAY, "pu": PU, "name": f"Mid {i}", "email": f"mid{i}@example.com", "shift_code": "1500-0000"} for i in range(4)]
roster_rows += [{"date": DAY, "pu": PU, "name": x["Name"], "email": x["Email"], "shift_code": x["ShiftCode"]} for x in people]
ctx = neighbor_context(roster_rows, DAY, PU, CODE, [])
assert len(ctx["intervals"]) == 4 and ctx["summary"][0]["Moderators"] == 4
plain = compute_breaks(DAY, PU, CODE, people[:3], rule)
with_mid = compute_breaks(DAY, PU, CODE, people[:3], rule, neighbor=ctx)
assert with_mid["min_working"] >= plain["min_working"]
saved = [{"date": DAY, "pu": PU, "group": "1500-0000", "generated_at": "2026-12-10T14:00:00",
          "start": f"{DAY}T15:00", "step": 5, "counts": ",".join(["4"] * 108)}]
ctx_planned = neighbor_context(roster_rows, DAY, PU, CODE, saved)
assert "break plan used" in ctx_planned["summary"][0]["Breaks"]
all_mid_on_break = compute_breaks(DAY, PU, CODE, people[:3], rule, neighbor=ctx_planned)
assert all_mid_on_break["min_working"] == plain["min_working"]
print("PASS neighbouring shift: counted as working, saved anonymous break counts subtracted")

# 5. Ticket coverage stays hard -------------------------------------------------
tickets = [person("T One", "0730-1630", ticket=True), person("T Two", "0730-1630", ticket=True), person("X Three", "0730-1630")]
tp = compute_breaks(DAY, PU, CODE, tickets, rule)
for t in range(0, 540, 5):
    now = tp["shift_start_dt"] + timedelta(minutes=t)
    assert sum(b["TicketModerator"] and b["Start"] <= now < b["Finish"] for b in tp["schedule"]) <= 1
print("PASS Ticket coverage: never both Ticket Moderators on break")


# 6. Anonymous break-count storage (fake Google Sheet) ------------------------
class FakeTab:
    def __init__(self): self.rows = []
    def row_values(self, i): return self.rows[i - 1] if len(self.rows) >= i else []
    def update(self, range_name, values): self.rows[0:1] = values
    def append_row(self, row, value_input_option=None): self.rows.append(list(row))


class FakeBook:
    def __init__(self): self.tab = None
    def worksheet(self, title):
        if self.tab is None:
            import gspread_stub
            raise gspread_stub.WorksheetNotFound
        return self.tab
    def add_worksheet(self, title, rows, cols):
        self.tab = FakeTab(); return self.tab
    def values_get(self, rng):
        if self.tab is None:
            raise RuntimeError("Unable to parse range: 'BreakLoad'!A1:H")
        return {"values": self.tab.rows}


import sys, types
stub = types.ModuleType("gspread_stub")
stub.WorksheetNotFound = type("WorksheetNotFound", (Exception,), {})
sys.modules["gspread_stub"] = stub
sys.modules.setdefault("gspread", stub)
book = FakeBook()
roster._spreadsheet = lambda: book
assert roster.load_break_loads() == []
roster.save_break_load({"date": DAY, "pu": PU, "group": "0730-1630", "batch_id": "B1", "generated_at": "2026-12-10T06:00:00",
                        "start": f"{DAY}T07:30", "step": 5, "counts": "0,1,2"})
loaded = roster.load_break_loads()
assert loaded == [{"date": DAY, "pu": PU, "group": "0730-1630", "batch_id": "B1", "generated_at": "2026-12-10T06:00:00",
                   "start": f"{DAY}T07:30", "step": "5", "counts": "0,1,2"}]
assert set(roster.BREAKLOAD_HEADERS) == {"date", "pu", "group", "batch_id", "generated_at", "start", "step", "counts"}
try:
    roster.save_break_load({"counts": "1,x"})
except ValueError:
    pass
else:
    raise AssertionError("non-numeric counts accepted")
print("PASS anonymous break-count storage: only date/PU/group/batch/time/counts, no names or emails")
print("ALL V12 ENGINE TESTS PASSED")
