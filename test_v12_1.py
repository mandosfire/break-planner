"""V12.1 tests: renamed AZ worksheet, HLC defaults equal other PUs, timetable row separators.

Run: python test_v12_1.py   (no Streamlit, Google or Plotly rendering needed)
"""
from __future__ import annotations
import sys
import types

import roster
from planning_core import shift_rule_defaults

# 1. Renamed AZ worksheet (old name still accepted) -------------------------
assert roster.PU_SHEETS["LIVE-AZ-ROW-AGENT-HLC"] == "AZ"
assert "LIVE-OTHERLANG-ROW-AGENT-HLC" not in roster.PU_SHEETS
paths_new = {"LIVE-AZ-ROW-AGENT-HLC": "x"}
paths_old = {"LIVE-OTHERLANG-ROW-AGENT-HLC": "x"}
paths_spaced = {" live-az-row-agent-hlc ": "x"}
assert roster._match_sheet("LIVE-AZ-ROW-AGENT-HLC", paths_new) == "LIVE-AZ-ROW-AGENT-HLC"
assert roster._match_sheet("LIVE-AZ-ROW-AGENT-HLC", paths_old) == "LIVE-OTHERLANG-ROW-AGENT-HLC"
assert roster._match_sheet("LIVE-AZ-ROW-AGENT-HLC", paths_spaced) == " live-az-row-agent-hlc "
assert roster._match_sheet("LIVE-AZ-ROW-AGENT-HLC", {"Other": "x"}) is None
assert roster.PUS == ["Agent", "Oncall", "HLC", "KU", "AZ"]
print("PASS AZ worksheet: new name LIVE-AZ-ROW-AGENT-HLC, old name still accepted")

# 2. HLC uses the same default break windows as every other PU ---------------
for code in ("0730-1630", "0800-1700", "0900-1800", "1500-0000", "2330-0800"):
    hlc = shift_rule_defaults("2026-12-15", code, "HLC")
    for pu in ("Agent", "Oncall", "KU", "AZ"):
        other = shift_rule_defaults("2026-12-15", code, pu)
        assert {k: hlc[k] for k in ("earliest", "final", "meal_start", "meal_end")} == \
               {k: other[k] for k in ("earliest", "final", "meal_start", "meal_end")}, (code, pu)
m = shift_rule_defaults("2026-12-15", "0730-1630", "HLC")
assert (m["earliest"].strftime("%H:%M"), m["final"].strftime("%H:%M")) == ("08:30", "15:30")
n = shift_rule_defaults("2026-12-15", "2330-0800", "HLC")
assert (n["earliest"].strftime("%H:%M"), n["final"].strftime("%H:%M")) == ("00:30", "07:00")
app = open("app.py", encoding="utf-8").read()
from planning_core import HLC_INSIDE, OTHER_INSIDE
assert HLC_INSIDE == (45, 105) and OTHER_INSIDE == (60, 90)   # V12.3: HLC inside time back to 45–105
assert 'HLC_INSIDE[0] if pu == "HLC" and defaults["preset"] != "Custom" else 60' in app
assert 'HLC_INSIDE[1] if pu == "HLC" and defaults["preset"] != "Custom" else 90' in app
print("PASS HLC defaults: same windows as other PUs (08:30–15:30 / 16:00–23:00 / 00:30–07:00), inside 45–105")

# 3. Timetable row separators (checked on a recording figure) ----------------
if "plotly" not in sys.modules:
    try:
        import plotly.express  # noqa: F401
    except ImportError:          # offline: only the import is stubbed, nothing is rendered
        plotly = types.ModuleType("plotly")
        plotly.express = types.ModuleType("plotly.express")
        plotly.graph_objects = types.ModuleType("plotly.graph_objects")
        sys.modules.update({"plotly": plotly, "plotly.express": plotly.express,
                            "plotly.graph_objects": plotly.graph_objects})
import exports


class Line:
    def __init__(self, color): self.color = color


class Shape:
    def __init__(self, **kw):
        self.__dict__.update(kw)
        self.line = Line(kw["line"]["color"])


class RecordingFigure:
    def __init__(self):
        self.layout = types.SimpleNamespace(shapes=[], annotations=[])
    def add_shape(self, **kw):
        self.layout.shapes.append(Shape(**kw))
    def update_layout(self, **kw):
        pass
    def update_traces(self, **kw):
        pass


fig = RecordingFigure()
exports.add_row_separators(fig, 29, 300)
shapes = fig.layout.shapes
assert len(shapes) == 30                                   # one line above, between and below 29 rows
assert [s.y0 for s in shapes] == [b - 0.5 for b in range(30)] and all(s.y0 == s.y1 for s in shapes)
assert all(s.xref == "paper" and s.x1 == 1 and s.x0 < 0 for s in shapes)   # starts inside the name column
assert abs(shapes[0].x0 * (exports.EXPORT_WIDTH - 300 - exports.EXPORT_RIGHT_MARGIN) + (300 - 8)) < 1e-6
exports._apply_dark_plotly_theme(fig)
assert all(s.line.color == exports.ROW_SEPARATOR_DARK for s in shapes)
src = open("exports.py", encoding="utf-8").read()
assert "add_row_separators(fig, num_moderators, name_gutter)" in src
print("PASS timetable: full-width separator line between every moderator row (light + dark)")
print("ALL V12.1 TESTS PASSED")
