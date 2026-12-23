# Live Break Planner V12.11 — PU and shift in the Activity Export file name

The file name ends with the PU and shift, e.g. `2026.12.24-2026.12.24_activity_template_<number>_AZ_Mid.xlsx`. BW accepted a file
with such an added ending (user test, 24 Dec 2026). File contents are unchanged.

Files changed: `app.py`, `activity_export.py`, `test_v12_5.py`; version bump in the rest. Upload **all** files, then **Reboot app**; the
sidebar must show **V12.11**. Includes everything in V12.7 to V12.10.

---

# Previous release: V12.10 — Activity Export: only the last generated plan

Activity Export now contains only the plan on screen, i.e. the last one generated (one PU, one shift). PUs generated earlier in
the same browser session are no longer collected or offered. WB70 (fixed or not) stays "Individual growth" in BW.

Files changed: `app.py`, `test_v12_5.py`; version bump in the rest. Upload **all** files, then **Reboot app**; the sidebar must
show **V12.10**. Includes everything in V12.7, V12.8 and V12.9.

---

# Previous release: V12.9 — Lark Base Export removed

The Lark Base Export section, its copy button and all code behind it are gone. Activity Export (BW), PNGs, heatmap, break
times CSV, break rules and stored data are unchanged. The plan's internal ID is still used by the site but no longer shown.

Files changed: `app.py`, `test_manual_dark.py`, `test_v12_5.py`; version bump in the rest. Upload **all** files, then **Reboot app**; the
sidebar must show **V12.9**. Includes everything in V12.7 and V12.8.

---

# Previous release: V12.8 — fixed display names

Hard rule in `roster.py` (`NAME_RULES`): the listed people always appear under their fixed name on every page and in every
output, whichever name the shift schedule, WB70 file, an already published version or a manual entry contains. Emails never
change. Both names count as the same person, so WB70 matching and duplicate checks keep working.
The BW Activity Export matches by email and leaves BW's own name column untouched.

To add a person later, add one line to `NAME_RULES`. Files changed: `roster.py`, `wb70.py`, `app.py`, new `test_v12_8.py`;
version bump in the rest. Upload **all** files, then **Reboot app**; the sidebar must show **V12.8**. Includes everything in V12.7.

---

# Previous release: V12.7 — one lean BW file per shift, Live Oncall shifts handled

Update on V12.6 (weekly BW template, one-click Activity Export). Break rules and optimizer unchanged.

Findings from the real 21 Dec – 3 Jan template (2,901 rows, 207 people) compared with the 22 and 23 Dec files:
- **Roster ID never changed** in 252 person-days, including 20 whose shift changed. A template stays usable for its whole range.
- When an RM/OnCall person starts, only Shift, Shift Period and Duty ID change (placeholder -> Live Oncall).

Changes:
1. People planned in the **Oncall** PU (RM/ONCALL departments) whose template shift is still the placeholder are written with
   their Live Oncall shift, hours and Duty ID. The TL can remove people who will not be moved.
2. The file contains **only the moderators of the exported plans** (about 40-60 rows), named like BW's one-day file.
3. (Removed in V12.10) **All PUs of a shift in one file**: PUs generated in the same browser session for the same date and shift are combined
   (selection on screen).
4. A template covering several weeks can be stored; the best match for the plan is picked automatically.

Files changed: `app.py`, `activity_export.py`, `test_v12_5.py`; version bump in the rest.
Upload **all** files, then **Reboot app**; the sidebar must show **V12.7**. V12.5 and V12.6 can be skipped.
Not verified here: the upload into BW and the real Google Sheet.

---

# Previous release: V12.6 — BW template once a week, Activity Export in one click

Update on V12.5. Break rules, optimizer and the BW cell format are unchanged.

- **New page "BW Activity Template"**: download the empty template from BW for the whole week and all departments, upload it
  once. It is saved in the private Google Sheet (new tab `BWTemplate`, created automatically) and used by every TL.
- **Activity Export** needs no upload any more when a saved template covers the plan's date. Only that date's rows are filled.
- If none covers the date, the TL can upload it right there; it is then saved for everyone.
- The newest file that contains the PU's people is used. Files are removed two days after their last date.
- Why a BW file is still needed: BW issues a Roster ID per person and day (none of 45 people had the same ID on 22 and 23 Dec),
  so the site cannot create it.
- If shifts change in BW, upload a new template. Moderators whose BW shift no longer contains their breaks are listed, not written.

Files changed: `app.py`, `roster.py`, `activity_export.py`, `test_v12_5.py`; version bump in the rest.
Upload **all** files, then **Reboot app**; the sidebar must show **V12.6**.
Not verified here: a multi-day template from BW, the real Google Sheet, and the upload into BW.

---

# Previous release: V12.5 — Activity Export for BW (replaces the WFM export)

Update on V12.4. Break rules, optimizer, Lark Base TSV and stored data are unchanged.

## Changes
1. **WFM planned shift record CSV removed** (button, generator, tests).
2. **Activity Export**: upload the activity template BW generates for the plan's date; the app fills the
   "Status & Time" cell of every moderator in the plan and returns the same file, same name.
   - Format: `Short break,16:15-16:30;Meal break,19:00-19:30;Individual growth,20:55-21:15` (WB20 and WB70 = Individual growth).
   - A new template is needed **for each date** (Roster IDs belong to the date). One upload is reused for all PUs/shifts
     of that date in the same browser session.
   - Matching: email, then exact name (reported). People who are missing in the template, on Rest / No Shift, or whose BW shift
     does not contain their breaks are not written; they are listed on screen.
   - Only those cells are edited in the raw file; all other parts of the workbook stay byte-identical.
   - BW rule: a filled cell replaces the person's existing activities for that shift; an empty cell changes nothing.

Files changed: `app.py`, `exports.py`, new **`activity_export.py`**, new `test_v12_5.py`; tests updated; version bump in the rest.
Upload **all** files, then **Reboot app**; the sidebar must show **V12.5**.
Not verified here: the actual upload into BW. Try one small shift first.

---

# Previous release: V12.4 — WB70 in the Meal window (non-HLC), new WB70 file checked

Update on V12.3.

## Changes
1. **Outside HLC (Agent, OnCall, KU, AZ), a non-fixed WB70 is placed inside the Meal window**
   (Morning 12:00–14:30, Mid 17:00–21:00 — and still ending by 19:30 as before — Night 02:00–05:00)
   whenever that person's break rules allow it. If they don't, only that person's WB70 is placed freely and
   the plan lists them. Fixed WB70s (Team Meetings) never move. HLC is unchanged.
2. **Weekly WB70 file (21–26 Dec format)** — per-PU sheets, dates on row 4, three columns per day
   (shift / moderator / start or "40 dk"). The current reader already reads it: all 206 entries match an
   independent read cell by cell (HLC 122, AZ 30, OnCall 25, Agent 21, KU 8; durations 40 and 60 read).
   Hardened: the date row is now searched in rows 1–10, so an added/removed title row no longer breaks uploads.

Files changed: `optimizer_v12.py`, `planning_core.py`, `app.py`, `wb70.py`; version bump in the rest; new `test_v12_4.py`.
Upload **all** files, then **Reboot app**; the sidebar must show **V12.4**.

---

# Previous release: V12.3 — HLC inside time back to 45–105

Update on V12.2. One change: HLC default inside time is **45–105 min** again (60–90 caused too many
breaks at the same time). HLC break windows stay the same as all other PUs (Morning 08:30–15:30,
Mid 16:00–23:00, Night 00:30–07:00). Other PUs keep 60–90. Still editable per plan; 45-min floor unchanged.

Measured on the real 7–13 Dec HLC week (21 plans, real generation order):
| | V12.2 (60–90) | **V12.3 (45–105)** |
|---|---|---|
| Worst-moment working headcount (avg) | 17.1 | **18.9** (higher in all 21 plans, +1 to +3) |
| Peak on break at once (avg) | 9.5 | **8.6** |
| Longest plan time | 7.3 s | 17.9 s |

Files changed: `app.py`, `planning_core.py`, `planning_guards.py`, `test_v12_1.py`; version bump only in the rest.
Upload **all** files, then **Reboot app**; the sidebar must show **V12.3**.

---

# Previous release: V12.2 — no crowding on break, HLC overlap rule retired

Update on V12.1. Exports (Lark 12-column TSV, WFM CSV, PNG/CSV) and stored data are unchanged.

## Changes
1. **HLC 15:00–16:30 overlap rule retired** (Morning last break / Mid first break) in both the V12 engine
   (was a tie-break preference) and the V11 legacy engine (was hard). The neighbouring-shift count still applies.
2. **No more crowds leaving together.** Priorities are now, strictly in this order:
   (1) most moderators working in the worst 5 minutes — never sacrificed;
   (2) **as few moderators on break at the same time as possible**;
   (3) fewer 5-minute slots at the lowest level.
   Before, the engine saw the shift overlap as "free" and stacked breaks there; the peak is now part of the
   model from the first step (column generation), not only a final tie-break.

## Measured on the real 7–13 Dec HLC week (21 plans, generated in real order, 60–90 defaults)
| | V12.1 | **V12.2** | V11 legacy |
|---|---|---|---|
| Worst-moment working headcount | same | **same in all 21 plans** | — |
| Average peak on break at once | 13.0 | **9.5** | 13.2 |
| Highest peak on break at once | 19 | **11** | 17 |
| Longest plan time | 4.3 s | 7.3 s | 9.3 s |

## Files changed
`optimizer_v12.py`, `planning_core.py`, `app.py`; version bump only: `optimizer.py`, `roster.py`,
`planning_guards.py`; new `test_v12_2.py`. Upload all files and reboot; the sidebar must show **V12.2**.

---

# Previous release: V12.1 — HLC defaults, renamed AZ worksheet, readable timetable

Small update on V12.0 (headcount engine). Exports, engine and stored data are unchanged.

## Changes
1. **HLC default break rules = all other PUs.** Morning 08:30–15:30, Mid 16:00–23:00, Night 00:30–07:00,
   inside time 60–90 min (was HLC 08:15–15:45 / 15:45–23:15 / 00:15–07:15, 45–105). Still editable per plan;
   nobody below 45 min. The HLC 15:00–16:30 overlap preference (tie-break only) is unchanged.
2. **Shift Schedule upload:** the AZ worksheet is now `LIVE-AZ-ROW-AGENT-HLC`. The old name
   `LIVE-OTHERLANG-ROW-AGENT-HLC` is still accepted, matching ignores case and outer spaces, and a missing
   worksheet error now lists the worksheets found in the file. Record IDs do not depend on the sheet name.
3. **Timetable PNG:** a thin separator line between every moderator row, from the name column to the right
   edge (light and dark theme); the grid line that crossed the bars was removed.

## Files changed
`app.py`, `roster.py`, `planning_core.py`, `planning_guards.py`, `exports.py` (version bump only:
`optimizer.py`, `optimizer_v12.py`); new `test_v12_1.py`; `test_wb70_core_limits.py` updated to the new HLC defaults.
Upload all files and reboot; the sidebar must show **V12.1**.

## Verified offline
All tests pass. The real 7–13 Dec schedule parses identically (9,522 records) with the AZ sheet renamed;
V12.0 fails on it with "Missing required PU worksheet". All 21 real HLC plans of that week generate with the new
defaults except the two known 15:00 meetings that leave 20 min to shift end. Not verified here: PNG rendering
(Plotly/Kaleido not available offline) — check one HLC timetable after deploying.

---

# Previous release: V12.0 — Headcount optimizer

Builds on V11.4.9 (speed + wrong-shift guards) and V11.4.8 (manual add + Dark PNG).
Exports are unchanged: Lark Base 12-column TSV, WFM planned shift record CSV, PNGs, CSV.

## Goal (business owner, 7 Dec 2026)
The queue has 5-minute latency and steady demand, and every moderator has the same AHT target.
A short 5 minutes creates backlog that later over-delivery only burns down. So the planner now
maximises **the number of moderators working the queue in every 5 minutes**:

1. maximise the **lowest** working headcount over the shift (the worst 5 minutes);
2. then reduce how many 5-minute slots sit at that lowest level (and the next two levels);
3. then, only as a tie-break, follow the HLC 15:00–16:30 overlap placement.

Working headcount = this shift's moderators on duty + **neighbouring shifts on the same PU** − breaks.

## Business rules decided on 7 Dec 2026
| Rule | V12 behaviour |
|---|---|
| Entitlements, Meal not first, Meal window, earliest/final window, inside limits, Long rule, WB70 first-half option | unchanged, hard |
| **Minimum inside time** | **never below 45 min for anyone** (UI minimum is 45) |
| Fixed WB70 | it is the **Team Meeting** time and never moves. If it does not fit, **only that person** is relaxed, as little as possible: Long rule → earliest/final window → inside limits (never below 45). Shown in the plan. |
| Fixed WB70 that leaves < 45 min to a shift edge | cannot be planned; clear error naming the person (e.g. meeting 15:00–16:10 in a 07:30–16:30 shift) |
| Non-fixed WB70 | individual break, placed like any other break |
| HLC overlap (Morning last / Mid first break in 15:00–16:30) | preference: followed only when it costs no working moderator |
| Max 4 on break / min 4 inside | not a separate rule; the objective already maximises the worst moment |
| Ticket coverage | unchanged, hard |

## Neighbouring shifts and the only new stored data
On **Generate**, the app appends one row to a new Google Sheets tab **`BreakLoad`**:
`date, pu, group, batch_id, generated_at, start, step, counts` — `counts` is the number of
moderators on break per 5 minutes. **No names, emails or individual break times are stored.**
When the next shift is planned, its planner subtracts these counts from the neighbouring shift's
roster headcount. Shifts not yet planned are counted as fully working.

## Engine
`optimizer_v12.py`: each moderator's best five-break day is found **exactly** by a dynamic programme
over break orders and 5-minute start times (all individual rules). Column generation + MILP choose
the combination. When column generation converges the plan shows a **proven best possible** value
("Best possible with these rules"); if the plan equals it, no better plan exists under the rules.
The V11 engine is kept and selectable in Break rules ("V11 · legacy") for comparison/fallback.

## Files
| File | Status |
|---|---|
| `optimizer_v12.py` | **new** — V12 engine |
| `planning_core.py` | **new** — shift defaults + `compute_breaks` moved out of `app.py` unchanged; V12 compute; neighbour context |
| `app.py` | changed — uses planning_core, engine switch, new metrics, BreakLoad save/read, 45-min floor |
| `roster.py` | changed — `BreakLoad` save/load |
| `planning_guards.py` | changed — WB70 upload check uses V12 relaxation |
| `optimizer.py` | V11 engine, unchanged except version |
| `test_v12_engine.py` | **new**; other tests updated for the moved functions |

## Deploy
1. Upload **all files** to the GitHub repository root (new: `optimizer_v12.py`, `planning_core.py`). Reboot the app.
2. Sidebar must show **V12.0**. "Deployment mismatch" means a file is missing or old.
3. The service account needs edit access to the spreadsheet (already true); the `BreakLoad` tab is created on first Generate.

## Benchmark — real week 7–13 Dec 2026 (98 plans, all PUs/shifts, generation order Morning → Mid → Night)
Measured offline with the real roster and WB70 files; "worst moment" = lowest number of moderators
working the queue in any 5 minutes of the shift, counting all shifts of the PU.

| | V11 | V12 |
|---|---|---|
| Plans where the worst moment is better | — | **38** |
| Plans where it is worse | — | **0** |
| Equal worst moment, fewer 5-min slots at that level | — | 47 of 60 |
| Plans at the proven best possible | — | **98 / 98** |
| HLC average worst moment (≈26 moderators) | 17.3 | **19.9** (up to +4) |
| Longest plan time | 35.6 s | 17.1 s |

V12 also kept a 3-person KU shift at ≥2 working where V11 left 1. Two fixed WB70 times
(HLC Morning 15:00 on 8 and 10 Dec) cannot be planned under the 45-minute rule (the meeting ends 20 min
before the shift ends); one AZ meeting (09:00 shift, 15:00) is planned with a per-person relaxation.


---

# Previous release: V11.4.9 — Speed + wrong-shift guards (hotfix on V11.4.8)

Hotfix on top of the consolidated **V11.4.8** package (manual add + Dark PNG are kept).
**No business rule changed**: break entitlements, windows, inside-time limits, fixed-WB70
priority, Ticket coverage, optimizer model, Lark Base 12-column TSV and WFM CSV are unchanged.

## Changes in V11.4.9

### 1. Planner no longer freezes when choosing PU / shift
- Every rerun used to re-validate the whole roster pairwise: ~2.8 s per call, 3 calls for Morning
  (**~8–9 s on every click** with a 9.5k-row roster). Validation now groups rows by email/name
  (identical results, ~25 ms) and is cached once per published roster snapshot.
- Measured offline with the real 7–13 Dec roster, HLC Morning selected: **8.3–9.3 s → 0.08 s per rerun**.
- Image cache is keyed by Batch ID and only the selected Light/Dark theme is rendered.

### 2. Guards against generating / copying a plan for the wrong shift
- The planner **preselects the next shift to start** (Istanbul time) and warns when another shift is selected.
- The Generate button shows its context: `Generate breaks · HLC · 2026-12-11 · Mid · 29 moderators`.
- The result shows a banner: `Plan for: HLC · 11 Dec 2026 (Friday) · Mid · … · Batch …`.
- **Plan input fingerprint**: if the moderator table, any break rule, the selection or a published
  snapshot changes after Generate, the old plan is hidden and **Copy for Lark Base disappears**
  until a new plan is generated.

### 3. WB70 checks
- **Weekly WB70 Upload** now tests every matched fixed WB70 time against the default break rules
  and lists those that can never fit (with the reason), so WFM can correct the file before planning day.
  Publishing is not blocked. (7–13 Dec file: 3 of 82 fixed times fail; 8 fit only by relaxing Long/overlap rules.)
- **Break Planner** warns when the WB70 file assigns WB70 to someone who is not in the plan
  (that WB70 would otherwise silently become WB20).

### 4. Small fixes
- Access password with Turkish characters no longer crashes (`hmac.compare_digest` on non-ASCII str).
- Dates/times use Europe/Istanbul (Streamlit Cloud runs in UTC).
- "Fallback used" was shown for valid time-limited MILP plans; now: greedy fallback = warning,
  time-limit MILP plan = info, otherwise nothing.
- `MEDICAL`, `Tİ`, `YI` added to non-shift status codes (they were already not planned; this only removes warnings).
- One version constant (`APP_VERSION`) for title and sidebar. **Deployment guard**: the app stops with a clear
  message if `roster.py`, `optimizer.py` or `planning_guards.py` come from another release
  (the cause of the 11 Nov and 18 Nov production errors).

## Files
| File | Status |
|---|---|
| `app.py` | changed |
| `roster.py` | changed (fast validation, memoized parsers, status codes, `MODULE_VERSION`) |
| `optimizer.py` | changed (`SolverStatus` field, `MODULE_VERSION`; model unchanged) |
| `planning_guards.py` | **new** — must be uploaded together with `app.py` |
| `test_hotfix_v1149.py` | **new** |
| `wb70.py`, `exports.py`, `exclusions.py`, requirements, packages | unchanged from V11.4.8 |

## Deploy
1. Upload **all files** from this package to the GitHub repository root (including the new `planning_guards.py`).
2. Commit to the branch used by Streamlit Cloud and reboot the app.
3. Check the sidebar shows **V11.4.9**. If the app shows "Deployment mismatch", a file is missing or old.
4. Smoke test: Break Planner opens on the next shift → Generate → change one rule → plan is hidden →
   Generate again → Copy for Lark Base. Upload the weekly WB70 file and review the fixed-time check.

## Verification performed (offline)
- `test_hotfix_v1149.py`: all pass (version guard, Turkish password, next-shift cases incl. after midnight,
  fingerprint sensitivity, validation identical to V11.4.8 incl. order, WB70 checks, solver status).
- `test_quota_reads.py`, `test_wb70_core_limits.py`: pass. `test_manual_dark.py`: manual-add and
  mixed-Morning/Lark/WFM blocks pass; Plotly figure blocks could not run (Plotly not installed offline).
- Real-data run of `app.py` with a Streamlit stand-in and the 7–13 Dec roster/WB70 files:
  password gate, mismatch guard, next-shift preselection, Generate (HLC Mid, 29 moderators),
  plan hidden after rule/table change and shown again when reverted, WB70 upload check, roster page.
- **Not verified here**: the real Streamlit UI, Google Sheets publish/restore, Kaleido PNG rendering,
  browser clipboard → Lark paste. Check these on Streamlit Cloud after deploying.

---

# Previous release: V11.4.8 — Manual Add + Dark PNG exports

This is a consolidated GitHub-root source package based on V11.4.7. Keep Streamlit Secrets in the Streamlit dashboard (do **not** upload private credentials to GitHub).

## Changes in V11.4.8

### 1. Add a moderator manually to the selected date / PU / shift

Inside **Break Planner**, after selecting Date + PU + Shift, use **Manually add a moderator to this plan**.

- Enter the moderator's **full name**, **real email**, and **individual shift code**. These are mandatory for WFM CSV and Lark Base exports.
- For a combined Morning plan, choose actual hours (`0730-1630`, `0800-1700`, `0900-1800`) individually. Mid and Night use the selected group's code.
- The new person appears in the normal editable moderator table: Include, WB70, Ticket, fixed WB70 time and duration can be set there. If the published weekly WB70 workbook has an assignment for that name, it is automatically proposed.
- Additions and removals **only affect this browser session and this Date/PU/Shift**. They do not change the shared roster or Google Sheets. After add/remove, generate a **new** break plan before sharing.
- Duplicate moderator names, duplicate emails, invalid emails, unsupported shift codes, and the permanent excluded moderator are rejected.
- The manually added person is included in Full PU timetable, heatmap, WFM shift CSV and 12-column Lark Base Copy export once the plan is regenerated.

### 2. Dark export theme (no change to existing light V10 visuals)

The Generated Break Schedule includes separate **Light / Dark** radio choices for the full-PU timetable and concurrent-break heatmap. The PNG preview and download reflect the selected theme. The dark variant is computed **only when selected** (the app continues to use the same Plotly/Kaleido high-resolution export pipeline). Existing original light exports are unchanged.

## Files changed

- `app.py`: session-only add/remove controls, validations, export theme controls
- `exports.py`: two additional dark PNG generation functions; existing export functions unchanged

All other application modules and dependency files are unchanged from the consolidated V11.4.7 package. No change to optimizer rules, roster/WB70 persistence, Ticket coverage, WFM format, Lark Base TSV schema, or Secrets.

## Deploy

1. Extract this archive into the **root** of the GitHub repository (where `app.py` lives), replacing matching files. Do not upload `.pyc` or credentials.
2. Commit changes to the branch used by Streamlit Cloud.
3. Reboot/redeploy the Streamlit app.
4. Choose a date, PU and shift; test a manual addition then regenerate and verify the Lark Base/WFM exports.
5. Switch Full PU timetable and heatmap themes to **Dark** and test both PNG downloads.

## Verification performed

- Python syntax checks across all `.py` source files.
- `test_manual_dark.py`: temporary additions, duplicates/exclusions, mixed-Morning optimizer, 12-column Lark and WFM format, dark Plotly figure properties and text labels.
- `test_wb70_core_limits.py`: fixed-WB70 hard limits and existing shift defaults.
- `test_quota_reads.py`: Google Sheets read request batching and fail-closed behavior.
- The local runner has Chromium but lacks Kaleido, and external package installation is blocked. Therefore dark PNG **binary rendering could not be verified locally**. The app's pinned `kaleido==1.5.0` plus `packages.txt` Chromium remain in place. Verify the final PNG render on Streamlit Cloud.
