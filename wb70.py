"""Weekly WB70 workbook importer and durable versioned Google Sheets storage.

The workbook is a matrix: one day per three columns (shift label, moderator,
optional fixed WB70 start or optional duration such as '50 dk').
Only uploaded WB70 assignments, not generated break schedules, are persisted.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from io import BytesIO
from zipfile import ZipFile
import re
import uuid

from zoneinfo import ZoneInfo
from roster import (
    FLOOR_DATE, _excel_shared_strings, _excel_sheet_paths, _excel_rows,
    _spreadsheet, _worksheet, _read_active_snapshot, display_name, normalize_name, read_excel_date,
)

WB70_PUS = ('HLC', 'Agent', 'AZ', 'Oncall', 'KU')
SHEET_PUS = ('Oncall', 'AZ', 'Agent', 'HLC', 'KU')
WB70_HEADERS = ['snapshot_id', 'date', 'pu', 'shift', 'name', 'fixed_start', 'duration']
WB70_VERSION_HEADERS = ['snapshot_id', 'start_row', 'end_row', 'created_at', 'uploaded_by', 'record_count']
WB70_CONTROL_HEADERS = ['active_snapshot_id', 'changed_at', 'changed_by']


def _colnum(value):
    number = 0
    for char in value:
        number = number * 26 + ord(char) - ord('A') + 1
    return number


def _colname(number):
    out = ''
    while number:
        number, rem = divmod(number - 1, 26)
        out = chr(ord('A') + rem) + out
    return out


def _time_or_duration(raw):
    value = str(raw or '').strip().replace(',', '.')
    if not value:
        return '', ''
    dur = re.fullmatch(r'(\d{1,3})\s*(?:dk|dakika|mins?|minutes?)\.?', value, re.I)
    if dur:
        minutes = int(dur.group(1))
        if minutes < 5 or minutes % 5:
            raise ValueError(f'WB70 duration {value} must be a positive multiple of five minutes.')
        return '', str(minutes)
    hhmm = re.fullmatch(r'(\d{1,2}):(\d{2})', value) or (re.fullmatch(r'([1-9]\d?)\.(\d{2})', value) if '.' in value else None)
    if hhmm:
        hh, mm = map(int, hhmm.groups())
        if hh > 23 or mm > 59 or mm % 5:
            raise ValueError(f'WB70 fixed start {value} must be on a five-minute clock boundary.')
        return f'{hh:02d}:{mm:02d}', ''
    try:
        number = float(value)
    except ValueError:
        raise ValueError(f'Unrecognized WB70 time or duration: {raw!r}. Use HH:MM or "50 dk".')
    if not 0 <= number < 1:
        raise ValueError(f'Excel WB70 start time must be a fraction of a day: {value!r}.')
    mins = round(number * 24 * 60)
    if mins % 5:
        raise ValueError(f'WB70 start time {raw!r} does not fall on a five-minute boundary.')
    return f'{mins // 60:02d}:{mins % 60:02d}', ''


def _parse_assignment_table(archive, paths, strings):
    """Read the newer WB70 export: 'Tüm Atamalar' / per-PU 'Atamalar'.

    The new workbook has its dates in row 1, not the legacy row 4, and
    its individual-PU files have generic 'Yatay Plan' sheet names. The
    structured assignment table includes the full year and exact shift.
    """
    sheet_name = 'Tüm Atamalar' if 'Tüm Atamalar' in paths else 'Atamalar'
    matrix = _excel_rows(archive, paths[sheet_name], strings)
    header = matrix.get(1, {})
    required = {'A': 'Moderatör', 'C': 'PU', 'D': 'WB Vardiya Tarihi', 'E': 'Vardiya', 'G': 'Başlangıç'}
    for column, expected in required.items():
        if str(header.get(column, '')).strip() != expected:
            raise ValueError(f"Unexpected {sheet_name} header in column {column}; expected {expected!r}.")

    entries = []
    dates = set()
    pus = set()
    for row_num in range(2, max(matrix, default=1) + 1):
        cells = matrix.get(row_num, {})
        name = display_name(cells.get('A', ''))
        if not name:
            continue
        pu = str(cells.get('C', '') or '').strip()
        if pu == 'OnCall':
            pu = 'Oncall'
        if pu not in WB70_PUS:
            raise ValueError(f"{sheet_name} row {row_num}: unrecognized PU {pu!r} for {name}.")
        day = read_excel_date(cells.get('D'))
        if not day or day < FLOOR_DATE:
            raise ValueError(f"{sheet_name} row {row_num}: invalid shift date for {name}.")
        shift = str(cells.get('E', '') or '').strip().capitalize()
        if shift not in ('Morning', 'Mid', 'Night'):
            raise ValueError(f"{sheet_name} row {row_num}: invalid shift {shift!r} for {name}.")
        try:
            fixed, _ = _time_or_duration(cells.get('G', ''))
        except ValueError as exc:
            raise ValueError(f"{sheet_name} row {row_num} {name}: {exc}") from exc
        raw_duration = str(cells.get('J', '') or '').strip()
        duration = ''
        if raw_duration:
            try:
                minutes = int(float(raw_duration.replace(',', '.')))
            except ValueError as exc:
                raise ValueError(f"{sheet_name} row {row_num}: WB70 duration must be a number: {raw_duration!r}.") from exc
            if minutes < 5 or minutes % 5 or minutes > 150:
                raise ValueError(f"{sheet_name} row {row_num}: invalid WB70 duration {minutes} for {name}.")
            if minutes != 70:
                duration = str(minutes)
        dates.add(day)
        pus.add(pu)
        entries.append({'date': day.isoformat(), 'pu': pu, 'shift': shift,
                        'name': name, 'fixed_start': fixed, 'duration': duration})
    if not entries:
        raise ValueError(f'No WB70 assignments found in {sheet_name}.')

    # Full weekly upload: include every date in the Monday–Sunday week even
    # when a PU has no assignments that day, so publishing clears old entries.
    earliest, latest = min(dates), max(dates)
    week_start = earliest - timedelta(days=earliest.weekday())
    week_end = latest + timedelta(days=6 - latest.weekday())
    coverage = set()
    day = week_start
    while day <= week_end:
        for pu in pus:
            coverage.add((day.isoformat(), pu))
        day += timedelta(days=1)
    report = [{'PU': pu,
               'Days': len({day for day, covered_pu in coverage if covered_pu == pu}),
               'WB70 entries': sum(e['pu'] == pu for e in entries)}
              for pu in WB70_PUS if pu in pus]
    return entries, coverage, report


def parse_wb70_workbook(content):
    """Return (entries, date/PU coverage, report) from uploaded Excel workbook."""
    try:
        archive = ZipFile(BytesIO(content))
    except Exception as exc:
        raise ValueError('Please upload a valid Excel .xlsx WB70 workbook.') from exc
    entries = []
    coverage = set()
    report = []
    with archive:
        strings = _excel_shared_strings(archive)
        paths = _excel_sheet_paths(archive)
        if 'Tüm Atamalar' in paths or 'Atamalar' in paths:
            entries, coverage, report = _parse_assignment_table(archive, paths, strings)
        else:
            known = [p for p in SHEET_PUS if p in paths]
            if not known:
                raise ValueError('No WB70 worksheets found (expected HLC, Agent, AZ, Oncall or KU).')
            for pu in known:
                matrix = _excel_rows(archive, paths[pu], strings)
                # V12.4: the date header row is usually row 4, but find it in
                # rows 1-10 so an added/removed title row does not break uploads.
                dates, date_row = [], 4
                for candidate in [4] + [r for r in range(1, 11) if r != 4]:
                    found = []
                    for col, value in matrix.get(candidate, {}).items():
                        day = read_excel_date(value)
                        if day and day >= FLOOR_DATE:
                            found.append((_colnum(col), day.isoformat()))
                    if found:
                        dates, date_row = found, candidate
                        break
                if not dates:
                    report.append({'PU':pu,'Days':0,'WB70 entries':0})
                    continue
                before = len(entries)
                for col, day in dates:
                    coverage.add((day, pu))
                    date_col, name_col, value_col = _colname(col), _colname(col+1), _colname(col+2)
                    section = ''
                    for line in range(date_row + 1, max(matrix, default=date_row + 1) + 1):
                        cells = matrix.get(line, {})
                        shift = str(cells.get(date_col, '')).strip().casefold()
                        if shift in ('morning', 'mid', 'night'):
                            section = shift.capitalize()
                        name = display_name(cells.get(name_col, ''))
                        if not name:
                            continue
                        if not section:
                            raise ValueError(f'{pu} {day}: moderator {name} is outside a Morning/Mid/Night section.')
                        try:
                            fixed, duration = _time_or_duration(cells.get(value_col, ''))
                        except ValueError as exc:
                            raise ValueError(f'{pu} {day} {name}: {exc}') from exc
                        entries.append({'date':day,'pu':pu,'shift':section,'name':name,'fixed_start':fixed,'duration':duration})
                report.append({'PU':pu,'Days':len(dates),'WB70 entries':len(entries)-before})
    seen = set()
    for e in entries:
        key = (e['date'], e['pu'], e['shift'], normalize_name(e['name']))
        if key in seen:
            raise ValueError(f"Duplicate WB70 entry for {e['name']} on {e['date']} in {e['pu']} {e['shift']}.")
        seen.add(key)
    if not coverage:
        raise ValueError('No WB70 dates on or after 4 November 2026 were found in row 4.')
    return entries, coverage, report


def _active(book):
    control = _worksheet(book, 'WB70Control', WB70_CONTROL_HEADERS)
    row = control.row_values(2)
    return str(row[0]).strip() if row else ''


def _versions(book):
    return _worksheet(book, 'WB70Versions', WB70_VERSION_HEADERS).get_all_records()


def load_wb70_plan():
    """Read active weekly WB70 assignment snapshot using two API reads."""
    return _read_active_snapshot(
        _spreadsheet(), 'WB70Control', WB70_CONTROL_HEADERS,
        'WB70Versions', WB70_VERSION_HEADERS, 'WB70Plan', WB70_HEADERS,
    )


def publish_wb70_plan(uploaded_entries, coverage, uploader, expected_snapshot=None):
    if not str(uploader).strip():
        raise ValueError('Enter WFM/admin name or initials before publishing.')
    coverage = set(coverage)
    if not coverage:
        raise ValueError('No WB70 dates were found.')
    for item in uploaded_entries:
        if item.get('pu') not in WB70_PUS or (item.get('date'), item.get('pu')) not in coverage:
            raise ValueError('WB70 file contains an invalid PU or coverage date.')
    book = _spreadsheet()
    previous = _active(book)
    if expected_snapshot is not None and previous != expected_snapshot:
        raise RuntimeError('WB70 assignments were updated by another user. Refresh before publishing.')
    existing, _ = load_wb70_plan() if previous else ([], {})
    merged = [r for r in existing if (r.get('date'), r.get('pu')) not in coverage] + [dict(r) for r in uploaded_entries]
    merged.sort(key=lambda r: (r['date'], r['pu'], r['shift'], normalize_name(r['name'])))
    if not merged:
        raise ValueError('The published WB70 plan cannot be empty.')
    snapshot = uuid.uuid4().hex
    stamp = datetime.now(ZoneInfo('Europe/Istanbul')).isoformat(timespec='seconds')
    sheet = _worksheet(book, 'WB70Plan', WB70_HEADERS)
    values = [[snapshot] + [str(r.get(h, '') or '') for h in WB70_HEADERS[1:]] for r in merged]
    response = sheet.append_rows(values, value_input_option='RAW')
    update_range = (response or {}).get('updates', {}).get('updatedRange', '')
    match = re.search(r'[A-Z]+(\d+):[A-Z]+(\d+)$', update_range)
    if not match:
        raise RuntimeError('Cannot verify WB70 import range; current WB70 plan remains unchanged.')
    lo, hi = map(int, match.groups())
    if hi-lo+1 != len(merged):
        raise RuntimeError('WB70 upload row count does not match; active version was not changed.')
    _worksheet(book, 'WB70Versions', WB70_VERSION_HEADERS).append_row(
        [snapshot, lo, hi, stamp, uploader, len(merged)], value_input_option='RAW')
    _worksheet(book, 'WB70Control', WB70_CONTROL_HEADERS).update(
        range_name='A2:C2', values=[[snapshot, stamp, uploader]])
    return {'snapshot_id':snapshot,'record_count':len(merged)}


def list_wb70_versions():
    return _versions(_spreadsheet())


def restore_wb70_version(snapshot, user):
    book = _spreadsheet()
    if not any(str(v.get('snapshot_id')) == str(snapshot) for v in _versions(book)):
        raise ValueError('WB70 version not found.')
    stamp = datetime.now(ZoneInfo('Europe/Istanbul')).isoformat(timespec='seconds')
    _worksheet(book, 'WB70Control', WB70_CONTROL_HEADERS).update(
        range_name='A2:C2', values=[[str(snapshot), stamp, str(user)]])


def match_wb70(entries, date_value, pu, shift, moderator_name):
    name = normalize_name(moderator_name)
    hits = [r for r in entries if r['date'] == date_value and r['pu'] == pu
            and r['shift'] == shift and normalize_name(r['name']) == name]
    if len(hits) > 1:
        raise ValueError(f'Duplicate WB70 assignments found for {moderator_name}.')
    return hits[0] if hits else None
