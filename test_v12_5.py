"""V12.5 tests: BW Activity Export (synthetic template, no real employee data); WFM export removed.

Run: python test_v12_5.py   (no Streamlit, Google or Plotly needed)
"""
from __future__ import annotations
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import activity_export as ax

HEADERS = ["Employee's Name", "Email", "Tenant Id", "Region", "Department", "Roster ID", "Duty ID",
           "Shift Date", "Shift", "Shift Period", "Status & Time"]


def template(people, day="2026.12.23", drop_empty=False, department="DEP"):
    """BW-like workbook: header on row 5, people from row 6, columns B-L, shared strings with rich text."""
    strings = ["<si><r><t>Time </t></r><r><t>zone</t></r></si>"]

    def cell(ref, text):
        strings.append(f"<si><t>{text.replace('&', '&amp;')}</t></si>")
        return f'<c r="{ref}" s="14" t="s"><v>{len(strings) - 1}</v></c>'
    rows = ['<row r="1"></row>', '<row r="4"><c r="B4" t="s"><v>0</v></c></row>',
            '<row r="5">' + "".join(cell(f"{chr(66 + i)}5", h) for i, h in enumerate(HEADERS)) + "</row>"]
    for n, (name, email, shift, period, *status) in enumerate(people, 6):
        values = [name, email, "1", "Ankara", department, f"70{n}", f"80{n}", day, shift, period, status[0] if status else ""]
        xml = "".join(cell(f"{chr(66 + i)}{n}", v) for i, v in enumerate(values) if not (drop_empty and i == 10))
        rows.append(f'<row r="{n}" spans="2:12">{xml}{"<c r=%sM%d%s s=%s1%s/>" % (chr(34), n, chr(34), chr(34), chr(34)) if drop_empty else ""}</row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="{rel}"><sheets><sheet name="Activity" sheetId="7" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="{rel}/worksheet"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", f'<sst {ns} count="9" uniqueCount="{len(strings)}">{"".join(strings)}</sst>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet {ns}><sheetData>{"".join(rows)}</sheetData></worksheet>')
        z.writestr("xl/woinfos.xml", "<keep/>")
    return out.getvalue()


def breaks(name, email, *items, day="2026-12-23"):
    base = datetime.fromisoformat(day)
    return [{"Name": name, "Email": email, "Resource": kind, "Start": base + timedelta(minutes=start),
             "Finish": base + timedelta(minutes=start + length)} for kind, start, length in items]


NIGHT = [("Meal", 24 * 60 + 185, 30), ("Short", 24 * 60 + 30, 15), ("WB70", 24 * 60 + 300, 70)]
people = [("Çağrı Işık", "cagri@x.com", "Night 11", "23:30-10:00"), ("Rest Person", "rest@x.com", "Rest", "00:00-23:59"),
          ("Mid Person", "mid@x.com", "MID 11", "13:00-00:00", "Drills,14:00-14:30"), ("Other Mail", "bw.mail@x.com", "Night 11", "23:30-10:00")]
plan = {"date": "2026-12-23", "schedule": breaks("Çağrı Işık", "CAGRI@x.com", *NIGHT) + breaks("Rest Person", "rest@x.com", *NIGHT)
        + breaks("Mid Person", "mid@x.com", *NIGHT) + breaks("OTHER MAIL", "site.mail@x.com", *NIGHT) + breaks("Nobody", "no@x.com", *NIGHT)}

for drop_empty in (False, True):                      # as BW generates it / as Excel re-saves it
    source = template(people, drop_empty=drop_empty)
    result, report = ax.fill_activity_template(source, plan)
    status = {p["email"]: p["status"] for p in ax.read_template(result)[0]}
    # exact BW text, chronological, WB70 = Individual growth, after-midnight clock times
    expected = "Short break,00:30-00:45;Meal break,03:05-03:35;Individual growth,05:00-06:10"
    assert status["cagri@x.com"] == expected == status["bw.mail@x.com"], status
    # V12.7: only written people are in the file, rows renumbered from 6 without gaps
    assert set(status) == {"cagri@x.com", "bw.mail@x.com"}
    assert [p["row"] for p in ax.read_template(result)[0]] == [6, 7]
    assert [p["roster_id"] for p in ax.read_template(result)[0]] == ["706", "709"]
    assert sorted(report["filled"]) == ["OTHER MAIL", "Çağrı Işık"] and len(report["notes"]) == 1
    assert {p["Moderator"] for p in report["problems"]} == {"Rest Person", "Mid Person", "Nobody"}
    before, after = ZipFile(BytesIO(source)), ZipFile(BytesIO(result))
    assert before.namelist() == after.namelist()
    assert [n for n in before.namelist() if before.read(n) != after.read(n)] == ["xl/sharedStrings.xml", "xl/worksheets/sheet1.xml"]
print("PASS BW cell format, name fallback, Rest / wrong shift / missing people reported, other parts byte-identical")

for bad, words in ((template(people, day="2026.12.22"), "2026.12.22"), (b"not a workbook", "downloaded from BW")):
    try:
        ax.fill_activity_template(bad, plan)
    except ax.ActivityTemplateError as exc:
        assert words in str(exc)
    else:
        raise AssertionError("unusable template accepted")
print("PASS template of another date and non-template files rejected with a clear message")

# V12.6: weekly file, shared storage --------------------------------------------
import base64, sys, types
import roster

week = template(people[:1] + [("Çağrı Işık", "cagri@x.com", "Night 11", "23:30-10:00")])
z = ZipFile(BytesIO(week)); two_days = BytesIO()
with ZipFile(two_days, "w", ZIP_DEFLATED) as w:      # second row becomes 24 Dec
    for i in z.infolist():
        data = z.read(i.filename)
        if i.filename == "xl/sharedStrings.xml":
            head, _, tail = data.decode().rpartition("2026.12.23"); data = (head + "2026.12.24" + tail).encode()
        w.writestr(i, data)
week = two_days.getvalue()
assert ax.template_summary(week) == (1, ["2026-12-23", "2026-12-24"])
result, _ = ax.fill_activity_template(week, {"date": "2026-12-23", "schedule": breaks("Çağrı Işık", "cagri@x.com", *NIGHT)})
assert [(p["date"], bool(p["status"])) for p in ax.read_template(result)[0]] == [("2026.12.23", True)]


class Tab:
    def __init__(self): self.rows = []
    def row_values(self, i): return self.rows[i - 1] if len(self.rows) >= i else []
    def update(self, range_name, values): self.rows[0:1] = values
    def append_rows(self, rows, value_input_option=None):
        assert value_input_option == "RAW" and all(len(c) <= 50000 for r in rows for c in r); self.rows += [list(r) for r in rows]
    def delete_rows(self, n): del self.rows[n - 1]


class Book:
    tab = None
    def worksheet(self, title):
        if self.tab is None: raise sys.modules["gspread"].WorksheetNotFound
        return self.tab
    def add_worksheet(self, title, rows, cols): self.tab = Tab(); return self.tab
    def values_get(self, rng):
        if self.tab is None: raise RuntimeError("Unable to parse range: 'BWTemplate'!A1:G")
        return {"values": [list(r) for r in self.tab.rows]}


stub = types.ModuleType("gspread"); stub.WorksheetNotFound = type("WorksheetNotFound", (Exception,), {}); sys.modules["gspread"] = stub
book = Book(); roster._spreadsheet = lambda: book
assert roster.load_bw_templates() == []
big = bytes(range(256)) * 700                                   # needs several cells
roster.save_bw_template("old.xlsx", big, ["2026-12-14", "2026-12-20"], "2026-12-14T09:00:00")
roster.save_bw_template("hlc.xlsx", week, ["2026-12-21", "2026-12-27"], "2026-12-21T09:00:00")
assert [t["file_name"] for t in roster.load_bw_templates()] == ["hlc.xlsx", "old.xlsx"]
assert roster.load_bw_templates()[1]["content"] == big
roster.save_bw_template("all.xlsx", big, ["2026-12-21", "2026-12-27"], "2026-12-23T10:00:00")
assert [t["file_name"] for t in roster.load_bw_templates()] == ["all.xlsx", "hlc.xlsx"]      # expired removed, overlap kept
book.tab.rows.pop()                                                # a partly written file is ignored
assert [t["file_name"] for t in roster.load_bw_templates()] == ["hlc.xlsx"]
print("PASS weekly template: only the plan's date is filled; shared storage is lossless, expired files removed")

# V12.7: RM/OnCall placeholder -> Live Oncall, several PUs in one file ------------
DAY_BREAKS = [("Short", 17 * 60, 15), ("Meal", 19 * 60, 30)]
one = {"date": "2026-12-23", "pu": "Oncall", "schedule": breaks("Rm Person", "rm@x.com", *DAY_BREAKS)}
two = {"date": "2026-12-23", "pu": "HLC", "schedule": breaks("Hlc Person", "hlc@x.com", *DAY_BREAKS)}
staff = [("Rm Person", "rm@x.com", "MID 11", "13:00-00:00"), ("Hlc Person", "hlc@x.com", "MID 11", "13:00-00:00")]
rm_file = template(staff, department="LM-LIVE-TR-TR-AGENT-RM")
row = ax.read_template(ax.fill_activity_template(rm_file, one)[0])[0]
assert [(p["shift"], p["period"], p["duty"], p["roster_id"]) for p in row] == [("LIVE Oncall/RM MID", "15:00-00:00", "7630762387959808530", "706")]
row = ax.read_template(ax.fill_activity_template(rm_file, one, keep_placeholder={"Rm Person"})[0])[0]
assert [(p["shift"], p["duty"]) for p in row] == [("MID 11", "806")]
result, report = ax.fill_activity_template(template(staff, department="CNX-AGENT-HLC"), [one, two])
assert [(p["name"], p["shift"]) for p in ax.read_template(result)[0]] == [("Rm Person", "MID 11"), ("Hlc Person", "MID 11")] and not report["oncall"]
_, report = ax.fill_activity_template(rm_file, two)            # RM department, but planned in another PU
assert report["oncall"] == [] and report["filled"] == ["Hlc Person"]
_, report = ax.fill_activity_template(rm_file, [one, dict(two, schedule=one["schedule"])])
assert len(report["filled"]) == 1 and "twice" in report["problems"][0]["Problem"]
assert ax.export_file_name("2026.12.21-2027.01.03_activity_template_77.xlsx", "2026-12-24") == "2026.12.24-2026.12.24_activity_template_77.xlsx"
assert ax.export_file_name("2026.12.21-2027.01.03_activity_template_77 (1).xlsx", "2026-12-24", "AZ", "Mid") == "2026.12.24-2026.12.24_activity_template_77_AZ_Mid.xlsx"
print("PASS Live Oncall shift for RM/OnCall people in the Oncall PU only; several PUs in one file; one-day file name")

app, exports = Path("app.py").read_text(encoding="utf-8"), Path("exports.py").read_text(encoding="utf-8")
assert "generate_wfm" not in app + exports and "WFM planned shift record" not in app
assert 'st.download_button("Activity Export"' in app
assert "activity_plans" not in app and "PUs in this file" not in app             # V12.10: only the plan on screen
assert "lark" not in (app + exports).lower() and "clipboard" not in app      # V12.9
print("PASS WFM and Lark Base exports removed; Activity Export button present")
print("ALL V12.5 TESTS PASSED")
