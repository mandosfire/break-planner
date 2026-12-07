"""Planning core: pure (no Streamlit) shift defaults and break-plan computation.

V12.0 moved these functions out of app.py unchanged so they can be tested
directly. `compute_breaks_v11` is the V11.4.x engine, kept verbatim as the
selectable legacy engine. `compute_breaks_v12` is the headcount engine.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from exclusions import is_excluded_moderator
from optimizer import (
    BREAK_TYPES, TIME_STEP, build_candidate_patterns, build_pressure_profile,
    optimize_pattern_selection, pattern_vectors,
)
from optimizer_v12 import ABS_MIN_INSIDE, Profile, best_pattern, relax_fixed_wb70, solve
from roster import canonical_shift, normalize_name, parse_shift_code, shift_label

MODULE_VERSION = "12.0"


# Morning staff on these alternate schedules are optimized together. Individual
# shift boundaries and exported WFM working intervals are always preserved.
MORNING_SHIFT_CODES = ("0730-1630", "0800-1700", "0900-1800")


def selected_shift_codes(code):
    return set(MORNING_SHIFT_CODES) if canonical_shift(code) == "0730-1630" else {canonical_shift(code)}


def morning_group_label(codes):
    if len(codes) <= 1:
        return shift_label(codes[0]) if codes else "Morning"
    return "Morning (" + ", ".join(
        f"{parse_shift_code(c)[0]}–{parse_shift_code(c)[1]}" for c in codes
    ) + ")"


def shift_rule_defaults(selected_date, code, pu=None):
    times = parse_shift_code(code)
    if not times:
        raise ValueError(f"Invalid shift: {code}")
    sh, eh = times
    start = datetime.combine(date.fromisoformat(selected_date), time.fromisoformat(sh))
    end = datetime.combine(date.fromisoformat(selected_date), time.fromisoformat(eh))
    if end <= start:
        end += timedelta(days=1)
    canonical = canonical_shift(code)
    preset = (
        "Morning" if canonical in MORNING_SHIFT_CODES else
        "Mid" if canonical == "1500-0000" else
        "Night" if canonical == "2330-0800" else "Custom"
    )
    pressure_class = preset
    if preset == "Custom" and 5 <= start.hour < 12 and end.hour <= 20:
        pressure_class = "Morning"
    if preset == "Custom" and 14 <= start.hour < 20:
        pressure_class = "Mid"
    # HLC default inside and boundary margins are 45–105; all other main
    # PU shifts retain 60–90. All rules remain editable at plan time.
    hlc = pu == "HLC" and preset in ("Morning", "Mid", "Night")
    start_gap = 45 if hlc else 60
    end_gap = 45 if hlc else (60 if preset != "Custom" else 45)
    earliest = start + timedelta(minutes=start_gap)
    final = end - timedelta(minutes=end_gap)
    if preset == "Morning":
        meal_start = start.replace(hour=12, minute=0)
        meal_end = start.replace(hour=14, minute=30)
    elif preset == "Mid":
        meal_start = start.replace(hour=17, minute=0)
        meal_end = start.replace(hour=21, minute=0)
    elif preset == "Night":
        meal_start = start + timedelta(hours=2, minutes=30)
        meal_end = start + timedelta(hours=5, minutes=30)
    elif 5 <= start.hour <= 10:
        meal_start = start.replace(hour=12, minute=0)
        meal_end = start.replace(hour=14, minute=30)
    else:
        meal_start = start + timedelta(hours=3)
        meal_end = start + timedelta(hours=6)
    return {
        "start": start, "end": end, "earliest": earliest, "final": final,
        "meal_start": meal_start, "meal_end": meal_end, "preset": preset,
        "pressure_class": pressure_class,
    }


def resolve_clock(clock,shift_start):
    try:
        hh,mm=map(int,str(clock).strip().split(":"))
        if not 0<=hh<=23 or not 0<=mm<=59:raise ValueError
        dt=shift_start.replace(hour=hh,minute=mm)
        if dt<shift_start:dt+=timedelta(days=1)
        return dt
    except Exception as exc:
        raise ValueError(f"Time '{clock}' is invalid; please use HH:MM.") from exc


def compute_breaks_v11(selected_date, pu, code, chosen_rows, rule):
    """Optimize actual (potentially mixed) shift hours with shared PU coverage.

    Morning (07:30–16:30, 08:00–17:00, 09:00–18:00) runs one global
    optimization on a shared wall-clock axis. Each person keeps their own
    9-hour shift, first/last-break bounds and complete WFM shift timeline.
    """
    defaults = shift_rule_defaults(selected_date, code, pu)
    anchor_start = defaults["start"]
    anchor_end = defaults["end"]
    common_earliest = resolve_clock(rule["earliest"], anchor_start)
    common_final = resolve_clock(rule["final"], anchor_start)
    meal_start = resolve_clock(rule["meal_start"], anchor_start)
    meal_end = resolve_clock(rule["meal_end"], anchor_start)
    if meal_end <= meal_start:
        raise ValueError("Meal window end must follow its start.")
    if not (anchor_start < common_earliest < common_final < anchor_end):
        raise ValueError("Break-window boundaries must lie strictly inside the shift in chronological order.")
    min_gap, max_gap = int(rule["min_gap"]), int(rule["max_gap"])
    if not (0 <= min_gap <= max_gap):
        raise ValueError("Minimum inside time cannot exceed maximum inside time.")

    chosen = [row for row in chosen_rows
              if bool(row.get("Include", False)) and not is_excluded_moderator(row)]
    if not chosen:
        raise ValueError("No moderators are included in the plan.")
    allowed = selected_shift_codes(code)
    selected_is_morning = canonical_shift(code) == "0730-1630"
    mod_shift_info = []
    for row in chosen:
        actual_code = canonical_shift(row.get("ShiftCode") or code)
        if actual_code not in allowed:
            raise ValueError(f"{row['Name']}: shift {actual_code} is not included in the selected shift group.")
        actual_defaults = shift_rule_defaults(selected_date, actual_code, pu)
        person_start, person_end = actual_defaults["start"], actual_defaults["end"]
        if person_end - person_start > timedelta(hours=13):
            raise ValueError(f"{row['Name']}: shifts longer than 13 hours are not supported.")
        if int((person_end - person_start).total_seconds() / 60) % TIME_STEP:
            raise ValueError(f"{row['Name']}: shift must use five-minute boundaries.")
        # For alternate Morning starts, shift the *earliest* and *latest* time
        # controls relative to the 07:30–16:30 base shift. This keeps the
        # selected Morning rules customizable while maintaining 60–90 minute
        # inside constraints for a 09:00–18:00 moderator.
        delta = (person_start - anchor_start) if selected_is_morning else timedelta(0)
        person_earliest = common_earliest + delta
        person_final = common_final + delta
        if not (person_start < person_earliest < person_final < person_end):
            raise ValueError(f"{row['Name']}: custom break window falls outside their actual {actual_code} shift.")
        mod_shift_info.append({
            "row": row, "code": actual_code, "start": person_start, "end": person_end,
            "earliest": person_earliest, "final": person_final,
        })

    start = min(m["start"] for m in mod_shift_info)
    end = max(m["end"] for m in mod_shift_info)
    total = int((end - start).total_seconds() / 60)
    if total % TIME_STEP:
        raise ValueError("Combined shift timeline must use five-minute boundaries.")

    candidate_cap = min(300, max(90, 3600 // len(chosen)))
    moderators = []
    profile_cache = {}
    for item in mod_shift_info:
        row = item["row"]
        name = str(row["Name"])
        wb70 = bool(row["WB70"])
        counts = {"Short": 3, "Meal": 1, "WB20": 0 if wb70 else 1, "WB70": 1 if wb70 else 0}
        dur = dict(rule["durations"])
        custom_duration = str(row.get("WB70 Duration (mins)", "") or "").strip()
        if wb70 and custom_duration:
            if not custom_duration.isdigit() or int(custom_duration) % TIME_STEP or int(custom_duration) < TIME_STEP:
                raise ValueError(f"{name}: WB70 duration must be a positive multiple of 5 minutes.")
            dur["WB70"] = int(custom_duration)
        fixed_clock = str(row.get("Fixed WB70 Start", "") or "").strip()
        if fixed_clock and not wb70:
            raise ValueError(f"{name}: Fixed WB70 requires WB70 checkbox to be checked.")
        fixed_mins = None
        if fixed_clock:
            fixed_dt = resolve_clock(fixed_clock, item["start"])
            fixed_mins = int((fixed_dt - item["start"]).total_seconds() / 60)
            if fixed_mins % TIME_STEP:
                raise ValueError(f"{name}: Fixed WB70 must be on a five-minute boundary.")
            # The fixed start/duration cannot move, but core timing rules remain
            # mandatory. Reject invalid uploads rather than silently override.
            shift_minutes = int((item["end"] - item["start"]).total_seconds() / 60)
            if fixed_mins < 0 or fixed_mins + dur["WB70"] > shift_minutes:
                raise ValueError(
                    f"{name}: the uploaded fixed WB70 {fixed_clock} ({dur['WB70']} min) "
                    f"falls outside the actual shift {item['code']}. "
                    "This WB70 cannot be moved or shortened automatically."
                )
            if fixed_dt < item["earliest"] or fixed_dt + timedelta(minutes=dur["WB70"]) > item["final"]:
                raise ValueError(
                    f"{name} ({item['code']}): fixed WB70 {fixed_clock} ({dur['WB70']} min) "
                    f"must be fully inside the selected break window "
                    f"{item['earliest'].strftime('%H:%M')}–{item['final'].strftime('%H:%M')}. "
                    "Fixed WB70 cannot override earliest/latest break limits."
                )
        person_start = item["start"]
        person_end = item["end"]
        # HLC final Morning break must fit inside overlap; Mid first break
        # must START in overlap (it may end after 16:30, e.g. fixed WB70).
        overlap_day = person_start.date()
        overlap_start = datetime.combine(overlap_day, time(15, 0))
        overlap_end = datetime.combine(overlap_day, time(16, 30))
        first_overlap = (
            (int((overlap_start-person_start).total_seconds()/60),
             int((overlap_end-person_start).total_seconds()/60))
            if pu == "HLC" and defaults["preset"] == "Mid" else None
        )
        last_overlap = (
            (int((overlap_start-person_start).total_seconds()/60),
             int((overlap_end-person_start).total_seconds()/60))
            if pu == "HLC" and defaults["preset"] == "Morning" else None
        )
        profile = (
            tuple((b, counts[b]) for b in BREAK_TYPES),
            tuple((b, dur[b]) for b in BREAK_TYPES),
            int((person_end - person_start).total_seconds() / 60),
            int((item["earliest"] - person_start).total_seconds() / 60),
            int((item["final"] - person_start).total_seconds() / 60),
            int((meal_start - person_start).total_seconds() / 60),
            int((meal_end - person_start).total_seconds() / 60),
            fixed_mins, bool(rule["allow_wb70_second_half"]),
            first_overlap, last_overlap, min_gap, max_gap,
        )
        if profile not in profile_cache:
            base_args = dict(
                counts=counts, durations=dur,
                total_shift_mins=profile[2], earliest_mins=profile[3],
                final_mins=profile[4], meal_start_mins=profile[5],
                meal_end_mins=profile[6], min_inside=min_gap, max_inside=max_gap,
                fixed_wb70_mins=fixed_mins,
                allow_wb70_second_half=bool(rule["allow_wb70_second_half"]),
                max_patterns=candidate_cap,
                first_break_window=first_overlap,
                last_break_window=last_overlap,
            )
            # A fixed WB70 cannot move, but earliest/latest break limits and
            # min/max inside times are never relaxed. Only secondary Long and
            # HLC-overlap checks can be relaxed if the strict attempt fails.
            patterns = []
            applied_mode = "strict"
            modes = ("strict", "neighbor", "all") if fixed_mins is not None else ("strict",)
            for mode in modes:
                patterns = build_candidate_patterns(**base_args, wb70_priority_mode=mode)
                if patterns:
                    applied_mode = mode
                    break
            if not patterns:
                detail = (
                    f"Fixed WB70 {fixed_clock} cannot fit with the required earliest/latest break "
                    f"window and {min_gap}–{max_gap}-minute inside limits. "
                    "Adjust the fixed WB70 assignment or customize the break rules; "
                    "the planner will not override these limits."
                    if fixed_mins is not None else
                    "Check the break window, inside time limits, meal window, and no-consecutive-Long rule."
                )
                raise ValueError(f"{name} ({item['code']}): no feasible five-break layout. {detail}")
            profile_cache[profile] = (patterns, applied_mode)
        applied_mode = profile_cache[profile][1]
        moderators.append({
            "Name": name, "Email": str(row.get("Email", "") or "").strip().lower(),
            "Counts": counts, "Durations": dur,
            "TicketModerator": bool(row["Ticket Moderator"]),
            "Profile": profile, "ShiftCode": item["code"],
            "ShiftStart": person_start, "ShiftEnd": person_end,
            "Earliest": item["earliest"], "Final": item["final"],
            "WB70PriorityMode": applied_mode,
            "FixedWB70Start": (person_start + timedelta(minutes=fixed_mins)) if fixed_mins is not None else None,
            "FixedWB70Duration": dur["WB70"] if fixed_mins is not None else 0,
        })

    tickets = [m for m in moderators if m["TicketModerator"]]
    if len(tickets) == 1:
        raise ValueError(
            f"Only one Ticket Moderator is selected ({tickets[0]['Name']}). "
            "Mark a second Ticket Moderator or uncheck the first."
        )

    timeline = list(range(0, total + 1, TIME_STEP))
    weights = build_pressure_profile(defaults["pressure_class"], start, timeline)["Weight"]
    pattern_sets, vector_sets = [], []
    vector_cache = {}
    for mod in moderators:
        patterns = profile_cache[mod["Profile"]][0]
        pattern_sets.append(patterns)
        offset = int((mod["ShiftStart"] - start).total_seconds() / 60)
        vector_key = (mod["Profile"], offset)
        if vector_key not in vector_cache:
            cols = []
            for pattern in patterns:
                absolute_pattern = {
                    "Order": pattern["Order"],
                    "Starts": tuple(int(m) + offset for m in pattern["Starts"]),
                }
                cols.append(pattern_vectors(absolute_pattern, mod["Durations"], timeline))
            vector_cache[vector_key] = (
                np.stack([a for a, w in cols], axis=1),
                np.stack([w for a, w in cols], axis=1),
            )
        vector_sets.append(vector_cache[vector_key])

    ticket_availability = []
    ticket_forced_override = []
    for minute in timeline:
        now = start + timedelta(minutes=minute)
        active_tickets = [m for m in tickets if m["ShiftStart"] <= now < m["ShiftEnd"]]
        forced = [m for m in active_tickets if (
            m["FixedWB70Start"] is not None
            and m["FixedWB70Start"] <= now < m["FixedWB70Start"] + timedelta(minutes=m["FixedWB70Duration"])
        )]
        # Only when *every* on-duty ticket moderator is on an immovable
        # fixed WB70 do we permit the unavoidable ticket coverage exception.
        override = bool(active_tickets and len(forced) == len(active_tickets))
        ticket_forced_override.append(override)
        ticket_availability.append(len(active_tickets) + int(override))
    result = optimize_pattern_selection(
        moderators, pattern_sets, vector_sets, timeline, weights,
        ticket_available_counts=ticket_availability,
    )
    schedule = []
    for i, mod in enumerate(moderators):
        pattern = pattern_sets[i][result["Chosen"][i]]
        for kind, minutes in zip(pattern["Order"], pattern["Starts"]):
            t = mod["ShiftStart"] + timedelta(minutes=int(minutes))
            finish = t + timedelta(minutes=mod["Durations"][kind])
            schedule.append({
                "Name": mod["Name"], "Email": mod["Email"], "Resource": kind,
                "Start": t, "Finish": finish, "TicketModerator": mod["TicketModerator"],
                "ShiftCode": mod["ShiftCode"], "ShiftStart": mod["ShiftStart"],
                "ShiftEnd": mod["ShiftEnd"], "ShiftLabel": shift_label(mod["ShiftCode"]),
            })

    # Audit every individual schedule against its actual working hours.
    for mod in moderators:
        seq = sorted([b for b in schedule if b["Name"] == mod["Name"]], key=lambda b: b["Start"])
        if len(seq) != 5 or Counter(b["Resource"] for b in seq) != {k: v for k, v in mod["Counts"].items() if v}:
            raise RuntimeError(f"Entitlement-validation error for {mod['Name']}")
        if seq[0]["Resource"] == "Meal":
            raise RuntimeError(f"Meal-first violation for {mod['Name']}")
        if (seq[0]["Start"] < mod["ShiftStart"] or seq[-1]["Finish"] > mod["ShiftEnd"]
                or any(a["Finish"] > b["Start"] for a, b in zip(seq, seq[1:]))):
            raise RuntimeError(f"Invalid break overlap or shift boundary for {mod['Name']}")
        if mod["FixedWB70Start"] is not None:
            fixed_b = next(b for b in seq if b["Resource"] == "WB70")
            if fixed_b["Start"] != mod["FixedWB70Start"] or (
                fixed_b["Finish"]-fixed_b["Start"]
            ) != timedelta(minutes=mod["FixedWB70Duration"]):
                raise RuntimeError(f"Fixed WB70 priority validation failed for {mod['Name']}")

        gap_pairs = (
            [(mod["ShiftStart"], seq[0]["Start"]), (seq[-1]["Finish"], mod["ShiftEnd"])]
            + [(a["Finish"], b["Start"]) for a, b in zip(seq, seq[1:])]
        )
        work_gaps = [(b-a).total_seconds()/60 for a,b in gap_pairs]
        chronological_gaps = [work_gaps[0]] + work_gaps[2:] + [work_gaps[1]]
        # Non-negotiable for EVERY moderator, even when fixed WB70 priority
        # relaxed secondary rules. Audit the final result independently of
        # candidate pattern generation, including both shift-edge work gaps.
        if any(g < min_gap - 0.01 or g > max_gap + 0.01 for g in work_gaps):
            raise RuntimeError(f"Inside-gap validation failure for {mod['Name']}")
        if seq[0]["Start"] < mod["Earliest"] or seq[-1]["Finish"] > mod["Final"]:
            raise RuntimeError(f"Break-window validation failure for {mod['Name']}")
        if mod["WB70PriorityMode"] == "strict":
            if any(a >= 90-0.01 and b >= 90-0.01 for a,b in zip(chronological_gaps, chronological_gaps[1:])):
                raise RuntimeError(f"Consecutive Long inside times for {mod['Name']}")
            if pu == 'HLC' and defaults['preset'] == 'Morning':
                if seq[-1]['Start'] < datetime.combine(mod['ShiftStart'].date(), time(15,0)) or seq[-1]['Finish'] > datetime.combine(mod['ShiftStart'].date(), time(16,30)):
                    raise RuntimeError(f"Morning overlap violation for {mod['Name']}")
            if pu == 'HLC' and defaults['preset'] == 'Mid':
                if not datetime.combine(mod['ShiftStart'].date(), time(15,0)) <= seq[0]['Start'] <= datetime.combine(mod['ShiftStart'].date(), time(16,30)):
                    raise RuntimeError(f"Mid overlap violation for {mod['Name']}")

    if len(tickets) >= 2:
        ticket_names = {m["Name"] for m in tickets}
        for t_idx, minute in enumerate(timeline):
            now = start + timedelta(minutes=minute)
            available = sum(m["ShiftStart"] <= now < m["ShiftEnd"] for m in tickets)
            on_break = sum(b["Name"] in ticket_names and b["Start"] <= now < b["Finish"] for b in schedule)
            if available and on_break >= available and not ticket_forced_override[t_idx]:
                raise RuntimeError("Ticket Moderator coverage validation failed")

    all_codes = sorted({m["ShiftCode"] for m in moderators})
    label = morning_group_label(all_codes) if selected_is_morning else shift_label(code)
    return {
        "date": selected_date, "pu": pu, "shift_code": canonical_shift(code),
        "shift_label": label,
        "shift_start_dt": start, "shift_end_dt": end,
        "earliest_dt": min(m["Earliest"] for m in moderators),
        "final_dt": max(m["Final"] for m in moderators),
        "schedule": schedule,
        "peak_concurrent": max(
            sum(b["Start"] <= start + timedelta(minutes=t) < b["Finish"] for b in schedule)
            for t in timeline
        ),
        "peak_wb70": max(
            sum(b["Resource"] == "WB70" and b["Start"] <= start + timedelta(minutes=t) < b["Finish"] for b in schedule)
            for t in timeline
        ),
        "tickets": len(tickets), "used_fallback": bool(result["UsedFallback"]),
        "solver_status": result.get("SolverStatus", "greedy" if result["UsedFallback"] else "optimal"),
        "allow_wb70_second_half": bool(rule["allow_wb70_second_half"]),
        "wb70_priority_overrides": [m["Name"] for m in moderators if m["WB70PriorityMode"] != "strict"],
        "wb70_ticket_coverage_exception": any(ticket_forced_override),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "pressure_summary": pd.DataFrame({
            "Time": [start + timedelta(minutes=t) for t in timeline],
            "Pressure Weight": weights,
        }),
    }


# --------------------------------------------------------------------------
# V12 headcount engine
# --------------------------------------------------------------------------
def group_code_of(code):
    """Planner group of an individual shift code (all Morning starts share one plan)."""
    canonical = canonical_shift(code)
    return "0730-1630" if canonical in MORNING_SHIFT_CODES else canonical


def _shift_interval(day_iso, code):
    sh, eh = parse_shift_code(code)
    start = datetime.combine(date.fromisoformat(day_iso), time.fromisoformat(sh))
    end = datetime.combine(date.fromisoformat(day_iso), time.fromisoformat(eh))
    if end <= start:
        end += timedelta(days=1)
    return start, end


def neighbor_context(roster_rows, chosen_date, pu, group_code, saved_loads=()):
    """Who else works this PU's queue while this shift is on, and their planned breaks.

    roster_rows: published roster records. saved_loads: anonymous break-count
    records {date, pu, group, generated_at, start, step, counts}. Returns a dict
    for compute_breaks_v12(neighbor=...): intervals (start, end) per neighbouring
    moderator, break_loads (start, step, counts) per neighbouring plan, summary rows.
    """
    own_codes = selected_shift_codes(group_code)
    own = [_shift_interval(chosen_date, c) for c in own_codes if parse_shift_code(c)]
    own_start, own_end = min(s for s, _ in own), max(e for _, e in own)
    day = date.fromisoformat(chosen_date)
    days = {(day + timedelta(days=k)).isoformat() for k in (-1, 0, 1)}
    intervals, groups = [], {}
    for row in roster_rows:
        if row.get("pu") != pu or row.get("date") not in days or is_excluded_moderator(row):
            continue
        code = canonical_shift(row.get("shift_code"))
        if not code:
            continue
        grp = group_code_of(code)
        if row["date"] == chosen_date and grp == group_code_of(group_code):
            continue  # own shift group
        start, end = _shift_interval(row["date"], code)
        if end <= own_start or start >= own_end:
            continue
        intervals.append((start, end))
        groups.setdefault((row["date"], grp), 0)
        groups[(row["date"], grp)] += 1
    loads, summary = [], []
    for (g_date, grp), n in sorted(groups.items()):
        records = [r for r in saved_loads if r.get("date") == g_date and r.get("pu") == pu and r.get("group") == grp]
        latest = max(records, key=lambda r: str(r.get("generated_at", ""))) if records else None
        label = f"{shift_label(grp).split(' · ')[0] if grp != '0730-1630' else 'Morning'} {date.fromisoformat(g_date):%d %b}"
        if latest:
            loads.append((datetime.fromisoformat(str(latest["start"])), int(latest["step"]),
                          [int(x) for x in str(latest["counts"]).split(",") if x != ""]))
            status = f"break plan used (generated {str(latest.get('generated_at', ''))[:16].replace('T', ' ')})"
        else:
            status = "no break plan saved yet — counted as working"
        summary.append({"Neighbour shift": label, "Moderators": n, "Breaks": status})
    return {"intervals": intervals, "break_loads": loads, "summary": summary}


def _external_working(neighbor, start, T):
    """Neighbour moderators working the same queue in each 5-minute slot."""
    E = np.zeros(T)
    if not neighbor:
        return E
    slot_times = [start + timedelta(minutes=TIME_STEP * t) for t in range(T)]
    for s, e in neighbor.get("intervals", []):
        for t, now in enumerate(slot_times):
            if s <= now < e:
                E[t] += 1
    for load_start, step, counts in neighbor.get("break_loads", []):
        for t, now in enumerate(slot_times):
            k = int((now - load_start).total_seconds() // 60) // int(step)
            if 0 <= k < len(counts) and (now - load_start).total_seconds() >= 0:
                E[t] -= counts[k]
    return np.maximum(E, 0)


def compute_breaks_v12(selected_date, pu, code, chosen_rows, rule, neighbor=None, time_limit=20.0):
    """Maximise the number of moderators working the queue in every 5 minutes.

    Same inputs, rules, audits and output contract as compute_breaks_v11, plus:
    - neighbouring shifts on the same PU are counted (neighbor_context);
    - HLC Morning-last / Mid-first overlap placement is a tie-break preference;
    - a fixed WB70 (Team Meeting) that cannot fit is kept and ONLY that person's
      limits are relaxed minimally; inside time never goes below 45 minutes.
    """
    defaults = shift_rule_defaults(selected_date, code, pu)
    anchor_start = defaults["start"]
    anchor_end = defaults["end"]
    common_earliest = resolve_clock(rule["earliest"], anchor_start)
    common_final = resolve_clock(rule["final"], anchor_start)
    meal_start = resolve_clock(rule["meal_start"], anchor_start)
    meal_end = resolve_clock(rule["meal_end"], anchor_start)
    if meal_end <= meal_start:
        raise ValueError("Meal window end must follow its start.")
    if not (anchor_start < common_earliest < common_final < anchor_end):
        raise ValueError("Break-window boundaries must lie strictly inside the shift in chronological order.")
    min_gap, max_gap = int(rule["min_gap"]), int(rule["max_gap"])
    if not (0 <= min_gap <= max_gap):
        raise ValueError("Minimum inside time cannot exceed maximum inside time.")
    if min_gap < ABS_MIN_INSIDE:
        raise ValueError(f"Minimum inside time cannot be below {ABS_MIN_INSIDE} minutes.")

    chosen = [row for row in chosen_rows
              if bool(row.get("Include", False)) and not is_excluded_moderator(row)]
    if not chosen:
        raise ValueError("No moderators are included in the plan.")
    allowed = selected_shift_codes(code)
    selected_is_morning = canonical_shift(code) == "0730-1630"
    mod_shift_info = []
    for row in chosen:
        actual_code = canonical_shift(row.get("ShiftCode") or code)
        if actual_code not in allowed:
            raise ValueError(f"{row['Name']}: shift {actual_code} is not included in the selected shift group.")
        actual_defaults = shift_rule_defaults(selected_date, actual_code, pu)
        person_start, person_end = actual_defaults["start"], actual_defaults["end"]
        if person_end - person_start > timedelta(hours=13):
            raise ValueError(f"{row['Name']}: shifts longer than 13 hours are not supported.")
        if int((person_end - person_start).total_seconds() / 60) % TIME_STEP:
            raise ValueError(f"{row['Name']}: shift must use five-minute boundaries.")
        delta = (person_start - anchor_start) if selected_is_morning else timedelta(0)
        person_earliest = common_earliest + delta
        person_final = common_final + delta
        if not (person_start < person_earliest < person_final < person_end):
            raise ValueError(f"{row['Name']}: custom break window falls outside their actual {actual_code} shift.")
        mod_shift_info.append({"row": row, "code": actual_code, "start": person_start, "end": person_end,
                               "earliest": person_earliest, "final": person_final})

    start = min(m["start"] for m in mod_shift_info)
    end = max(m["end"] for m in mod_shift_info)
    total = int((end - start).total_seconds() / 60)
    if total % TIME_STEP:
        raise ValueError("Combined shift timeline must use five-minute boundaries.")
    T = total // TIME_STEP

    moderators, relax_cache = [], {}
    for item in mod_shift_info:
        row = item["row"]
        name = str(row["Name"])
        wb70 = bool(row["WB70"])
        counts = {"Short": 3, "Meal": 1, "WB20": 0 if wb70 else 1, "WB70": 1 if wb70 else 0}
        dur = dict(rule["durations"])
        custom_duration = str(row.get("WB70 Duration (mins)", "") or "").strip()
        if wb70 and custom_duration:
            if not custom_duration.isdigit() or int(custom_duration) % TIME_STEP or int(custom_duration) < TIME_STEP:
                raise ValueError(f"{name}: WB70 duration must be a positive multiple of 5 minutes.")
            dur["WB70"] = int(custom_duration)
        fixed_clock = str(row.get("Fixed WB70 Start", "") or "").strip()
        if fixed_clock and not wb70:
            raise ValueError(f"{name}: Fixed WB70 requires WB70 checkbox to be checked.")
        person_start, person_end = item["start"], item["end"]
        shift_minutes = int((person_end - person_start).total_seconds() / 60)
        fixed_mins = None
        if fixed_clock:
            fixed_dt = resolve_clock(fixed_clock, person_start)
            fixed_mins = int((fixed_dt - person_start).total_seconds() / 60)
            if fixed_mins % TIME_STEP:
                raise ValueError(f"{name}: Fixed WB70 must be on a five-minute boundary.")
            if fixed_mins < 0 or fixed_mins + dur["WB70"] > shift_minutes:
                raise ValueError(f"{name}: the uploaded fixed WB70 {fixed_clock} ({dur['WB70']} min) "
                                 f"falls outside the actual shift {item['code']}.")
        rel = lambda dt: int((dt - person_start).total_seconds() / 60)  # noqa: E731
        overlap = (rel(datetime.combine(person_start.date(), time(15, 0))),
                   rel(datetime.combine(person_start.date(), time(16, 30))))
        profile = Profile(
            total=shift_minutes,
            counts=tuple((b, counts[b]) for b in BREAK_TYPES),
            durations=tuple((b, dur[b]) for b in BREAK_TYPES),
            earliest=rel(item["earliest"]), final=rel(item["final"]),
            meal_start=rel(meal_start), meal_end=rel(meal_end),
            min_inside=min_gap, max_inside=max_gap,
            fixed_wb70=fixed_mins, allow_wb70_second_half=bool(rule["allow_wb70_second_half"]),
            # HLC overlap placement is a preference (business decision 7 Dec 2026).
            first_pref=overlap if pu == "HLC" and defaults["preset"] == "Mid" else None,
            last_pref=overlap if pu == "HLC" and defaults["preset"] == "Morning" else None,
        )
        if profile not in relax_cache:
            if fixed_mins is not None:
                relaxed, notes = relax_fixed_wb70(profile)
                if relaxed is None:
                    raise ValueError(f"{name} ({item['code']}): fixed WB70 {fixed_clock} cannot fit: {notes}.")
            else:
                relaxed, notes = profile, []
                if best_pattern(profile) is None:
                    raise ValueError(f"{name} ({item['code']}): no feasible five-break layout. Check the break "
                                     "window, inside time limits, meal window, and no-consecutive-Long rule.")
            relax_cache[profile] = (relaxed, notes)
        relaxed, notes = relax_cache[profile]
        moderators.append({
            "Name": name, "Email": str(row.get("Email", "") or "").strip().lower(),
            "Counts": counts, "Durations": dur, "TicketModerator": bool(row["Ticket Moderator"]),
            "Profile": relaxed, "Relaxation": list(notes), "ShiftCode": item["code"],
            "ShiftStart": person_start, "ShiftEnd": person_end,
            "Earliest": person_start + timedelta(minutes=relaxed.earliest),
            "Final": person_start + timedelta(minutes=relaxed.final),
            "MinInside": relaxed.min_inside, "MaxInside": relaxed.max_inside,
            "WB70PriorityMode": relaxed.long_mode,
            "FixedWB70Start": (person_start + timedelta(minutes=fixed_mins)) if fixed_mins is not None else None,
            "FixedWB70Duration": dur["WB70"] if fixed_mins is not None else 0,
            "Offset": int((person_start - start).total_seconds() / 60) // TIME_STEP,
        })

    tickets = [m for m in moderators if m["TicketModerator"]]
    if len(tickets) == 1:
        raise ValueError(f"Only one Ticket Moderator is selected ({tickets[0]['Name']}). "
                         "Mark a second Ticket Moderator or uncheck the first.")

    slot_times = [start + timedelta(minutes=TIME_STEP * t) for t in range(T)]
    S = np.array([sum(m["ShiftStart"] <= now < m["ShiftEnd"] for m in moderators) for now in slot_times], float)
    E = _external_working(neighbor, start, T)
    active = S > 0
    ticket_cap, ticket_forced_override = None, [False] * T
    if len(tickets) >= 2:
        ticket_cap = []
        for t, now in enumerate(slot_times):
            on_duty = [m for m in tickets if m["ShiftStart"] <= now < m["ShiftEnd"]]
            forced = [m for m in on_duty if m["FixedWB70Start"] is not None
                      and m["FixedWB70Start"] <= now < m["FixedWB70Start"] + timedelta(minutes=m["FixedWB70Duration"])]
            override = bool(on_duty and len(forced) == len(on_duty))
            ticket_forced_override[t] = override
            ticket_cap.append(max(0, len(on_duty) + int(override) - 1))
    result = solve([{"profile": m["Profile"], "offset": m["Offset"], "ticket": m["TicketModerator"]} for m in moderators],
                   S, E, active, ticket_cap=ticket_cap, time_limit=time_limit)

    schedule = []
    load = np.zeros(T)
    for i, mod in enumerate(moderators):
        pattern = result["Chosen"][i]
        for kind, minutes in zip(pattern["Order"], pattern["Starts"]):
            t = mod["ShiftStart"] + timedelta(minutes=int(minutes))
            finish = t + timedelta(minutes=mod["Durations"][kind])
            a = mod["Offset"] + int(minutes) // TIME_STEP
            load[a:a + mod["Durations"][kind] // TIME_STEP] += 1
            schedule.append({
                "Name": mod["Name"], "Email": mod["Email"], "Resource": kind,
                "Start": t, "Finish": finish, "TicketModerator": mod["TicketModerator"],
                "ShiftCode": mod["ShiftCode"], "ShiftStart": mod["ShiftStart"],
                "ShiftEnd": mod["ShiftEnd"], "ShiftLabel": shift_label(mod["ShiftCode"]),
            })

    # Independent audit of every individual day (same checks as V11, with the
    # person's own, possibly relaxed, limits; 45-minute floor for everyone).
    overlap_missed = []
    for mod in moderators:
        seq = sorted([b for b in schedule if b["Name"] == mod["Name"]], key=lambda b: b["Start"])
        if len(seq) != 5 or Counter(b["Resource"] for b in seq) != {k: v for k, v in mod["Counts"].items() if v}:
            raise RuntimeError(f"Entitlement-validation error for {mod['Name']}")
        if seq[0]["Resource"] == "Meal":
            raise RuntimeError(f"Meal-first violation for {mod['Name']}")
        if (seq[0]["Start"] < mod["ShiftStart"] or seq[-1]["Finish"] > mod["ShiftEnd"]
                or any(a["Finish"] > b["Start"] for a, b in zip(seq, seq[1:]))):
            raise RuntimeError(f"Invalid break overlap or shift boundary for {mod['Name']}")
        if mod["FixedWB70Start"] is not None:
            fixed_b = next(b for b in seq if b["Resource"] == "WB70")
            if fixed_b["Start"] != mod["FixedWB70Start"] or (fixed_b["Finish"] - fixed_b["Start"]) != timedelta(minutes=mod["FixedWB70Duration"]):
                raise RuntimeError(f"Fixed WB70 validation failed for {mod['Name']}")
        meal = next(b for b in seq if b["Resource"] == "Meal")
        if not mod["Counts"]["WB70"] and (meal["Start"] < meal_start or meal["Finish"] > meal_end):
            raise RuntimeError(f"Meal-window validation failure for {mod['Name']}")
        gaps = ([(seq[0]["Start"] - mod["ShiftStart"]).total_seconds() / 60]
                + [(b["Start"] - a["Finish"]).total_seconds() / 60 for a, b in zip(seq, seq[1:])]
                + [(mod["ShiftEnd"] - seq[-1]["Finish"]).total_seconds() / 60])
        if any(g < max(mod["MinInside"], ABS_MIN_INSIDE) - 0.01 or g > mod["MaxInside"] + 0.01 for g in gaps):
            raise RuntimeError(f"Inside-gap validation failure for {mod['Name']}")
        if seq[0]["Start"] < mod["Earliest"] or seq[-1]["Finish"] > mod["Final"]:
            raise RuntimeError(f"Break-window validation failure for {mod['Name']}")
        if mod["WB70PriorityMode"] == "strict" and any(a >= 90 - 0.01 and b >= 90 - 0.01 for a, b in zip(gaps, gaps[1:])):
            raise RuntimeError(f"Consecutive Long inside times for {mod['Name']}")
        day = mod["ShiftStart"].date()
        o_start, o_end = datetime.combine(day, time(15, 0)), datetime.combine(day, time(16, 30))
        if pu == "HLC" and defaults["preset"] == "Morning" and not (seq[-1]["Start"] >= o_start and seq[-1]["Finish"] <= o_end):
            overlap_missed.append(mod["Name"])
        if pu == "HLC" and defaults["preset"] == "Mid" and not (o_start <= seq[0]["Start"] <= o_end):
            overlap_missed.append(mod["Name"])

    if len(tickets) >= 2:
        ticket_names = {m["Name"] for m in tickets}
        for t, now in enumerate(slot_times):
            available = sum(m["ShiftStart"] <= now < m["ShiftEnd"] for m in tickets)
            on_break = sum(b["Name"] in ticket_names and b["Start"] <= now < b["Finish"] for b in schedule)
            if available and on_break >= available and not ticket_forced_override[t]:
                raise RuntimeError("Ticket Moderator coverage validation failed")

    working = S + E - load
    min_working = int(working[active].min())
    all_codes = sorted({m["ShiftCode"] for m in moderators})
    label = morning_group_label(all_codes) if selected_is_morning else shift_label(code)
    wb70_load = np.zeros(T)
    for b in schedule:
        if b["Resource"] == "WB70":
            a = int((b["Start"] - start).total_seconds() // 60) // TIME_STEP
            wb70_load[a:a + int((b["Finish"] - b["Start"]).total_seconds() // 60) // TIME_STEP] += 1
    return {
        "date": selected_date, "pu": pu, "shift_code": canonical_shift(code),
        "shift_label": label, "engine": "v12",
        "shift_start_dt": start, "shift_end_dt": end,
        "earliest_dt": min(m["Earliest"] for m in moderators),
        "final_dt": max(m["Final"] for m in moderators),
        "schedule": schedule,
        "peak_concurrent": int(load.max()), "peak_wb70": int(wb70_load.max()),
        "min_working": min_working,
        "working_ceiling": result["Ceiling"],
        "slots_at_min": int((working[active] <= min_working).sum()),
        "neighbor_summary": list((neighbor or {}).get("summary", [])),
        "break_counts": [int(x) for x in load],
        "timeline_start": start.isoformat(timespec="minutes"),
        "tickets": len(tickets),
        "used_fallback": result["Status"] == "greedy",
        "solver_status": {"milp_optimal": "optimal", "milp_time_limit": "time_limit_incumbent"}.get(result["Status"], "greedy"),
        "solver_seconds": result["Seconds"],
        "allow_wb70_second_half": bool(rule["allow_wb70_second_half"]),
        "wb70_priority_overrides": [m["Name"] for m in moderators if m["WB70PriorityMode"] != "strict"],
        "relaxations": [{"Moderator": m["Name"], "Fixed WB70": m["FixedWB70Start"].strftime("%H:%M") if m["FixedWB70Start"] else "",
                         "What was relaxed (this person only)": "; ".join(m["Relaxation"])}
                        for m in moderators if m["Relaxation"]],
        "overlap_preference_missed": sorted(set(overlap_missed)),
        "wb70_ticket_coverage_exception": any(ticket_forced_override),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "pressure_summary": pd.DataFrame({
            "Time": slot_times,
            "Working moderators (incl. neighbour shifts)": working,
            "On break (this plan)": load,
        }),
    }


def compute_breaks(selected_date, pu, code, chosen_rows, rule, neighbor=None):
    """Engine switch: V12 headcount engine by default; V11 legacy on request."""
    if str(rule.get("engine", "v12")).lower() == "v11":
        return compute_breaks_v11(selected_date, pu, code, chosen_rows, rule)
    return compute_breaks_v12(selected_date, pu, code, chosen_rows, rule, neighbor=neighbor)
