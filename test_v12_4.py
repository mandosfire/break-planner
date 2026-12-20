"""V12.4 tests: WB70 inside the Meal window outside HLC; WB70 matrix date-row search.

Run: python test_v12_4.py   (no Streamlit, Google or Plotly needed)
"""
from __future__ import annotations
from dataclasses import replace

from optimizer_v12 import Profile, best_pattern
from planning_core import compute_breaks, shift_rule_defaults
import numpy as np


def person(name, code, wb70=False, fixed=""):
    return {"Name": name, "Email": name.replace(" ", "").lower() + "@example.com", "ShiftCode": code, "Include": True,
            "WB70": wb70, "Ticket Moderator": False, "Fixed WB70 Start": fixed, "WB70 Duration (mins)": ""}


def rules(day, pu, code, mn, mx):
    d = shift_rule_defaults(day, code, pu)
    return d, {"earliest": d["earliest"].strftime("%H:%M"), "final": d["final"].strftime("%H:%M"),
               "meal_start": d["meal_start"].strftime("%H:%M"), "meal_end": d["meal_end"].strftime("%H:%M"),
               "min_gap": mn, "max_gap": mx, "allow_wb70_second_half": d["preset"] in ("Morning", "Night"),
               "durations": {"Short": 15, "Meal": 30, "WB20": 20, "WB70": 70}}


DAY = "2026-12-22"
# 1. Non-HLC: every non-fixed WB70 lies inside the Meal window, in every shift --
for pu in ("Agent", "Oncall", "KU", "AZ"):
    for code in ("0730-1630", "1500-0000", "2330-0800"):
        d, rule = rules(DAY, pu, code, 60, 90)
        people = [person(f"{pu} W{i}", code, wb70=True) for i in range(3)] + [person(f"{pu} N{i}", code) for i in range(3)]
        plan = compute_breaks(DAY, pu, code, people, rule)
        w70 = [b for b in plan["schedule"] if b["Resource"] == "WB70"]
        assert len(w70) == 3 and all(d["meal_start"] <= b["Start"] and b["Finish"] <= d["meal_end"] for b in w70), (pu, code)
        assert plan["wb70_in_meal_window"] == 3 and plan["wb70_meal_window_missed"] == []
print("PASS non-HLC: non-fixed WB70 inside the Meal window (Morning, Mid, Night; Agent, OnCall, KU, AZ)")

# 2. Fixed WB70 (Team Meeting) is never moved into the window -------------------
d, rule = rules(DAY, "AZ", "0730-1630", 60, 90)
plan = compute_breaks(DAY, "AZ", "0730-1630", [person("Fixed One", "0730-1630", wb70=True, fixed="10:00"),
                                                person("Other", "0730-1630")], rule)
fixed_b = next(b for b in plan["schedule"] if b["Resource"] == "WB70")
assert fixed_b["Start"].strftime("%H:%M") == "10:00" and plan["wb70_in_meal_window"] == 0
print("PASS fixed WB70 stays at the meeting time")

# 3. HLC is not restricted ------------------------------------------------------
d, rule = rules(DAY, "HLC", "0730-1630", 45, 105)
plan = compute_breaks(DAY, "HLC", "0730-1630", [person("H One", "0730-1630", wb70=True)], rule)
assert plan["wb70_in_meal_window"] == 0
print("PASS HLC WB70 placement unchanged (no Meal-window rule)")

# 4. "As far as possible": if a person's rules cannot fit it, only they fall back -
d, rule = rules(DAY, "Agent", "0730-1630", 60, 90)
tight = dict(rule, meal_start="12:00", meal_end="12:40")       # 40-min window cannot hold a 70-min WB70
plan = compute_breaks(DAY, "Agent", "0730-1630", [person("Tight W", "0730-1630", wb70=True), person("Plain", "0730-1630")], tight)
assert plan["wb70_meal_window_missed"] == ["Tight W"] and plan["relaxations"] == []
print("PASS fallback: WB70 placed normally and reported when the Meal window cannot hold it")

# 5. DP respects the window exactly --------------------------------------------
p = Profile(540, (("Short", 3), ("Meal", 1), ("WB20", 0), ("WB70", 1)), (("Short", 15), ("Meal", 30), ("WB20", 20), ("WB70", 70)),
            60, 480, 270, 420, 60, 90, None, True, None, None, "strict", (270, 420))
rng = np.random.default_rng(4)
for _ in range(10):
    _, pat = best_pattern(p, rng.random(109) * 50, 0)
    s = pat["Starts"][pat["Order"].index("WB70")]
    assert 270 <= s and s + 70 <= 420
assert best_pattern(replace(p, wb70_window=(270, 300))) is None
print("PASS exact DP keeps WB70 inside the window")

# 6. WB70 matrix: date header row found even if it moves -----------------------
src = open("wb70.py", encoding="utf-8").read()
assert "for candidate in [4] + [r for r in range(1, 11) if r != 4]:" in src
assert "range(date_row + 1, max(matrix, default=date_row + 1) + 1)" in src
print("PASS WB70 matrix reader searches rows 1-10 for the date row")
print("ALL V12.4 TESTS PASSED")
