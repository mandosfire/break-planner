"""V11.4.9 planning guards: pure helpers with no Streamlit dependency.

- password_matches: constant-time comparison that also works for Turkish
  characters (hmac.compare_digest raises TypeError on non-ASCII str).
- istanbul_now / next_shift_target: the TL normally plans the NEXT shift, so
  the planner preselects it using Europe/Istanbul time (the server runs UTC).
- plan_input_fingerprint: a plan is only valid for the exact inputs it was
  generated from; any later change to selection, table or rules is detected.
- unmatched_wb70_for_plan: WB70 assignments for this date/PU/shift that do not
  match anyone in the plan would otherwise silently become WB20.
- fixed_wb70_feasibility: catches fixed WB70 times that can never satisfy the
  default break rules at upload time instead of on planning day.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
import hashlib
import hmac
import json
import math

from roster import canonical_shift, normalize_name, parse_shift_code

MODULE_VERSION = "12.11"
ISTANBUL = ZoneInfo("Europe/Istanbul")
MORNING_CODES = ("0730-1630", "0800-1700", "0900-1800")
# Planner group code -> wall-clock start of that shift group.
GROUP_STARTS = (("0730-1630", time(7, 30)), ("1500-0000", time(15, 0)), ("2330-0800", time(23, 30)))
GROUP_NAMES = {"0730-1630": "Morning", "1500-0000": "Mid", "2330-0800": "Night"}


def password_matches(given, expected) -> bool:
    """Constant-time password check that accepts any Unicode password."""
    return hmac.compare_digest(str(given or "").encode("utf-8"), str(expected or "").encode("utf-8"))


def istanbul_now() -> datetime:
    """Naive local Istanbul time (the app's datetimes are naive local times)."""
    return datetime.now(ISTANBUL).replace(tzinfo=None)


def next_shift_target(now: datetime):
    """Return (date_iso, group_code, start_datetime) of the next shift to start after `now`."""
    for offset in (0, 1):
        day = now.date() + timedelta(days=offset)
        for code, start in GROUP_STARTS:
            start_dt = datetime.combine(day, start)
            if start_dt > now:
                return day.isoformat(), code, start_dt
    raise AssertionError("unreachable: a shift always starts within 24 hours")


def section_for_code(code) -> str:
    canonical = canonical_shift(code)
    if canonical in MORNING_CODES:
        return "Morning"
    if canonical == "1500-0000":
        return "Mid"
    if canonical == "2330-0800":
        return "Night"
    return "Custom"


def _plain(value):
    """JSON-stable representation of a data_editor cell (NaN/None -> '')."""
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    if isinstance(value, bool):
        return value
    try:
        import numpy as np  # numpy bool/int scalars from pandas
        if isinstance(value, np.bool_):
            return bool(value)
        if isinstance(value, np.integer):
            return int(value)
        if isinstance(value, np.floating):
            return "" if math.isnan(float(value)) else float(value)
    except Exception:
        pass
    return str(value)


def plan_input_fingerprint(chosen_date, pu, code, records, rule, roster_snapshot, wb70_snapshot) -> str:
    """Hash of every input that shapes a plan. Order of table rows is preserved."""
    payload = {
        "date": str(chosen_date), "pu": str(pu), "code": str(code),
        "records": [{str(k): _plain(v) for k, v in sorted(r.items())} for r in records],
        "rule": rule,
        "roster": str(roster_snapshot or ""), "wb70": str(wb70_snapshot or ""),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def unmatched_wb70_for_plan(entries, chosen_date, pu, group_code, plan_names):
    """WB70 entries for this date/PU/shift section that match nobody in the plan."""
    sections = {"Morning"} if canonical_shift(group_code) in MORNING_CODES else {section_for_code(group_code)}
    present = {normalize_name(n) for n in plan_names}
    return [e for e in entries
            if e.get("date") == chosen_date and e.get("pu") == pu and e.get("shift") in sections
            and normalize_name(e.get("name")) not in present]


def _resolve_clock(clock, shift_start):
    hh, mm = map(int, str(clock).strip().split(":"))
    value = shift_start.replace(hour=hh, minute=mm)
    if value < shift_start:
        value += timedelta(days=1)
    return value


def _minutes(a, b):
    return int((b - a).total_seconds() // 60)


def fixed_wb70_feasibility(entries, roster_rows, defaults_fn):
    """Check every fixed WB70 (Team Meeting) against the planner's DEFAULT rules.

    V12: a meeting that does not fit is kept and only that person's limits are
    relaxed minimally (never below 45 min inside). Returns
    (unfixable, relaxed, checked): unfixable rows cannot be planned at all;
    relaxed rows will be planned with the listed per-person relaxation.
    `defaults_fn` is planning_core.shift_rule_defaults.
    """
    from optimizer_v12 import Profile, relax_fixed_wb70
    index = {}
    for row in roster_rows:
        code = canonical_shift(row.get("shift_code"))
        if code and parse_shift_code(code):
            index.setdefault((row.get("date"), row.get("pu"), normalize_name(row.get("name"))), []).append(code)
    unfixable, relaxed, checked = [], [], 0
    cache = {}
    for entry in entries:
        fixed = str(entry.get("fixed_start") or "").strip()
        if not fixed:
            continue
        codes = [c for c in index.get((entry.get("date"), entry.get("pu"), normalize_name(entry.get("name"))), [])
                 if section_for_code(c) == entry.get("shift")]
        if len(codes) != 1:
            continue
        checked += 1
        code, pu, day = codes[0], entry["pu"], entry["date"]
        group = "0730-1630" if code in MORNING_CODES else code
        group_defaults = defaults_fn(day, group, pu)
        person = defaults_fn(day, code, pu)
        start = person["start"]
        delta = (start - group_defaults["start"]) if group == "0730-1630" else timedelta(0)
        earliest, final = group_defaults["earliest"] + delta, group_defaults["final"] + delta
        duration = int(entry.get("duration") or 70)
        base = {"Date": day, "PU": pu, "Shift": entry.get("shift"), "Moderator": entry.get("name"),
                "Fixed WB70": f"{fixed} ({duration} dk)", "Actual shift": code}
        try:
            fixed_dt = _resolve_clock(fixed, start)
        except Exception:
            unfixable.append({**base, "Problem": "Invalid time"})
            continue
        total = _minutes(start, person["end"])
        fixed_min = _minutes(start, fixed_dt)
        if fixed_min < 0 or fixed_min + duration > total:
            unfixable.append({**base, "Problem": "The meeting is outside the moderator's shift"})
            continue
        preset = group_defaults["preset"]
        # V12.3: HLC inside time 45–105 (windows equal to other PUs).
        if preset == "Custom":
            min_gap, max_gap = 45, 105
        else:
            min_gap, max_gap = (45, 105) if pu == "HLC" else (60, 90)
        profile = Profile(
            total=total,
            counts=(("Short", 3), ("Meal", 1), ("WB20", 0), ("WB70", 1)),
            durations=(("Short", 15), ("Meal", 30), ("WB20", 20), ("WB70", duration)),
            earliest=_minutes(start, earliest), final=_minutes(start, final),
            meal_start=_minutes(start, group_defaults["meal_start"]),
            meal_end=_minutes(start, group_defaults["meal_end"]),
            min_inside=min_gap, max_inside=max_gap, fixed_wb70=fixed_min,
            allow_wb70_second_half=preset in ("Morning", "Night"),
        )
        if profile not in cache:
            cache[profile] = relax_fixed_wb70(profile)
        result, notes = cache[profile]
        if result is None:
            unfixable.append({**base, "Problem": f"Cannot be planned: {notes}"})
        elif notes:
            relaxed.append({**base, "Planner will relax (this person only)": "; ".join(notes)})
    return unfixable, relaxed, checked
