"""V12.2 tests: HLC overlap rule retired; no crowding on break when a neighbouring shift is on.

Run: python test_v12_2.py   (no Streamlit, Google or Plotly needed)
"""
from __future__ import annotations

from planning_core import compute_breaks, neighbor_context, shift_rule_defaults

core = open("planning_core.py", encoding="utf-8").read()
app = open("app.py", encoding="utf-8").read()
assert "overlap violation" not in core
assert "first_pref=None, last_pref=None" in core
assert "first_overlap = None" in core and "last_overlap = None" in core
assert "overlap_preference_missed\"):" not in app and "HLC overlap preference" not in app
print("PASS HLC 15:00–16:30 overlap rule removed from both engines and the UI")

DAY, PU, CODE = "2026-12-10", "HLC", "0730-1630"
d = shift_rule_defaults(DAY, CODE, PU)
rule = {"earliest": d["earliest"].strftime("%H:%M"), "final": d["final"].strftime("%H:%M"),
        "meal_start": d["meal_start"].strftime("%H:%M"), "meal_end": d["meal_end"].strftime("%H:%M"),
        "min_gap": 60, "max_gap": 90, "allow_wb70_second_half": True,
        "durations": {"Short": 15, "Meal": 30, "WB20": 20, "WB70": 70}}
people = [{"Name": f"M{i}", "Email": f"m{i}@example.com", "ShiftCode": CODE, "Include": True, "WB70": False,
           "Ticket Moderator": False, "Fixed WB70 Start": "", "WB70 Duration (mins)": ""} for i in range(8)]
rows = [{"date": DAY, "pu": PU, "name": f"Mid {i}", "email": f"mid{i}@example.com", "shift_code": "1500-0000"} for i in range(20)]
rows += [{"date": DAY, "pu": PU, "name": p["Name"], "email": p["Email"], "shift_code": CODE} for p in people]

# 20 Mid moderators arrive at 15:00. Counting them is still right for the worst
# moment, but the plan must NOT pile the Morning breaks into 15:00–15:30.
plan = compute_breaks(DAY, PU, CODE, people, rule, neighbor=neighbor_context(rows, DAY, PU, CODE, []))
assert plan["min_working"] == plan["working_ceiling"], (plan["min_working"], plan["working_ceiling"])
# Before 15:00 only these 8 work, so the worst moment already implies
# (8 - min_working) on break at some point; anything above that is crowding.
assert plan["peak_concurrent"] == len(people) - plan["min_working"], (plan["peak_concurrent"], plan["min_working"])
alone = compute_breaks(DAY, PU, CODE, people, rule)
assert plan["min_working"] >= alone["min_working"]
assert plan["peak_concurrent"] <= alone["peak_concurrent"]
print(f"PASS no crowding: worst moment {plan['min_working']} (proven best), at most {plan['peak_concurrent']} on break at once")
print("ALL V12.2 TESTS PASSED")
