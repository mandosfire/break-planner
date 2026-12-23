"""V12.5 Activity Export: fill the ByteWorks (BW) activity template with a plan's breaks.

The BW template is NOT a static form. BW generates it per date, with one row per
employee and IDs (Roster ID, Duty ID) that belong to that date. So the TL
uploads the template BW gave for the plan's date, and this module fills only the
"Status & Time" cells of the people in the plan.

The workbook is never re-saved by an Excel library: only those cells (and the
shared-string table they point to) are edited in the raw XML. Every other part
of BW's file is copied byte for byte.

Cell format, taken from a filled template (22 Dec 2026):
    Short break,16:15-16:30;Meal break,19:00-19:30;Individual growth,20:55-21:15
BW rules (from the template itself): an empty cell means "no modification"; a
filled cell replaces the person's existing activities for that shift; times must
lie inside the BW shift period.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from io import BytesIO
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
import posixpath
import re

from roster import normalize_name

MODULE_VERSION = "12.5"

BW_LABELS = {
    "Short": "Short break",
    "Meal": "Meal break",
    "WB20": "Individual growth",
    "WB70": "Individual growth",
}
SHEET_NAME = "Activity"
REQUIRED_HEADERS = ("Employee's Name", "Email", "Shift Date", "Shift", "Shift Period", "Status & Time")
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class ActivityTemplateError(ValueError):
    """The uploaded file cannot be used for this plan."""


def _column_number(ref):
    number = 0
    for char in re.match(r"[A-Z]+", ref).group():
        number = number * 26 + ord(char) - 64
    return number


def _sheet_path(archive):
    book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    rel_id = next((s.get(_REL_ID) for s in book.iter(_MAIN + "sheet") if s.get("name") == SHEET_NAME), None)
    if rel_id is None:
        raise ActivityTemplateError(f"This is not a BW activity template: worksheet '{SHEET_NAME}' is missing.")
    rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    target = next(r.get("Target") for r in rels if r.get("Id") == rel_id)
    return target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)


def _shared_strings(archive):
    root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
    # Skip phonetic runs (rPh); join plain text and rich-text runs.
    return ["".join(t.text or "" for child in si if child.tag != _MAIN + "rPh" for t in child.iter(_MAIN + "t"))
            for si in root.findall(_MAIN + "si")]


def _read_rows(sheet_xml, strings):
    """[{column number: text}] with the row number, for every worksheet row."""
    rows = []
    for row in ElementTree.fromstring(sheet_xml).iter(_MAIN + "row"):
        cells = {}
        for cell in row.findall(_MAIN + "c"):
            value = cell.find(_MAIN + "v")
            if cell.get("t") == "inlineStr":
                text = "".join(t.text or "" for t in cell.iter(_MAIN + "t"))
            elif value is None or value.text is None:
                text = ""
            else:
                text = strings[int(value.text)] if cell.get("t") == "s" else value.text
            cells[_column_number(cell.get("r"))] = text.strip()
        rows.append((int(row.get("r")), cells))
    return rows


def read_template(content):
    """Return (people rows, sheet path, Status & Time column number)."""
    try:
        archive = ZipFile(BytesIO(content))
        names = set(archive.namelist())
    except Exception as exc:
        raise ActivityTemplateError("Please upload the .xlsx activity template downloaded from BW.") from exc
    with archive:
        if not {"xl/workbook.xml", "xl/sharedStrings.xml"} <= names:
            raise ActivityTemplateError("Please upload the .xlsx activity template downloaded from BW.")
        path = _sheet_path(archive)
        rows = _read_rows(archive.read(path), _shared_strings(archive))
    header_row, columns = None, {}
    for number, cells in rows[:20]:
        found = {text: col for col, text in cells.items() if text}
        if all(h in found for h in REQUIRED_HEADERS):
            header_row, columns = number, found
            break
    if header_row is None:
        raise ActivityTemplateError("This is not a BW activity template: the header row ("
                                    + ", ".join(REQUIRED_HEADERS) + ") was not found.")
    people = []
    for number, cells in rows:
        if number > header_row and cells.get(columns["Email"]):
            people.append({
                "row": number, "name": cells.get(columns["Employee's Name"], ""),
                "email": cells[columns["Email"]].lower(), "date": cells.get(columns["Shift Date"], ""),
                "shift": cells.get(columns["Shift"], ""), "period": cells.get(columns["Shift Period"], ""),
                "status": cells.get(columns["Status & Time"], ""),
            })
    return people, path, columns["Status & Time"]


def _period(day, text):
    match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    sh, sm, eh, em = map(int, match.groups())
    midnight = datetime.combine(day, datetime.min.time())
    start, end = midnight + timedelta(hours=sh, minutes=sm), midnight + timedelta(hours=eh, minutes=em)
    return (start, end if end > start else end + timedelta(days=1))


def status_text(breaks):
    """BW cell text for one person's breaks, in time order."""
    return ";".join(f"{BW_LABELS[b['Resource']]},{b['Start']:%H:%M}-{b['Finish']:%H:%M}"
                    for b in sorted(breaks, key=lambda b: b["Start"]))


def _set_cell(sheet_xml, row_number, column, string_index):
    """Point one cell at a shared string; keep its style and everything around it."""
    row_match = re.search(rf'<row\b[^>]*?\br="{row_number}"[^>]*?(?:/>|>.*?</row>)', sheet_xml, flags=re.S)
    row_xml = row_match.group()
    letters = ""
    number = column
    while number:
        number, rem = divmod(number - 1, 26)
        letters = chr(65 + rem) + letters
    ref = f"{letters}{row_number}"
    cell_match = re.search(rf'<c\b([^>]*?\br="{ref}"[^>]*?)(?:/>|>.*?</c>)', row_xml, flags=re.S)
    if cell_match:
        attributes = re.sub(r'\st="[^"]*"', "", cell_match.group(1)).rstrip()
        new = f'<c{attributes} t="s"><v>{string_index}</v></c>'
        new_row = row_xml[:cell_match.start()] + new + row_xml[cell_match.end():]
    else:
        # Excel drops empty cells when it re-saves: insert in column order.
        position = row_xml.rindex("</row>")
        for cell in re.finditer(r'<c\b[^>]*?\br="([A-Z]+)\d+"', row_xml):
            if _column_number(cell.group(1)) > column:
                position = cell.start()
                break
        new_row = row_xml[:position] + f'<c r="{ref}" t="s"><v>{string_index}</v></c>' + row_xml[position:]
    return sheet_xml[:row_match.start()] + new_row + sheet_xml[row_match.end():]


def fill_activity_template(content, payload):
    """Return (xlsx bytes, report).

    report: filled = names written; problems = [{Moderator, Problem}] not
    written; notes = people matched by name because the email differs.
    """
    people, sheet_path, column = read_template(content)
    plan_day = date.fromisoformat(str(payload["date"]))
    day_text = f"{plan_day:%Y.%m.%d}"
    today = [p for p in people if p["date"] == day_text]
    if not today:
        days = sorted({p["date"] for p in people if p["date"]})
        raise ActivityTemplateError(f"This template is for {', '.join(days) or 'no date'}, but the plan is for {day_text}. "
                                    f"Download the {day_text} activity template from BW and upload it here.")
    by_email, by_name = defaultdict(list), defaultdict(list)
    for person in today:
        by_email[person["email"]].append(person)
        by_name[normalize_name(person["name"])].append(person)

    plan = defaultdict(list)
    for b in payload["schedule"]:
        plan[(b["Name"], str(b.get("Email", "") or "").strip().lower())].append(b)

    writes, problems, notes = {}, [], []
    for (name, email), breaks in sorted(plan.items(), key=lambda item: normalize_name(item[0][0])):
        candidates = by_email.get(email, []) if email else []
        if not candidates:
            same_name = by_name.get(normalize_name(name), [])
            if len({p["email"] for p in same_name}) == 1:
                candidates = same_name
                notes.append(f"{name}: matched by name (BW email {same_name[0]['email']}, site email {email or 'missing'})")
        if not candidates:
            problems.append({"Moderator": name, "Problem": f"Not in the BW template for {day_text}"})
            continue
        first, last = min(b["Start"] for b in breaks), max(b["Finish"] for b in breaks)
        fitting = []
        for person in candidates:
            period = _period(plan_day, person["period"])
            if period and person["shift"].casefold() not in ("rest", "no shift") and period[0] <= first and last <= period[1]:
                fitting.append((period[1] - period[0], person))
        if not fitting:
            seen = ", ".join(f"{p['shift']} {p['period']}" if p["shift"] != p["period"] else p["shift"] for p in candidates)
            problems.append({"Moderator": name, "Problem": f"BW shift is '{seen}', but the breaks are {first:%H:%M}–{last:%H:%M}"})
            continue
        person = min(fitting, key=lambda item: item[0])[1]
        if person["row"] in writes:
            problems.append({"Moderator": name, "Problem": "Another moderator in the plan matches the same BW row"})
            continue
        writes[person["row"]] = (name, status_text(breaks))
    if not writes:
        raise ActivityTemplateError("No moderator in this plan could be filled in the BW template: "
                                    + "; ".join(f"{p['Moderator']} — {p['Problem']}" for p in problems[:5]))

    source = ZipFile(BytesIO(content))
    sheet_xml = source.read(sheet_path).decode("utf-8")
    strings_xml = source.read("xl/sharedStrings.xml").decode("utf-8")
    next_index = len(re.findall(r"<si\b", strings_xml))
    added = []
    for row_number, (_, text) in sorted(writes.items()):
        sheet_xml = _set_cell(sheet_xml, row_number, column, next_index + len(added))
        added.append(f"<si><t>{escape(text)}</t></si>")
    strings_xml = strings_xml.replace("</sst>", "".join(added) + "</sst>")
    head_end = strings_xml.index(">", strings_xml.index("<sst")) + 1
    head = re.sub(r'\buniqueCount="\d+"', f'uniqueCount="{next_index + len(added)}"', strings_xml[:head_end])
    strings_xml = head + strings_xml[head_end:]

    output = BytesIO()
    with source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == sheet_path:
                data = sheet_xml.encode("utf-8")
            elif item.filename == "xl/sharedStrings.xml":
                data = strings_xml.encode("utf-8")
            target.writestr(item, data, compress_type=item.compress_type)
    return output.getvalue(), {"filled": [name for name, _ in writes.values()], "problems": problems, "notes": notes}
