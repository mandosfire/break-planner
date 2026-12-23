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


def template(people, day="2026.12.23", drop_empty=False):
    """BW-like workbook: header on row 5, people from row 6, columns B-L, shared strings with rich text."""
    strings = ["<si><r><t>Time </t></r><r><t>zone</t></r></si>"]

    def cell(ref, text):
        strings.append(f"<si><t>{text.replace('&', '&amp;')}</t></si>")
        return f'<c r="{ref}" s="14" t="s"><v>{len(strings) - 1}</v></c>'
    rows = ['<row r="1"></row>', '<row r="4"><c r="B4" t="s"><v>0</v></c></row>',
            '<row r="5">' + "".join(cell(f"{chr(66 + i)}5", h) for i, h in enumerate(HEADERS)) + "</row>"]
    for n, (name, email, shift, period, *status) in enumerate(people, 6):
        values = [name, email, "1", "Ankara", "DEP", f"70{n}", f"80{n}", day, shift, period, status[0] if status else ""]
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
    assert status["rest@x.com"] == "" and "mid@x.com" in status
    if not drop_empty:
        assert status["mid@x.com"] == "Drills,14:00-14:30"      # people not written keep their cell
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

app, exports = Path("app.py").read_text(encoding="utf-8"), Path("exports.py").read_text(encoding="utf-8")
assert "generate_wfm" not in app + exports and "WFM planned shift record" not in app
assert 'st.download_button("Activity Export"' in app
print("PASS WFM export removed; Activity Export button present")
print("ALL V12.5 TESTS PASSED")
