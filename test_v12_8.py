"""V12.8 tests: fixed display names (roster.NAME_RULES). Run: python test_v12_8.py"""
from __future__ import annotations
import ast
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

import activity_export as ax
import roster
import wb70
from exclusions import is_excluded_moderator
from planning_guards import unmatched_wb70_for_plan
from test_v12_5 import template

RULES = [("Volkan Bölük", "Gökçe Bölük"), ("Şeyma Gül Şen", "Kenan Şen")]
assert list(roster.NAME_RULES.items()) == RULES
for old, new in RULES:
    for text in (old, old.upper(), old.lower(), f"  {old.replace(' ', chr(160))} ", new):
        assert roster.display_name(text) == new, text
    assert roster.normalize_name(old) == roster.normalize_name(new)
for other in ("Şeyma Tezcan", "Elif Şen", "Volkan Test", "Gül Şen", "", None):
    assert roster.display_name(other) == (other or "")
print("PASS both names, any case/spacing; similar names untouched")


class Book:
    """Google Sheets stand-in holding one active version."""
    def __init__(self, control, versions, headers, record):
        self.head = [control, versions, headers]
        self.row = ["s1"] + [record.get(h, "") for h in headers[1:]]

    def values_batch_get(self, _):
        version = dict(snapshot_id="s1", start_row=2, end_row=2, record_count=1)
        rows = [[["s1"]], [[version.get(h, "") for h in self.head[1]]], []]
        return {"valueRanges": [{"values": [h] + r} for h, r in zip(self.head, rows)]}

    def values_get(self, _):
        return {"values": [self.row]}


old, new = RULES[1]
wb70._spreadsheet = lambda: Book(wb70.WB70_CONTROL_HEADERS, wb70.WB70_VERSION_HEADERS, wb70.WB70_HEADERS,
                                 dict(date="2026-12-24", pu="Oncall", shift="Mid", name=old, fixed_start="19:00"))
roster._spreadsheet = lambda: Book(roster.CONTROL_HEADERS, roster.VERSIONS_HEADERS, roster.ROSTER_HEADERS,
                                   dict(date="2026-12-24", pu="Oncall", name=old, email="person@x.com", shift_code="1500-0000"))
people, plan = roster.load_roster()[0], wb70.load_wb70_plan()[0]
assert (people[0]["name"], people[0]["email"]) == (new, "person@x.com") and plan[0]["name"] == new
for stored in (old, new):                   # WB70 file and roster may each use either name
    entries = [dict(plan[0], name=stored)]
    for person in (old, new):
        assert wb70.match_wb70(entries, "2026-12-24", "Oncall", "Mid", person)["fixed_start"] == "19:00"
        assert unmatched_wb70_for_plan(entries, "2026-12-24", "Oncall", "1500-0000", [person]) == []
print("PASS already published roster/WB70 versions; WB70 matches under either name; email unchanged")

tree = ast.parse(Path(__file__).with_name("app.py").read_text(encoding="utf-8"))
wanted = {"validate_manual_plan_moderator", "apply_draft_subset"}
scope = dict(vars(roster), pd=pd, uuid=uuid, re=re, is_excluded_moderator=is_excluded_moderator,
             EMAIL_PATTERN=re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+"))
exec(compile(ast.Module([n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted], []), "app.py", "exec"), scope)
added = scope["validate_manual_plan_moderator"](old, "person@x.com", "1500-0000", [], [], ["1500-0000"])
assert (added["name"], added["email"]) == (new, "person@x.com")
try:
    scope["validate_manual_plan_moderator"](old, "other@x.com", "1500-0000", [{"name": new, "email": "person@x.com"}], [], ["1500-0000"])
    raise SystemExit("same person accepted twice")
except ValueError:
    pass
edited = scope["apply_draft_subset"]([], [], pd.DataFrame([dict(people[0], name=old)]))
assert (edited[0]["name"], edited[0]["email"]) == (new, "person@x.com")
print("PASS manual add and roster editor; same person cannot be added twice")

start = datetime(2026, 12, 23, 17)
schedule = [{"Name": new, "Email": "person@x.com", "Resource": "Short", "Start": start, "Finish": start + timedelta(minutes=15)}]
source = template([(old, "person@x.com", "MID 11", "13:00-00:00")])
result, report = ax.fill_activity_template(source, {"date": "2026-12-23", "pu": "HLC", "schedule": schedule})
row = ax.read_template(result)[0][0]
assert (row["name"], row["email"], bool(row["status"])) == (old, "person@x.com", True)
assert report["filled"] == [new] and not report["problems"]
print("PASS BW export matches by email and keeps BW's own name column")
print("ALL V12.8 TESTS PASSED")
