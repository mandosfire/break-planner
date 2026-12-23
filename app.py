"""Lark Break Planner V11 — shared shift-roster driven optimization.
- Upload/edit a common versioned Google Sheets roster; no break-plan calendar or saving.
- Dates earlier than 2026-11-04 are always excluded.
- Fixed 3 Short + 1 Meal + 1 WB20/WB70; optional Ticket coverage.
- Export full-PU imagery, break-times CSV, BW activity template, and Lark Base clipboard TSV.
"""
from __future__ import annotations
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from functools import lru_cache
from io import BytesIO
import base64
import hashlib
import hmac
import json
import re
import uuid

import numpy as np
import pandas as pd
import streamlit as st

from roster import (
    FLOOR_DATE, PUS, PU_SHEETS, ROSTER_HEADERS,
    affected_conflicts, canonical_shift, connection_check,
    load_roster, normalize_name, parse_shift_code, parse_workbook,
    person_identity, publish_roster, read_excel_date, restore_roster_version,
    shift_label, validate_roster, list_roster_versions,
    save_break_load, load_break_loads, save_bw_template, load_bw_templates,
)
from wb70 import (
    parse_wb70_workbook, load_wb70_plan, publish_wb70_plan,
    list_wb70_versions, restore_wb70_version, match_wb70,
)
from optimizer import TIME_STEP
from planning_core import (
    MORNING_SHIFT_CODES, selected_shift_codes, morning_group_label, shift_rule_defaults,
    resolve_clock, compute_breaks, neighbor_context, group_code_of,
)
from optimizer_v12 import ABS_MIN_INSIDE
from planning_core import HLC_INSIDE
from exports import (
    generate_timetable_png, generate_heatmap_png,
    generate_dark_timetable_png, generate_dark_heatmap_png, generate_csv,
    name_for,
)
from exclusions import is_excluded_moderator
import roster as _roster_module
import optimizer as _optimizer_module
import optimizer_v12 as _optimizer_v12_module
import planning_core as _planning_core_module
try:
    import activity_export as _activity_module
    from activity_export import ActivityTemplateError, export_file_name, fill_activity_template, template_emails, template_summary
except ImportError:  # reported clearly by the module-version guard below
    _activity_module = None
try:
    import planning_guards as _guards_module
    from planning_guards import (
        password_matches, istanbul_now, next_shift_target, plan_input_fingerprint,
        unmatched_wb70_for_plan, fixed_wb70_feasibility, GROUP_NAMES,
    )
except ImportError:  # reported clearly by the module-version guard below
    _guards_module = None

# V11.4.9: one version constant. The page title, sidebar and module guard use it.
APP_VERSION = "12.7"
# The Lark Base TSV/clipboard export is embedded here intentionally.
# It remains functional even when an older lark_base_export.py exists in GitHub.
# No Lark API calls, no person lookup, and no server-side clipboard.
HEADERS = ("Email", "Date", "PU", "Shift", "Break 1", "Break 2",
           "Break 3", "Break 4", "Break 5", "Batch ID", "Status", "Shift Code")
EMOJI_LABELS = {"Short": "☕ Short", "Meal": "🍽️ Meal", "WB20": "💙 Wellness", "WB70": "💙 Wellness"}
MORNING_CODES = frozenset(("0730-1630", "0800-1700", "0900-1800"))
EMAIL_PATTERN = re.compile(r"^[^\s@\t\r\n]+@[^\s@\t\r\n]+\.[^\s@\t\r\n]+$")


class LarkExportError(ValueError):
    """The generated plan is not safe to paste into Lark Base."""


def new_batch_id(selected_date: str, pu: str, shift: str) -> str:
    """Call once when a plan is generated. Keep the result in its payload."""
    date_text = date.fromisoformat(str(selected_date)).strftime("%Y%m%d")
    return f"{date_text}-{pu.upper()}-{shift.upper()}-{uuid.uuid4().hex[:12].upper()}"


def batch_id_from_payload(payload: dict) -> str:
    """Stable upgrade path for plans created before `batch_id` existed."""
    if payload.get("batch_id"):
        return str(payload["batch_id"])
    generated_at = str(payload.get("generated_at") or "")
    if not generated_at:
        raise LarkExportError("Batch ID bulunamadı. Lütfen planı yeniden oluşturun.")
    shift = _classify_shift(payload.get("shift_code", ""))
    identity = "|".join((str(payload.get("date")), str(payload.get("pu")),
                         str(payload.get("shift_code")), generated_at))
    suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12].upper()
    return f"{date.fromisoformat(str(payload['date'])).strftime('%Y%m%d')}-{str(payload['pu']).upper()}-{shift.upper()}-{suffix}"


def _classify_shift(code: str) -> str:
    """Whitelist the planner's actual shift groups; never guess a custom shift."""
    code = str(code or "").strip().upper().replace(" ", "").replace(":", "")
    if code in MORNING_CODES:
        return "Morning"
    if code == "1500-0000":
        return "Mid"
    if code == "2330-0800":
        return "Night"
    raise LarkExportError(
        f"'{code or 'unknown'}' vardiyası Morning, Mid veya Night olarak doğrulanamadı. "
        "Yanlış Lark Base kategorisi oluşturmamak için kopyalama durduruldu."
    )


def _clean_field(value: object, label: str) -> str:
    text = str(value if value is not None else "").strip()
    if any(char in text for char in ("\t", "\r", "\n", "\x00")):
        raise LarkExportError(f"{label} içinde TAB, satır sonu veya geçersiz karakter var.")
    return text


def _break_cell(row: dict, shift_date: date) -> str:
    kind = row["Resource"]
    if kind not in EMOJI_LABELS:
        raise LarkExportError(f"Bilinmeyen mola türü: {kind!r}")
    start, finish = row.get("Start"), row.get("Finish")
    if not isinstance(start, datetime) or not isinstance(finish, datetime) or finish <= start:
        raise LarkExportError("Mola başlangıç veya bitiş zamanı geçersiz.")
    prefix_start = start.strftime("%d/%m ") if start.date() != shift_date else ""
    # If the break itself crosses midnight, display both dates explicitly.
    prefix_end = finish.strftime("%d/%m ") if finish.date() != start.date() else ""
    return f"{EMOJI_LABELS[kind]} {prefix_start}{start:%H:%M}-{prefix_end}{finish:%H:%M}"


def build_lark_base_export(payload: dict) -> tuple[str, list[dict]]:
    """Return pure TSV (without header/trailing newline) and structured preview.

    Validation is fail-closed: no incomplete or ambiguously identified employee
    can be included. Unlike CSV, this uses literal TAB and LF delimiters only.
    """
    schedule = payload.get("schedule")
    if not schedule:
        raise LarkExportError("Oluşturulmuş bir mola planı bulunamadı.")
    try:
        selected_date = date.fromisoformat(str(payload["date"]))
    except (ValueError, TypeError, KeyError) as exc:
        raise LarkExportError("Planın vardiya başlangıç tarihi geçersiz.") from exc
    pu = _clean_field(payload.get("pu"), "PU")
    if pu not in ("HLC", "Agent", "Oncall", "KU", "AZ"):
        raise LarkExportError(f"Geçersiz PU: {pu!r}")
    shift = _classify_shift(payload.get("shift_code"))
    batch_id = _clean_field(batch_id_from_payload(payload), "Batch ID")

    by_name = defaultdict(list)
    for item in schedule:
        if is_excluded_moderator(item):
            raise LarkExportError("Hakan Kaçmaz bu planda bulunuyor. Hariç tutulmuş yeni bir plan oluşturun.")
        name = _clean_field(item.get("Name"), "Moderator adı")
        if not name:
            raise LarkExportError("İsimsiz mola kaydı bulundu.")
        by_name[name].append(item)

    seen_emails = {}
    rows = []
    for name in sorted(by_name, key=str.casefold):
        # Validate before sorting, otherwise a malformed start string mixed
        # with datetimes could raise TypeError and crash the Streamlit page.
        for entry in by_name[name]:
            start, finish = entry.get("Start"), entry.get("Finish")
            if not isinstance(start, datetime) or not isinstance(finish, datetime) or finish <= start:
                raise LarkExportError(f"{name}: mola başlangıç veya bitiş zamanı geçersiz.")
        breaks = sorted(by_name[name], key=lambda b: (b["Start"], b["Finish"]))
        if len(breaks) != 5:
            raise LarkExportError(f"{name}: 5 mola bekleniyor, {len(breaks)} bulundu. Kopyalama durduruldu.")
        emails = {_clean_field(b.get("Email", ""), f"{name} e-postası").casefold() for b in breaks}
        if len(emails) != 1 or not next(iter(emails)):
            raise LarkExportError(f"{name}: e-posta eksik veya molalar arasında farklı e-postalar var.")
        email = next(iter(emails))
        if not EMAIL_PATTERN.fullmatch(email):
            raise LarkExportError(f"{name}: geçersiz roster e-postası '{email}'.")
        if email in seen_emails:
            raise LarkExportError(f"Mükerrer e-posta: {email} ({seen_emails[email]} / {name}).")
        seen_emails[email] = name
        types = Counter(b.get("Resource") for b in breaks)
        if types not in (Counter({"Short": 3, "Meal": 1, "WB20": 1}),
                         Counter({"Short": 3, "Meal": 1, "WB70": 1})):
            raise LarkExportError(f"{name}: beklenen 3 Short + 1 Meal + 1 Wellness dağılımı bozuk ({dict(types)}).")
        seen_intervals = set()
        previous_end = None
        for b in breaks:
            start, end = b.get("Start"), b.get("Finish")
            if not isinstance(start, datetime) or not isinstance(end, datetime) or end <= start:
                raise LarkExportError(f"{name}: geçersiz mola zamanı.")
            if previous_end is not None and start < previous_end:
                raise LarkExportError(f"{name}: çakışan mola kayıtları var.")
            previous_end = end
            if (start, end, b["Resource"]) in seen_intervals:
                raise LarkExportError(f"{name}: mükerrer mola kaydı var.")
            seen_intervals.add((start, end, b["Resource"]))
            if b.get("ShiftStart") and isinstance(b["ShiftStart"], datetime) and b["ShiftStart"].date() != selected_date:
                raise LarkExportError(f"{name}: mola satırındaki vardiya başlangıç tarihi planla uyuşmuyor.")
        # Take Shift Code from this moderator's own roster-backed break rows,
        # never from the selected shift group (a Morning plan can mix codes).
        # Every row must carry the same supported individual code; fail closed
        # rather than silently filling missing or conflicting information.
        actual_codes = []
        for b in breaks:
            raw_code = _clean_field(b.get("ShiftCode"), f"{name} Shift Code")
            if not raw_code:
                raise LarkExportError(f"{name}: gerçek Shift Code eksik. Kopyalama durduruldu.")
            normalized_code = raw_code.upper().replace(" ", "").replace(":", "")
            actual_codes.append(normalized_code)
        if len(set(actual_codes)) != 1:
            raise LarkExportError(
                f"{name}: beş mola kaydında çelişen Shift Code değerleri var "
                f"({', '.join(sorted(set(actual_codes)))}). Kopyalama durduruldu."
            )
        actual_code = actual_codes[0]
        try:
            actual_shift = _classify_shift(actual_code)
        except LarkExportError as exc:
            raise LarkExportError(f"{name}: desteklenmeyen Shift Code '{actual_code}'. Kopyalama durduruldu.") from exc
        if actual_shift != shift:
            raise LarkExportError(
                f"{name}: gerçek Shift Code '{actual_code}' seçili {shift} grubu ile uyuşmuyor."
            )

        cells = [_break_cell(b, selected_date) for b in breaks]
        fields = [email, selected_date.isoformat(), pu, shift, *cells, batch_id, "Draft", actual_code]
        if len(fields) != len(HEADERS):
            raise AssertionError("Lark Base export schema changed unexpectedly.")
        fields = [_clean_field(value, f"{name} sütunu {i+1}") for i, value in enumerate(fields)]
        rows.append(dict(zip(HEADERS, fields)))
    if not rows:
        raise LarkExportError("Exporta dahil edilecek moderatör bulunamadı.")
    tsv = "\n".join("\t".join(row[key] for key in HEADERS) for row in rows)
    # Structural invariant: exactly 12 columns, one record per moderator.
    if len(tsv.splitlines()) != len(rows) or any(len(line.split("\t")) != 12 for line in tsv.splitlines()):
        raise AssertionError("TSV serialization failed 12-column invariant.")
    return tsv, rows


def clipboard_button_html(tsv: str, batch_id: str) -> str:
    """Browser-only Copy button for st.html(..., unsafe_allow_javascript=True).

    No iframe, no server-side clipboard, no file, and no Lark network calls.
    Encode the clipboard payload as base64 so it can never inject markup or JS.
    """
    encoded = base64.b64encode(tsv.encode("utf-8")).decode("ascii")
    safe_id = "lark-copy-" + hashlib.sha256(str(batch_id).encode("utf-8")).hexdigest()[:14]
    button_id = f"{safe_id}-button"
    status_id = f"{safe_id}-status"
    return f"""
<div id="{safe_id}" style="display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin:8px 0 14px;">
  <button id="{button_id}" type="button" style="background:#166534; color:white; border:0; border-radius:9px; padding:12px 20px; font:600 15px system-ui,sans-serif; cursor:pointer;">Copy for Lark Base</button>
  <span id="{status_id}" role="status" aria-live="polite" style="font:14px system-ui,sans-serif;color:#475569;">Yalnızca tarayıcınızın panosuna kopyalanır.</span>
</div>
<script>
(() => {{
  const button = document.getElementById({button_id!r});
  const status = document.getElementById({status_id!r});
  if (!button || !status || button.dataset.larkBound === 'yes') return;
  button.dataset.larkBound = 'yes';
  const bytes = Uint8Array.from(atob({encoded!r}), c => c.charCodeAt(0));
  const tsv = new TextDecoder('utf-8').decode(bytes);
  button.addEventListener('click', async () => {{
    button.disabled = true;
    status.style.color = '#475569';
    status.textContent = 'Kopyalanıyor…';
    let copied = false;
    let failure = '';
    try {{
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard API kullanılamıyor');
      await navigator.clipboard.writeText(tsv);
      copied = true;
    }} catch (e) {{
      failure = e?.message || 'Clipboard erişimi reddedildi';
      // Legacy fallback runs on the same user click; verify actual copy result.
      try {{
        const area = document.createElement('textarea');
        area.value = tsv;
        area.setAttribute('readonly', '');
        area.setAttribute('aria-hidden', 'true');
        area.style.position = 'fixed';
        area.style.left = '-9999px';
        document.body.appendChild(area);
        area.focus();
        area.select();
        copied = document.execCommand('copy') === true;
        area.remove();
      }} catch (fallbackError) {{
        failure = fallbackError?.message || failure;
      }}
    }}
    if (copied) {{
      status.style.color = '#166534';
      status.textContent = '✓ Panoya kopyalandı! Lark Base’de ilk boş Email hücresine yapıştırabilirsiniz.';
    }} else {{
      status.style.color = '#b91c1c';
      status.textContent = 'Kopyalama başarısız. Tarayıcının pano iznini kontrol edin: ' + failure;
    }}
    button.disabled = false;
  }});
}})();
</script>"""



st.set_page_config(page_title=f"Live Break Planner · V{APP_VERSION}", page_icon="🗓️",layout="wide")

# V11.4.9: refuse to run when the deployed files come from different releases
# (the cause of the 11 Nov and 18 Nov 2026 production errors).
_module_versions = {
    "roster.py": getattr(_roster_module, "MODULE_VERSION", "missing"),
    "optimizer.py": getattr(_optimizer_module, "MODULE_VERSION", "missing"),
    "optimizer_v12.py": getattr(_optimizer_v12_module, "MODULE_VERSION", "missing"),
    "planning_core.py": getattr(_planning_core_module, "MODULE_VERSION", "missing"),
    "activity_export.py": getattr(_activity_module, "MODULE_VERSION", "missing") if _activity_module else "missing file",
    "planning_guards.py": getattr(_guards_module, "MODULE_VERSION", "missing") if _guards_module else "missing file",
}
_mismatched = {name: ver for name, ver in _module_versions.items() if ver != APP_VERSION}
if _mismatched:
    st.error(
        f"Deployment mismatch: app.py is V{APP_VERSION} but these files are not: "
        + ", ".join(f"{name} ({ver})" for name, ver in _mismatched.items())
        + ". Upload ALL files from the same release package to GitHub, then reboot the app."
    )
    st.stop()

st.markdown("""<style>
.block-container {padding-top: 1.2rem; max-width: 1700px;}
[data-testid="stMetric"] {background: #f1f6fa; border: 1px solid #d8e4ed; padding: 14px 18px; border-radius: 10px;}
</style>""",unsafe_allow_html=True)


def settings_secret(key,default=""):
    try:return st.secrets.get("break_planner",{}).get(key,default)
    except Exception:return default


def access_gate():
    access_password=str(settings_secret("access_password", "") or "")
    if not access_password:
        return
    if st.session_state.get("authenticated",False):return
    st.title("Live Break Planner — team access")
    code=st.text_input("Team access password",type="password")
    if st.button("Unlock planner",type="primary"):
        if password_matches(code,access_password):  # V11.4.9: works with Turkish characters
            st.session_state.authenticated=True
            st.rerun()
        else: st.error("Incorrect access password.")
    st.stop()


access_gate()

st.sidebar.title("LIVE BREAK PLANNER")
page=st.sidebar.radio("Workspace",["Break Planner","Shift Schedule Management","Weekly WB70 Upload","BW Activity Template","Storage & Help"],index=0)
st.sidebar.caption(f"V{APP_VERSION} · Roster-driven · Break plans are never uploaded to the site")


@st.cache_data(ttl=300,show_spinner=False)
def cached_roster():
    return load_roster()

@st.cache_data(ttl=300,show_spinner=False)
def cached_wb70():
    return load_wb70_plan()


@st.cache_data(ttl=300, show_spinner=False)
def cached_roster_versions():
    return list_roster_versions()


@st.cache_data(ttl=300, show_spinner=False)
def cached_wb70_versions():
    return list_wb70_versions()


@st.cache_data(ttl=300, show_spinner=False)
def cached_connection_check():
    return connection_check()


@st.cache_data(ttl=120, show_spinner=False)
def cached_bw_templates():
    """V12.6: BW activity templates shared by all TLs, newest first."""
    return load_bw_templates()


@st.cache_data(ttl=120, show_spinner=False)
def cached_break_loads():
    """V12: anonymous break counts of earlier plans (for neighbouring shifts)."""
    return load_break_loads()


@st.cache_data(ttl=300, show_spinner=False, max_entries=4)
def cached_roster_issues(snapshot_id, _rows):
    """V11.4.9: validate the published roster once per snapshot, not on every rerun."""
    return validate_roster(_rows)


def load_remote_or_error():
    try:
        result = cached_roster()
        st.session_state["roster_load_failed"] = False
        return result
    except Exception as exc:
        st.session_state["roster_load_failed"] = True
        if "429" in str(exc) or "quota" in str(exc).lower():
            st.error("Google Sheets okuma kotası geçici olarak doldu (429). Yaklaşık 1 dakika bekleyip sayfayı bir kez yenileyin. Roster verileri silinmedi.")
        else:
            st.error(f"Shared roster is unavailable: {exc}")
            st.info("Check the existing private Google Sheets connection in Storage & Help. Generated break schedules are not saved in Google Sheets.")
        return [], {"snapshot_id":"","record_count":0}


def purge_caches():
    cached_roster.clear()
    cached_wb70.clear()
    cached_roster_versions.clear()
    cached_wb70_versions.clear()
    cached_connection_check.clear()
    cached_roster_issues.clear()
    cached_break_loads.clear()
    cached_bw_templates.clear()


def apply_draft_subset(all_rows,original_subset,edited):
    original_ids={str(x["record_id"]) for x in original_subset}
    merged=[dict(r) for r in all_rows if str(r.get("record_id")) not in original_ids]
    for _,entry in edited.iterrows():
        def cell_text(k):
            raw=entry.get(k, "")
            return "" if pd.isna(raw) else str(raw).strip()
        data={k:cell_text(k) for k in ("date","pu","name","email","wd_id","iex_id","shift_code","source_sheet","source_row","record_id")}
        if not data["name"] and not data["shift_code"]:
            continue
        if not data["record_id"]:data["record_id"]=uuid.uuid4().hex
        if not data["source_sheet"]:data["source_sheet"]="Manual correction"
        if not data["source_row"]:data["source_row"]="App"
        data["shift_code"]=canonical_shift(data["shift_code"]) or data["shift_code"].upper()
        merged.append(data)
    return sorted(merged,key=lambda x:(x.get("date", ""),x.get("pu", ""),x.get("name", "").casefold()))


def editor_frame(records):
    if not records:
        return pd.DataFrame(columns=["date","pu","name","email","wd_id","iex_id","shift_code","source_sheet","source_row","record_id"])
    return pd.DataFrame([{k:str(row.get(k, "") or "") for k in ("date","pu","name","email","wd_id","iex_id","shift_code","source_sheet","source_row","record_id")} for row in records])


def render_roster_editor(rows,label,button_text,key_prefix,on_apply):
    st.markdown(f"#### {label}")
    dates=sorted({r["date"] for r in rows if r.get("date") and read_excel_date(r.get("date")) and read_excel_date(r.get("date"))>=FLOOR_DATE})
    if not dates:
        st.info("No roster entries to edit.")
        return
    issues=validate_roster(rows)
    conflict_dates=sorted({i["Date"] for i in issues if i["Severity"]=="Error" and i["Date"] in dates})
    if conflict_dates:
        st.caption(f"Conflicting dates: {', '.join(conflict_dates[:16])}")
    cols=st.columns([2,2,1])
    with cols[0]:
        chosen=st.selectbox("Date to edit",dates,index=dates.index(conflict_dates[0]) if conflict_dates and conflict_dates[0] in dates else 0,key=key_prefix+"_date")
    with cols[1]:
        pu=st.selectbox("Power Unit",["All PUs"]+PUS,key=key_prefix+"_pu")
    with cols[2]:
        st.metric("Rows in selected view",sum(1 for r in rows if r.get("date")==chosen and (pu=="All PUs" or r.get("pu")==pu)))
    subset=[r for r in rows if r.get("date")==chosen and (pu=="All PUs" or r.get("pu")==pu)]
    columns={
        "date":st.column_config.TextColumn("Date YYYY-MM-DD",help="Hard cut-off: no earlier than 2026-11-04"),
        "pu":st.column_config.SelectboxColumn("PU",options=PUS,required=True),
        "name":st.column_config.TextColumn("Moderator name",required=True),
        "email":st.column_config.TextColumn("Email"),
        "wd_id":st.column_config.TextColumn("WD ID"),
        "iex_id":st.column_config.TextColumn("IEX ID"),
        "shift_code":st.column_config.TextColumn("Shift or status",help="Examples: 0730-1630, 1500-0000, 2330-0800, 0800-1700, OFF, ATT, ML"),
        "source_sheet":None,
        "source_row":None,
        "record_id":None,
    }
    st.caption("Edit shift times, move a moderator to another PU, set OFF, or delete a duplicate row. Changes are not shared until saved or published. Add rows with + at the bottom.")
    with st.form(key=f"{key_prefix}_editor_{chosen}_{pu}"):
        updated=st.data_editor(editor_frame(subset),num_rows="dynamic",width="stretch",hide_index=True,column_config=columns,disabled=["source_sheet","source_row","record_id"],key=f"{key_prefix}_grid_{chosen}_{pu}")
        apply=st.form_submit_button(button_text,type="primary")
    if apply:
        new_rows=apply_draft_subset(rows,subset,updated)
        invalids=[i for i in validate_roster(new_rows) if i["Severity"]=="Error" and (i["Issue"] in ("Invalid/out-of-scope date","Unrecognized Power Unit","Missing moderator name"))]
        if invalids:
            st.error(f"Fix invalid date, PU or name values first. First issue: {invalids[0]}")
        else:
            on_apply(new_rows)


def render_issues(rows,heading="Roster validation"):
    issues=validate_roster(rows)
    blockers=[i for i in issues if i["Severity"]=="Error"]
    notices=[i for i in issues if i["Severity"]=="Warning"]
    st.markdown(f"### {heading}")
    if not issues:
        st.success("No conflicts or data-quality issues found.")
    else:
        a,b=st.columns(2)
        with a: st.metric("Active assignment conflicts/errors",len(blockers))
        with b: st.metric("Other warnings",len(notices))
        st.dataframe(pd.DataFrame(issues),width="stretch",hide_index=True,height=min(520,65+len(issues)*37))
        if blockers: st.warning("Active duplicates can be published for shared review, but affected shifts are BLOCKED from break generation until corrected.")
    return issues


def date_options(rows):
    return sorted({str(r["date"]) for r in rows if str(r.get("date", ""))>="2026-11-04"})


def merged_upload(existing,new_rows,report):
    cover=set()
    for entry in report:
        if not entry["Dates"]:continue
        start=date.fromisoformat(entry["First date"]);end=date.fromisoformat(entry["Last date"])
        day=start
        while day<=end:
            cover.add((entry["PU"],day.isoformat()))
            day+=timedelta(days=1)
    remaining=[dict(r) for r in existing if (r.get("pu"),r.get("date")) not in cover]
    return sorted(remaining+new_rows,key=lambda r:(r.get("date", ""),r.get("pu", ""),r.get("name", "").casefold()))


def schedule_management():
    st.title("Shift Schedule Management")
    st.caption("Five fixed source worksheets → Agent / Oncall / HLC / KU / AZ. Only 2026-11-04 onward is imported. Edits and imports are shared through Google Sheets.")
    with st.expander("Official Power Unit worksheet mapping",expanded=False):
        st.table(pd.DataFrame([{"Excel worksheet":k,"Power Unit":v} for k,v in PU_SHEETS.items()]))
    current,meta=load_remote_or_error()
    if current:
        st.success(f"Shared roster: {len(current):,} assignments · snapshot {str(meta.get('snapshot_id',''))[:12]} · last published {meta.get('created_at','—')}")
    elif not st.session_state.get("roster_load_failed", False):
        st.info("No shared roster is published yet. Upload a workbook, review it, then publish.")
    st.divider()
    st.markdown("### Upload revised operation shift schedule")
    uploader=st.text_input("Uploaded / edited by",key="roster_uploader",placeholder="WFM name or initials")
    uploaded=st.file_uploader("Upload the Live Shift Schedule Excel file (.xlsx)",type=["xlsx"],key="roster_file")
    if uploaded:
        filebytes=uploaded.getvalue()
        fingerprint=hashlib.sha256(filebytes).hexdigest()
        if fingerprint==st.session_state.get("last_published_upload_fingerprint") and "draft_roster" not in st.session_state:
            st.caption("This exact workbook has already been published during this browser session.")
            if st.button("Re-import this same workbook for another correction",key="reimport_same_file"):
                st.session_state.pop("last_published_upload_fingerprint",None)
                st.rerun()
        if fingerprint not in (st.session_state.get("uploaded_fingerprint"),st.session_state.get("last_published_upload_fingerprint")):
            try:
                imported,report=parse_workbook(filebytes)
                st.session_state["draft_roster"]=merged_upload(current,imported,report)
                st.session_state["upload_report"]=report
                st.session_state["uploaded_fingerprint"]=fingerprint
                st.session_state["draft_based_on"]=str(meta.get("snapshot_id",""))
                st.session_state["draft_uploaded_name"]=uploaded.name
            except Exception as exc:
                st.error(f"Import failed: {exc}")
    if "draft_roster" in st.session_state:
        draft=st.session_state["draft_roster"]
        st.markdown("#### Import preview")
        if st.session_state.get("upload_report"):
            st.dataframe(pd.DataFrame(st.session_state["upload_report"]),width="stretch",hide_index=True)
        st.metric("Total assignments in proposed shared roster",len(draft))
        issues=render_issues(draft,"Draft validation")
        def apply_draft(merged):
            st.session_state["draft_roster"]=merged
            st.success("Draft edits applied. Other dates/PUs are preserved. Publish when ready.")
            st.rerun()
        render_roster_editor(draft,"Edit uploaded draft before publishing","Apply draft edits","draft",apply_draft)
        errs=sum(i["Severity"]=="Error" for i in issues)
        acknowledge=True
        if errs:
            acknowledge=st.checkbox("I understand unresolved active duplicates will block break generation for affected shifts.",key="draft_acknowledge")
        if st.button("Publish this roster for the whole team",type="primary",disabled=not acknowledge,key="publish_draft"):
            try:
                saved=publish_roster(draft,uploader,description=f"Excel import: {st.session_state.get('draft_uploaded_name','shift schedule')}",expected_snapshot=st.session_state.get("draft_based_on"))
                st.session_state["last_published_upload_fingerprint"] = st.session_state.get("uploaded_fingerprint")
                for field in ("draft_roster","upload_report","uploaded_fingerprint","draft_based_on","draft_uploaded_name"):
                    st.session_state.pop(field,None)
                purge_caches()
                st.success(f"Published {saved['record_count']:,} roster assignments for every website user.")
                st.rerun()
            except Exception as exc: st.error(f"Cannot publish: {exc}")
    st.divider()
    if current:
        render_issues(current,"Current shared roster validation")
        def apply_live(merged):
            try:
                saved=publish_roster(merged,uploader,description="Correction in shared roster editor",expected_snapshot=str(meta.get("snapshot_id", "")))
                purge_caches()
                st.success(f"Saved and published new roster revision {saved['snapshot_id'][:12]} ({len(merged):,} assignments).")
                st.rerun()
            except Exception as exc:st.error(f"Could not save roster edits: {exc}")
        render_roster_editor(current,"Edit current shared roster","Save roster corrections","live",apply_live)
        with st.expander("Roster revision history / restore",expanded=False):
            st.caption("The app never deletes previously published roster snapshots. Restoring a snapshot changes which roster is active; it does NOT restore or save break plans.")
            try:
                versions=cached_roster_versions()
                if versions:
                    st.dataframe(pd.DataFrame(versions).tail(20),width="stretch",hide_index=True)
                    choices=[str(v["snapshot_id"]) for v in reversed(versions)]
                    restore_id=st.selectbox("Choose roster version",choices,format_func=lambda sid:next((f"{v['created_at']} · {v['uploaded_by']} · {v['record_count']} assignments ({sid[:10]})" for v in versions if str(v['snapshot_id'])==sid),sid))
                    if st.button("Restore selected shared roster version"):
                        if not uploader.strip():st.error("Enter uploader name above to restore.")
                        else:
                            restore_roster_version(restore_id,uploader)
                            purge_caches();st.rerun()
            except Exception as exc:st.error(f"Cannot load revisions: {exc}")


def weekly_wb70_management():
    st.title("Weekly WB70 Upload")
    st.caption("Upload the weekly WB70 workbook once for all planners. Names are matched against the published shift roster at planning time. Uploaded assignments are stored in versioned Google Sheets snapshots, not as generated break schedules.")
    try:
        current, meta = cached_wb70()
    except Exception as exc:
        if "429" in str(exc) or "quota" in str(exc).lower():
            st.error("Google Sheets okuma kotası geçici olarak doldu (429). Yaklaşık 1 dakika bekleyip sayfayı bir kez yenileyin.")
        else:
            st.error(f"Cannot load shared WB70 assignments: {exc}")
        return
    if current:
        st.success(f"Active WB70 plan: {len(current)} assignments · version {str(meta.get('snapshot_id',''))[:12]}")
    else:
        st.info("No weekly WB70 file has been published yet. Unlisted moderators default to WB20.")
    uploader = st.text_input("Uploaded by (WFM name or initials)", key="wb70_uploader")
    uploaded = st.file_uploader("Upload weekly WB70 Excel workbook (.xlsx)", type=["xlsx"], key="weekly_wb70_file")
    if uploaded is not None:
        try:
            raw = uploaded.getvalue()
            fingerprint = hashlib.sha256(raw).hexdigest()
            entries, coverage, report = parse_wb70_workbook(raw)
            st.dataframe(pd.DataFrame(report), width="stretch", hide_index=True)
            st.caption(f"{len(entries)} WB70 assignments across {len(coverage)} date/PU combinations. Existing assignments outside these dates/PUs are preserved. Empty days in uploaded sheets clear earlier WB70 assignments for that day and PU.")
            st.dataframe(pd.DataFrame(entries), width="stretch", hide_index=True)
            roster, _ = load_remote_or_error()
            unmatched = []
            valid_roster = {(r['date'], r['pu'], normalize_name(r['name'])): r for r in roster}
            for e in entries:
                found = valid_roster.get((e['date'], e['pu'], normalize_name(e['name'])))
                if not found:
                    unmatched.append(e)
                else:
                    code = canonical_shift(found.get('shift_code'))
                    actual_shift = ('Morning' if code in MORNING_SHIFT_CODES else
                                    'Mid' if code == '1500-0000' else
                                    'Night' if code == '2330-0800' else 'Custom')
                    if actual_shift != e['shift']:
                        unmatched.append(e)
            if unmatched:
                st.warning(f"{len(unmatched)} entries do not currently match a moderator and shift in the shared roster. They are still imported, but will not auto-apply unless the roster is corrected.")
                st.dataframe(pd.DataFrame(unmatched), width="stretch", hide_index=True)
            # V11.4.9: find fixed WB70 times that can never fit the default rules,
            # so WFM can fix the file now instead of the plan failing on the day.
            with st.spinner("Checking fixed WB70 (Team Meeting) times against the default break rules..."):
                wb70_unfixable, wb70_relaxed, wb70_checked = fixed_wb70_feasibility(entries, roster, shift_rule_defaults)
            if wb70_unfixable:
                st.error(
                    f"{len(wb70_unfixable)} of {wb70_checked} fixed WB70 times can NOT be planned, even with relaxation "
                    f"(nobody may work less than {ABS_MIN_INSIDE} minutes between breaks). Correct these times; "
                    "the planner will stop for those shifts."
                )
                st.dataframe(pd.DataFrame(wb70_unfixable), width="stretch", hide_index=True)
            if wb70_relaxed:
                st.warning(
                    f"{len(wb70_relaxed)} fixed WB70 time(s) do not fit the default rules. The meeting stays fixed and the "
                    "planner relaxes ONLY that person's limits, as listed:"
                )
                st.dataframe(pd.DataFrame(wb70_relaxed), width="stretch", hide_index=True)
            if wb70_checked and not wb70_unfixable and not wb70_relaxed:
                st.success(f"All {wb70_checked} matched fixed WB70 times fit the default break rules.")
            if fingerprint == st.session_state.get('wb70_last_published'):
                st.info('This exact file has already been published during this browser session.')
            elif st.button('Publish weekly WB70 assignments', type='primary'):
                outcome = publish_wb70_plan(entries, coverage, uploader, expected_snapshot=str(meta.get('snapshot_id','')))
                st.session_state['wb70_last_published'] = fingerprint
                purge_caches()
                st.success(f"Published {outcome['record_count']} current WB70 assignments.")
                st.rerun()
        except Exception as exc:
            st.error(f"WB70 upload error: {exc}")
    with st.expander("WB70 publication history / restore", expanded=False):
        try:
            revisions = cached_wb70_versions()
            if revisions:
                st.dataframe(pd.DataFrame(revisions).tail(20), width="stretch", hide_index=True)
                ids = [str(v['snapshot_id']) for v in reversed(revisions)]
                chosen = st.selectbox('Published WB70 version', ids, key='wb70_restore')
                if st.button('Restore WB70 version'):
                    if not uploader.strip():
                        st.error('Enter uploader name before restoring.')
                    else:
                        restore_wb70_version(chosen, uploader)
                        purge_caches()
                        st.rerun()
        except Exception as exc:
            st.error(f'Cannot read WB70 revision history: {exc}')












def display_generated(payload):
    if any(is_excluded_moderator(entry) for entry in payload.get("schedule", [])):
        st.error("Bu plan kalıcı olarak hariç tutulan bir moderatörü içeriyor. Devam etmeden planı yeniden oluşturun.")
        return
    st.markdown("### Generated break schedule")
    # V11.4.9: always show exactly which shift this plan belongs to.
    plan_day = date.fromisoformat(str(payload["date"]))
    st.success(
        f"**Plan for: {payload['pu']} · {plan_day:%d %b %Y} ({plan_day:%A}) · {payload['shift_label']} · "
        f"{len({b['Name'] for b in payload['schedule']})} moderators** · generated {str(payload.get('generated_at',''))[11:16]} · "
        f"Batch {payload.get('batch_id','—')}"
    )
    if payload.get("engine") == "v12":
        info=st.columns(4)
        with info[0]:st.metric("Lowest working headcount (any 5 min)",payload["min_working"],
                               help="Moderators working the queue in the worst 5 minutes, including neighbouring shifts on this PU.")
        ceiling = payload.get("working_ceiling")
        with info[1]:st.metric("Best possible with these rules", ceiling if ceiling is not None else "—",
                               help="Proven upper limit for the lowest headcount. Equal to the plan = no better plan exists.")
        with info[2]:st.metric("Peak concurrent breaks (this plan)",payload["peak_concurrent"])
        with info[3]:st.metric("Ticket moderators",payload["tickets"])
        if payload.get("neighbor_summary"):
            with st.expander("Neighbouring shifts counted on this PU", expanded=False):
                st.dataframe(pd.DataFrame(payload["neighbor_summary"]), width="stretch", hide_index=True)
    else:
        info=st.columns(4)
        with info[0]:st.metric("Moderators",len({b["Name"] for b in payload["schedule"]}))
        with info[1]:st.metric("Peak concurrent breaks",payload["peak_concurrent"])
        with info[2]:st.metric("Peak simultaneous WB70s",payload["peak_wb70"])
        with info[3]:st.metric("Ticket moderators",payload["tickets"])
    if payload.get("solver_status") == "greedy" or (payload["used_fallback"] and "solver_status" not in payload):
        st.warning("The optimizer found no MILP solution in time, so the rule-checked greedy fallback plan is shown. Regenerating may give a smoother plan.")
    elif payload.get("solver_status") == "time_limit_incumbent" and not (
            payload.get("engine") == "v12" and payload.get("working_ceiling") is not None
            and payload.get("min_working") == payload.get("working_ceiling")):
        st.info("The optimizer reached its time limit; the best plan it found is shown. All rules are still checked.")
    if payload.get("engine") == "v12":
        st.caption(f"V12 headcount engine: every 5 minutes as many moderators as possible work the queue. Fixed WB70 (Team Meeting) "
                   f"never moves; if it cannot fit, only that person's limits are relaxed and nobody works less than {ABS_MIN_INSIDE} minutes "
                   "between breaks. Only anonymous break counts are saved for the next shift's planner.")
        if payload.get("wb70_in_meal_window") or payload.get("wb70_meal_window_missed"):
            st.caption(f"WB70 inside the Meal window: {payload.get('wb70_in_meal_window', 0)} moderator(s) (non-fixed WB70, all PUs except HLC).")
        if payload.get("wb70_meal_window_missed"):
            st.info("WB70 could not be placed inside the Meal window for: " + ", ".join(payload["wb70_meal_window_missed"])
                    + ". Their WB70 was placed where their break rules allow.")
        if payload.get("relaxations"):
            st.warning("Fixed WB70 (Team Meeting) did not fit the rules for these moderators; their limits were relaxed:")
            st.dataframe(pd.DataFrame(payload["relaxations"]), width="stretch", hide_index=True)
    else:
        st.caption("All moderators, including those with fixed WB70, must satisfy the selected break window and inside-time limits. Fixed WB70 stays at its assigned time; the secondary Long rule may be relaxed if needed. Generated plans remain in this browser session only.")
    if payload.get("wb70_priority_overrides") and payload.get("engine") != "v12":
        st.warning("Fixed WB70 required relaxing the secondary Long rule (never inside-time or break-window limits) for: " + ", ".join(payload["wb70_priority_overrides"]))
    if payload.get("wb70_ticket_coverage_exception"):
        st.warning("Fixed WB70 assignments create unavoidable periods without Ticket Moderator coverage. Review these assignments before use.")
    cache=st.session_state.get("result_exports")
    # V11.4.9: key the image cache by Batch ID (unique per generation) and render
    # only the theme that is actually selected below (no forced Light pre-render).
    export_key = payload.get("batch_id") or payload["generated_at"]
    if not cache or cache.get("timestamp") != export_key:
        cache={"timestamp":export_key}
        st.session_state["result_exports"]=cache
    st.markdown("#### Full Power Unit timetable")
    timetable_theme = st.radio("Timetable theme", ["Light", "Dark"], horizontal=True,
                               key="timetable_export_theme_v1148")
    timetable_key = "timetable" if timetable_theme == "Light" else "timetable_dark"
    if timetable_key not in cache and timetable_key + "_error" not in cache:
        with st.spinner(f"Rendering {timetable_theme.lower()} timetable PNG..."):
            try:
                cache[timetable_key] = (generate_dark_timetable_png(payload) if timetable_theme == "Dark"
                                        else generate_timetable_png(payload))
            except Exception as exc:
                cache[timetable_key + "_error"] = str(exc)
    if cache.get(timetable_key):
        st.image(cache[timetable_key], width="stretch")
        st.download_button(f"Download full PU timetable PNG ({timetable_theme})",
                           data=cache[timetable_key],
                           file_name=name_for("Timetable_Dark" if timetable_theme == "Dark" else "Timetable",payload),
                           mime="image/png",type="primary")
    else:
        st.error(f"Timetable PNG could not be rendered: {cache.get(timetable_key + '_error', 'Unknown error')}")
    st.markdown("#### Concurrent-break heatmap")
    heatmap_theme = st.radio("Heatmap theme", ["Light", "Dark"], horizontal=True,
                             key="heatmap_export_theme_v1148")
    heatmap_key = "heatmap" if heatmap_theme == "Light" else "heatmap_dark"
    if heatmap_key not in cache and heatmap_key + "_error" not in cache:
        with st.spinner(f"Rendering {heatmap_theme.lower()} heatmap PNG..."):
            try:
                cache[heatmap_key] = (generate_dark_heatmap_png(payload) if heatmap_theme == "Dark"
                                      else generate_heatmap_png(payload))
            except Exception as exc:
                cache[heatmap_key + "_error"] = str(exc)
    if cache.get(heatmap_key):
        st.image(cache[heatmap_key],width="stretch")
        st.download_button(f"Download 5-minute heatmap PNG ({heatmap_theme})",
                           data=cache[heatmap_key],
                           file_name=name_for("Concurrent_Breaks_Dark" if heatmap_theme == "Dark" else "Concurrent_Breaks",payload),
                           mime="image/png")
    else:
        st.error(f"Heatmap PNG could not be rendered: {cache.get(heatmap_key + '_error', 'Unknown error')}")
    if cache.get(timetable_key + "_error") or cache.get(heatmap_key + "_error"):  # V11.4.9: Dark too
        if st.button("Retry PNG rendering",key="retry_png_render"):
            st.session_state.pop("result_exports",None)
            st.rerun()
    with st.expander("Exact break times — searchable",expanded=False):
        display=pd.DataFrame([{"Moderator":b["Name"],"Break":b["Resource"],"Start":b["Start"].strftime("%H:%M"),"End":b["Finish"].strftime("%H:%M"),"Ticket":b["TicketModerator"]} for b in sorted(payload["schedule"],key=lambda x:(x["Name"].casefold(),x["Start"]))])
        st.dataframe(display,width="stretch",hide_index=True)
        st.download_button("Download break times CSV",data=generate_csv(payload),file_name=name_for("Break_Times",payload,"csv"),mime="text/csv")
    render_activity_export(payload)
    st.markdown("#### Lark Base Export")
    try:
        lark_tsv, lark_rows = build_lark_base_export(payload)
    except LarkExportError as exc:
        st.warning(f"Lark Base kopyalama kullanılamıyor: {exc}")
    else:
        st.caption(f"{len(lark_rows)} moderatör · 12 sütun · başlıksız TAB-ayrılmış veri · Status: Draft")
        with st.expander("Lark Base önizlemesi (ilk 3 moderatör)", expanded=False):
            st.table(pd.DataFrame([{
                "Email": r["Email"], "Date": r["Date"], "PU": r["PU"],
                "Shift": r["Shift"], "Break 1": r["Break 1"],
                "Batch ID": r["Batch ID"], "Status": r["Status"],
                "Shift Code": r["Shift Code"]
            } for r in lark_rows[:3]]))
        st.html(
            clipboard_button_html(lark_tsv, lark_rows[0]["Batch ID"]),
            unsafe_allow_javascript=True,
        )
    with st.expander("Working headcount over the shift" if payload.get("engine") == "v12" else "Operational pressure used for optimization"):
        st.line_chart(payload["pressure_summary"].set_index("Time"),height=230)
        if payload.get("engine") == "v12":
            st.caption("Working = this shift's moderators on duty + neighbouring shifts' moderators working − breaks.")
        else:
            st.caption("Night volume is treated as uniform. Morning/Mid overlap receives relative pressure 0.50 between 15:00–16:30.")



def bw_dates_label(dates):
    days = sorted(date.fromisoformat(d) for d in dates)
    return f"{days[0]:%d %b}" if len(days) == 1 else f"{days[0]:%d %b} – {days[-1]:%d %b}"


def render_bw_template_upload(key):
    """V12.6: one upload, shared by every TL through the private Google Sheet.

    Returns True when a new template was accepted in this run.
    """
    uploaded = st.file_uploader("BW activity template (.xlsx)", type=["xlsx"], key=key)
    if uploaded is None:
        return False
    content = uploaded.getvalue()
    digest = hashlib.sha256(content).hexdigest()
    if st.session_state.get("bw_template_saved") == digest:
        return False
    try:
        people, dates = template_summary(content)
    except ActivityTemplateError as exc:
        st.error(str(exc))
        return False
    st.session_state["bw_template_saved"] = digest      # handled once, also when saving fails
    try:
        with st.spinner("Saving the BW template for all TLs..."):
            save_bw_template(uploaded.name, content, dates, istanbul_now().isoformat(timespec="seconds"))
    except Exception as exc:
        # Still usable in this browser session.
        st.session_state["bw_template_local"] = {"file_name": uploaded.name, "dates": dates, "content": content,
                                                 "uploaded_at": istanbul_now().isoformat(timespec="seconds"),
                                                 "error": str(exc)}
        return True
    st.session_state.pop("bw_template_local", None)
    cached_bw_templates.clear()
    st.success(f"Saved for all TLs: {bw_dates_label(dates)}, {people} moderators.")
    return True


def available_bw_templates():
    local = st.session_state.get("bw_template_local")
    if local:
        st.error(f"The uploaded template could not be saved for the other TLs ({local['error']}). It works in this browser session only.")
    try:
        shared = cached_bw_templates()
    except Exception as exc:
        shared = []
        st.warning(f"Saved BW templates could not be read: {exc}")
    return ([local] if local else []) + shared


def bw_template_management():
    st.title("BW Activity Template")
    st.markdown("Upload the empty activity template from BW **once for one or two weeks**: in BW choose the full date range and "
                "**all LIVE departments**, download the template and drop it here. Every TL can then use **Activity Export** "
                "with one click. BW creates a new Roster ID for each person and day, so the site cannot make these IDs itself.")
    render_bw_template_upload("bw_template_page")
    templates = available_bw_templates()
    if templates:
        st.markdown("#### Saved templates")
        st.dataframe(pd.DataFrame([{"Dates": bw_dates_label(t["dates"]), "Uploaded": t["uploaded_at"][:16].replace("T", " "),
                                    "File": t["file_name"]} for t in templates]), width="stretch", hide_index=True)
    else:
        st.info("No BW template is saved yet.")
    st.caption("Roster IDs stay valid when a shift changes. Upload again only when Activity Export lists people whose shift changed or who are new.")


def render_activity_export(payload):
    """V12.5–12.7: breaks in BW's activity template; all PUs of the shift in one file."""
    st.markdown("#### Activity Export")
    ready = st.session_state.get("activity_plans", {}).get((payload["date"], payload["shift_code"]), {})
    plans = {**ready, payload["pu"]: payload}
    if len(plans) > 1:
        chosen = st.multiselect("PUs in this file", list(plans), default=list(plans),
                                key=f"activity_pus_{payload['date']}_{payload['shift_code']}_{'_'.join(plans)}",
                                help="Plans generated in this browser session for the same date and shift.")
        plans = {p: plans[p] for p in chosen} or {payload["pu"]: payload}
    selected = list(plans.values())
    plan_date = str(payload["date"])
    upload_area = st.container()
    # The file for this date with most of these people; the newest one on a tie (a file may hold only some departments).
    covering = [t for t in available_bw_templates() if plan_date in t["dates"]]
    choice_key = (tuple(p.get("batch_id") for p in selected), tuple(t["uploaded_at"] for t in covering))
    if st.session_state.get("bw_template_choice", (None, None))[0] != choice_key:
        emails = {str(b.get("Email", "") or "").strip().lower() for p in selected for b in p["schedule"]}
        st.session_state["bw_template_choice"] = (choice_key, max(
            range(len(covering)), key=lambda n: (len(emails & template_emails(covering[n]["content"], plan_date)), -n), default=0))
    template = covering[st.session_state["bw_template_choice"][1]] if covering else None
    filled = None
    if template is None:
        st.warning(f"No BW template is saved for {date.fromisoformat(plan_date):%d %b}. Download it from BW (ideally the whole week, "
                   "all departments) and upload it here once; it is saved for all TLs.")
    else:
        try:
            filled, report = fill_activity_template(template["content"], selected)
            if report["oncall"]:
                people = report["oncall"]
                live = st.multiselect("RM/OnCall: written with their Live Oncall shift", people, default=people,
                                      key="activity_oncall_" + "_".join(str(p.get("batch_id")) for p in selected),
                                      help="Their shift in the template is still the placeholder. Remove anyone who will NOT be moved to a "
                                           "Live Oncall shift in BW. The Roster ID is the same either way.")
                if set(live) != set(people):
                    filled, report = fill_activity_template(template["content"], selected, keep_placeholder=set(people) - set(live))
        except Exception as exc:
            st.error(f"The BW template could not be filled: {exc}")
        else:
            total = len(report["filled"]) + len(report["problems"])
            if report["problems"]:
                st.warning(f"{len(report['problems'])} of {total} moderators could NOT be written to the file. If their shift changed "
                           "in BW, upload a new template; otherwise enter their breaks in BW manually:")
                st.dataframe(pd.DataFrame(report["problems"]), width="stretch", hide_index=True)
            else:
                st.success(f"All {total} moderators are in the file ({', '.join(plans)}).")
            for note in report["notes"]:
                st.caption(note)
    st.download_button("Activity Export", data=filled or b"",
                       file_name=export_file_name(template["file_name"], plan_date) if template else "activity_template.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       type="primary", disabled=filled is None, key="activity_export_button")
    if template:
        st.caption(f"BW template: {bw_dates_label(template['dates'])}, uploaded {template['uploaded_at'][:16].replace('T', ' ')}. "
                   "In BW, a filled cell replaces that person's existing activities for the shift.")
    with upload_area:
        if template is None:
            changed = render_bw_template_upload("bw_template_export")
        else:
            with st.expander("Upload a newer BW template", expanded=False):
                changed = render_bw_template_upload("bw_template_export")
    if changed:
        st.rerun()


def validate_manual_plan_moderator(name, email, shift_code, existing_rows, manual_rows, allowed_codes):
    """Validate a session-only addition without editing the published roster.

    The moderator's actual shift code and email are mandatory so mixed Morning,
    BW Activity Export and 12-column Lark Base exports remain accurate.
    """
    name = " ".join(str(name or "").split())
    email = str(email or "").strip().lower()
    code = canonical_shift(shift_code)
    if not name or any(c in name for c in "\t\r\n"):
        raise ValueError("Enter the moderator's full name without tabs or line breaks.")
    if is_excluded_moderator({"Name": name, "Email": email}):
        raise ValueError("This moderator is permanently excluded from break planning.")
    if not EMAIL_PATTERN.fullmatch(email):
        raise ValueError("Enter a valid moderator email; it is required for the Activity and Lark Base exports.")
    if code not in set(allowed_codes) or not parse_shift_code(code):
        raise ValueError(f"Select a shift code supported by this shift group: {', '.join(sorted(allowed_codes))}.")
    existing = list(existing_rows) + list(manual_rows)
    if any(normalize_name(r.get("name")) == normalize_name(name) for r in existing):
        raise ValueError(f"{name} already appears in this shift. Use the existing row instead.")
    if any(str(r.get("email", "")).strip().casefold() == email for r in existing):
        raise ValueError(f"{email} already appears in this shift. Duplicate email is not allowed.")
    return {"name": name, "email": email, "shift_code": code, "manual": True}


def render_manual_plan_moderators(chosen_date, pu, code, allowed_codes, rows, weekly_wb70):
    """Add/remove moderators in the current browser session; do not publish roster."""
    plan_key = (chosen_date, pu, code)
    additions = st.session_state.setdefault("manual_plan_moderators_v1148", {})
    manual = additions.setdefault(plan_key, [])
    st.markdown("#### Manually add a moderator to this plan")
    st.caption("Session-only: does not modify the published roster or shift schedule. "
               "Name, email and actual shift hours are needed for the Lark Base and Activity exports.")
    with st.form(f"manual_add_{chosen_date}_{pu}_{code}", clear_on_submit=True):
        name_col, email_col, code_col = st.columns([1.4, 1.7, 1.0])
        with name_col:
            manual_name = st.text_input("Moderator full name", placeholder="Full name")
        with email_col:
            manual_email = st.text_input("Moderator email", placeholder="person@company.com")
        with code_col:
            manual_code = st.selectbox("Actual shift hours", sorted(allowed_codes),
                                       format_func=lambda c: f"{c[:2]}:{c[2:4]}–{c[5:7]}:{c[7:]}" )
        submitted = st.form_submit_button("Add moderator to this plan")
    if submitted:
        try:
            added = validate_manual_plan_moderator(manual_name, manual_email, manual_code,
                                                    rows, manual, allowed_codes)
            manual.append(added)
            st.session_state.pop("generated_payload", None)
            st.session_state.pop("result_exports", None)
            st.session_state["manual_add_revision_v1148"] = st.session_state.get("manual_add_revision_v1148", 0) + 1
            st.success(f"{added['name']} added to this plan. Select WB70/Ticket settings below as needed.")
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
    if manual:
        st.caption("Added manually: " + ", ".join(f"{r['name']} ({r['shift_code']})" for r in manual))
        remove_options = list(range(len(manual)))
        rcol, bcol = st.columns([3, 1])
        with rcol:
            remove_index = st.selectbox("Remove a manual addition", remove_options,
                                        format_func=lambda i: f"{manual[i]['name']} · {manual[i]['email']}",
                                        key=f"manual_remove_select_{chosen_date}_{pu}_{code}")
        with bcol:
            st.write(" ")
            if st.button("Remove from plan", key=f"manual_remove_{chosen_date}_{pu}_{code}"):
                removed = manual.pop(remove_index)
                st.session_state.pop("generated_payload", None)
                st.session_state.pop("result_exports", None)
                st.session_state["manual_add_revision_v1148"] = st.session_state.get("manual_add_revision_v1148", 0) + 1
                st.success(f"{removed['name']} removed from this plan.")
                st.rerun()
    full_rows = list(rows)
    for entry in manual:
        full_rows.append({"date": chosen_date, "pu": pu, "name": entry["name"],
                          "email": entry["email"], "shift_code": entry["shift_code"],
                          "source_sheet": "Manual plan-only", "source_row": "", "record_id": ""})
    return full_rows, len(manual)


def break_planner():
    st.title("Generate breaks from the shared shift roster")
    st.caption("Choose Date + PU + Shift. The published roster is loaded automatically, and you can add a moderator temporarily for this plan.")
    roster,meta=load_remote_or_error()
    if not roster:
        if not st.session_state.get("roster_load_failed", False):
            st.warning("Upload and publish a roster on the Shift Schedule Management page first.")
        return
    dates=date_options(roster)
    if not dates:
        st.error("No roster dates on/after 2026-11-04.")
        return
    # V11.4.9: the TL plans the NEXT shift. Preselect it in Istanbul time.
    # (Streamlit Cloud runs in UTC, so date.today() is still "yesterday"
    # between 00:00 and 03:00 Istanbul time.)
    now_local = istanbul_now()
    next_date, next_code, next_start = next_shift_target(now_local)
    today = now_local.date().isoformat()
    default_date = next_date if next_date in dates else next((day for day in dates if day>=today),dates[-1])
    cols=st.columns([1.4,1.2,2])
    with cols[0]:chosen_date=st.selectbox("Date",dates,index=dates.index(default_date),key="planner_date")
    pu_options=[pu for pu in PUS if any(r["date"]==chosen_date and r["pu"]==pu and not is_excluded_moderator(r) for r in roster)]
    with cols[1]:pu=st.selectbox("Power Unit",pu_options,key="planner_pu") if pu_options else None
    if not pu:
        st.info("No Power Units available for the selected date.")
        return
    raw_shift_counts=Counter(canonical_shift(r["shift_code"]) for r in roster if r["date"]==chosen_date and r["pu"]==pu and parse_shift_code(r["shift_code"]) and not is_excluded_moderator(r))
    shift_counts=Counter(raw_shift_counts)
    morning_total=sum(raw_shift_counts[c] for c in MORNING_SHIFT_CODES)
    if morning_total:
        for c in MORNING_SHIFT_CODES:
            shift_counts.pop(c, None)
        shift_counts["0730-1630"]=morning_total
    shifts=sorted([c for c in shift_counts if c],key=lambda c:c[:4])
    def shift_option_label(c):
        if c=="0730-1630":
            return f"Morning · includes 07:30, 08:00 & 09:00 starts ({shift_counts[c]} moderators)"
        return f"{shift_label(c)} ({shift_counts[c]} moderators)"
    default_shift_index = shifts.index(next_code) if next_code in shifts else 0
    with cols[2]:code=st.selectbox("Scheduled shift",shifts,index=default_shift_index,format_func=shift_option_label,key="planner_shift") if shifts else None
    if not code:
        st.warning("No timed shifts found for this selected date and Power Unit. Check the roster status codes.")
        return
    next_label = f"{GROUP_NAMES[next_code]} · {next_start:%d %b} {next_start:%H:%M}"
    if (chosen_date, code) == (next_date, next_code):
        st.caption(f"✅ This is the next shift to start ({next_label}).")
    else:
        st.warning(f"⚠️ You selected **{GROUP_NAMES.get(code, shift_label(code))} · {chosen_date}**, which is not the next shift to start (**{next_label}**). Continue only if this is intentional.")
    applicable_codes = selected_shift_codes(code)
    conflicting=[]
    conflict_keys=set()
    for selected_code in applicable_codes:
        for issue in affected_conflicts(roster,chosen_date,pu,selected_code,issues=cached_roster_issues(meta.get("snapshot_id",""),roster)):
            if is_excluded_moderator({"Name": issue.get("Moderator", "")}):
                continue
            key=(issue.get("Date"), issue.get("Moderator"), issue.get("Issue"))
            if key not in conflict_keys:
                conflict_keys.add(key)
                conflicting.append(issue)
    if conflicting:
        st.error("ROSTER CONFLICT — This shift contains an active moderator also assigned to another PU or twice in the same PU on this date. Fix the highlighted assignments in Shift Schedule Management before generating.")
        st.dataframe(pd.DataFrame(conflicting),width="stretch",hide_index=True)
        return
    rows=[r for r in roster if r["date"]==chosen_date and r["pu"]==pu and canonical_shift(r["shift_code"]) in applicable_codes and not is_excluded_moderator(r)]
    try:
        weekly_wb70, wb70_meta = cached_wb70()
    except Exception as exc:
        if "429" in str(exc) or "quota" in str(exc).lower():
            st.error("Google Sheets okuma kotası geçici olarak doldu (429). Yaklaşık 1 dakika bekleyip sayfayı bir kez yenileyin.")
        else:
            st.error(f"Cannot load the published weekly WB70 plan: {exc}")
            st.info("Refresh or check the shared Google Sheets connection before generating a plan. WB70 assignments must not be silently omitted.")
        return
    # Allow extra moderators for this generated plan only, without changing the shared roster.
    # The code selection is limited to the active group; each added person keeps their own hours.
    rows, manual_count = render_manual_plan_moderators(chosen_date, pu, code, applicable_codes, rows, weekly_wb70)
    choices = []
    for r in sorted(rows, key=lambda x: x["name"].casefold()):
        shift_code = canonical_shift(r['shift_code'])
        section = ('Morning' if shift_code in MORNING_SHIFT_CODES else
                   'Mid' if shift_code == '1500-0000' else
                   'Night' if shift_code == '2330-0800' else 'Custom')
        assigned = match_wb70(weekly_wb70, chosen_date, pu, section, r['name'])
        choices.append({
            "Name":r["name"], "ShiftCode":shift_code, "Shift":shift_label(r["shift_code"]),
            "Include":True, "WB70":assigned is not None, "Ticket Moderator":False,
            "Fixed WB70 Start":str(assigned.get('fixed_start', '') or '') if assigned else '',
            "WB70 Duration (mins)":str(assigned.get('duration', '') or '') if assigned else '',
            "Identity":person_identity(r),
        })
    st.markdown(f"### {len(choices)} moderators · {pu} · {shift_option_label(code)}")
    if manual_count: st.caption(f"Includes {manual_count} manually added moderator(s) for this plan only.")
    # V11.4.9: a WB70 assignment that matches nobody here would silently become WB20.
    orphan_wb70 = unmatched_wb70_for_plan(weekly_wb70, chosen_date, pu, code, [c["Name"] for c in choices])
    if orphan_wb70:
        st.warning(
            "⚠️ The weekly WB70 file assigns WB70 to people who are not in this plan, so their WB70 will NOT be applied: "
            + ", ".join(f"{e['name']}" + (f" ({e['fixed_start']})" if e.get('fixed_start') else "") for e in orphan_wb70)
            + ". Check the name spelling / shift in the roster or WB70 file, or add the person manually."
        )
    if code=="0730-1630":
        details=", ".join(f"{shift_label(c)}: {raw_shift_counts[c]}" for c in MORNING_SHIFT_CODES if raw_shift_counts[c])
        st.caption(f"Morning group shift composition — {details}. All staff are optimized together, but each retains their actual shift hours.")
    st.caption("WB70 assignments and fixed times come from the published weekly workbook. Fixed WB70 times remain exact, but the break window and inside-time limits are mandatory for everyone. Per-plan overrides remain temporary.")
    edited=st.data_editor(pd.DataFrame(choices),width="stretch",hide_index=True,disabled=["Name","Identity","ShiftCode","Shift"],num_rows="fixed",column_config={"Identity":None,"ShiftCode":None,"Include":st.column_config.CheckboxColumn("Include"),"WB70":st.column_config.CheckboxColumn("WB70?"),"Ticket Moderator":st.column_config.CheckboxColumn("Ticket?"),"Fixed WB70 Start":st.column_config.TextColumn("Fixed WB70 HH:MM"),"WB70 Duration (mins)":st.column_config.TextColumn("WB70 duration (optional)")},key=f"plan_edit_v1148_{chosen_date}_{pu}_{code}_{meta.get('snapshot_id','')}_{wb70_meta.get('snapshot_id','')}_{hashlib.sha256(repr([(r['name'],r['email'],r['shift_code']) for r in rows]).encode()).hexdigest()[:10]}")
    defaults=shift_rule_defaults(chosen_date,code,pu)
    st.markdown("### Break rules")
    with st.expander("Shift-specific timing, durations and optimization rules",expanded=True):
        st.caption("Rules remain fully customizable. Break windows are the same for every PU; inside time defaults to 45–105 min for HLC and 60–90 min for other PUs; "
                   f"nobody ever works less than {ABS_MIN_INSIDE} minutes between breaks. V12: a fixed WB70 (Team Meeting) never moves — "
                   "if it cannot fit, only that person's window/inside limits are relaxed, as little as possible. "
                   "After the worst 5 minutes, the planner keeps as few moderators as possible on break at the same time.")
        a,b,c,d=st.columns(4)
        with a:
            earliest=st.text_input("Earliest break allowed",defaults["earliest"].strftime("%H:%M"),key=f"early_rules_v5_{pu}_{code}")
            dur_short=st.number_input("Short length (min)",5,90,15,5,key=f"dshort_{code}")
        with b:
            final=st.text_input("Final break must end by",defaults["final"].strftime("%H:%M"),key=f"final_rules_v5_{pu}_{code}")
            dur_meal=st.number_input("Meal length (min)",5,90,30,5,key=f"dmeal_{code}")
        with c:
            meal_start=st.text_input("Meal window start",defaults["meal_start"].strftime("%H:%M"),key=f"mstart_{code}")
            dur_wb20=st.number_input("WB20 length (min)",5,90,20,5,key=f"dwb20_{code}")
        with d:
            meal_end=st.text_input("Meal window end",defaults["meal_end"].strftime("%H:%M"),key=f"mend_{code}")
            dur_wb70=st.number_input("WB70 length (min)",5,150,70,5,key=f"dwb70_{code}")
        c1,c2,c3=st.columns(3)
        with c1:min_gap=st.number_input("Minimum inside time (min)",ABS_MIN_INSIDE,180,(HLC_INSIDE[0] if pu == "HLC" and defaults["preset"] != "Custom" else 60 if defaults["preset"] != "Custom" else 45),5,key=f"mingap_rules_v6_{pu}_{code}")
        with c2:max_gap=st.number_input("Maximum inside time (min)",0,240,(HLC_INSIDE[1] if pu == "HLC" and defaults["preset"] != "Custom" else 90 if defaults["preset"] != "Custom" else 105),5,key=f"maxgap_rules_v6_{pu}_{code}")
        with c3:allow_second=st.toggle(
            "Allow WB70 in second half",
            value=defaults["preset"] in ("Morning", "Night"),
            key=f"wb_second_v1141_{pu}_{code}",
            help="Default: Morning ON, Mid OFF, Night ON. All PUs. Customizable; fixed uploaded WB70 starts always take priority."
        )
        engine_label=st.radio("Optimizer engine",["V12 · maximise working headcount","V11 · legacy (fewest simultaneous breaks)"],
                              horizontal=True,key="optimizer_engine_v12",
                              help="V12 is the default. V11 is kept for comparison and as a fallback.")
    engine = "v11" if engine_label.startswith("V11") else "v12"
    rule={"earliest":earliest,"final":final,"meal_start":meal_start,"meal_end":meal_end,"min_gap":int(min_gap),"max_gap":int(max_gap),"allow_wb70_second_half":bool(allow_second),"durations":{"Short":int(dur_short),"Meal":int(dur_meal),"WB20":int(dur_wb20),"WB70":int(dur_wb70)},"engine":engine}
    # V12: neighbouring shifts on this PU (roster) and their anonymous break counts.
    try:
        saved_loads = cached_break_loads()
    except Exception as exc:
        saved_loads = []
        st.caption(f"Neighbouring plans could not be read ({exc}); neighbours are counted as working.")
    neighbor = neighbor_context(roster, chosen_date, pu, code, saved_loads) if engine == "v12" else None
    if neighbor and neighbor["summary"]:
        st.caption("Neighbouring shifts counted: " + " · ".join(f"{s['Neighbour shift']} ({s['Moderators']}): {s['Breaks']}" for s in neighbor["summary"]))
    # V11.4.9: fingerprint every input. A plan is only shown/copyable while the
    # inputs on screen are exactly the ones it was generated from.
    current_fingerprint = plan_input_fingerprint(
        chosen_date, pu, code, edited.to_dict("records"), rule,
        meta.get("snapshot_id", ""), wb70_meta.get("snapshot_id", ""),
    )
    included_count = int(edited["Include"].fillna(False).astype(bool).sum()) if "Include" in edited else len(choices)
    generate_label = f"Generate breaks · {pu} · {chosen_date} · {GROUP_NAMES.get(code, shift_label(code))} · {included_count} moderators"
    if st.button(generate_label,type="primary",key="generate_breaks_button"):  # stable key: label changes with context
        try:
            with st.spinner("Building feasible break sequences and optimizing overlap..."):
                # Attach verified emails from the published roster, not editable name text.
                email_by_identity = {person_identity(r): str(r.get("email", "") or "").strip().lower() for r in rows}
                selection = edited.to_dict("records")
                for selected in selection:
                    selected["Email"] = email_by_identity.get(selected["Identity"], "")
                payload=compute_breaks(chosen_date,pu,code,selection,rule,neighbor=neighbor)
                try:
                    batch_shift = _classify_shift(code)
                except LarkExportError:
                    # Custom shifts are still schedulable, but never assigned a
                    # guessed Morning/Mid/Night Lark category.
                    batch_shift = canonical_shift(code)
                payload["batch_id"] = new_batch_id(chosen_date, pu, batch_shift)
                payload["roster_snapshot_id"]=meta.get("snapshot_id", "")
                payload["wb70_snapshot_id"]=wb70_meta.get("snapshot_id", "")
                payload["input_fingerprint"]=current_fingerprint
                # V11.4.9: show the generation time in Istanbul time (server is UTC).
                payload["generated_at"]=istanbul_now().isoformat(timespec="seconds")
                st.session_state["generated_payload"]=payload
                # V12.7: collect the PUs of one shift for a single BW file.
                activity_plans = st.session_state.setdefault("activity_plans", {})
                activity_plans.setdefault((payload["date"], payload["shift_code"]), {})[pu] = {
                    k: payload[k] for k in ("date", "pu", "shift_code", "batch_id", "schedule")}
                st.session_state.pop("result_exports",None)
            if payload.get("engine") == "v12":
                # V12: save ONLY anonymous 5-minute break counts for the next shift's planner.
                try:
                    save_break_load({"date": chosen_date, "pu": pu, "group": group_code_of(code),
                                     "batch_id": payload["batch_id"], "generated_at": payload["generated_at"],
                                     "start": payload["timeline_start"], "step": TIME_STEP,
                                     "counts": ",".join(str(x) for x in payload["break_counts"])})
                    cached_break_loads.clear()
                except Exception as exc:
                    st.caption(f"Break counts for the next shift could not be saved ({exc}). The plan itself is fine.")
            st.success("Schedule ready for review and sharing. Only anonymous break counts were saved; no names or break times.")
        except Exception as exc:
            st.error(f"Unable to generate this schedule: {exc}")
    payload=st.session_state.get("generated_payload")
    if payload:
        if (payload["date"],payload["pu"],payload["shift_code"])!=(chosen_date,pu,code):
            st.info("A generated schedule from a different date/PU/shift is still in this browser session. Select its original date/PU/shift or generate a new one.")
        elif payload.get("roster_snapshot_id")!=meta.get("snapshot_id", ""):
            st.warning("The shared roster changed after this schedule was generated. Regenerate before sharing to reflect the current roster.")
        elif payload.get("wb70_snapshot_id")!=wb70_meta.get("snapshot_id", ""):
            st.warning("The published weekly WB70 plan changed. Regenerate before sharing to reflect the current assignments.")
        elif payload.get("input_fingerprint")!=current_fingerprint:
            st.warning("⚠️ The moderator table or break rules changed after this schedule was generated. "
                       "The old plan is hidden and cannot be copied. Click Generate again to create a plan for the current inputs.")
        else:display_generated(payload)


def storage_help():
    st.title("Storage & Setup")
    st.markdown("**Only the shared shift roster, published weekly WB70 assignments, the empty BW activity template and anonymous break counts are stored centrally.** Ticket/WB70 per-plan overrides, break plans and images are never stored.")
    try:
        title=cached_connection_check()
        st.success(f"Connected to private Google Sheet: {title}")
    except Exception as exc:
        st.error(f"Google Sheets not connected: {exc}")
    st.markdown("### Setup")
    st.markdown("1. Open your existing private Google Sheet, which already uses the Google service-account connection from V10.\n2. Keep the same `[break_planner] spreadsheet_id` and `[gcp_service_account]` secrets. The app uses roster tabs and three new WB70 tabs: `WB70Plan`, `WB70Versions`, and `WB70Control`. The old `Schedules` and `Breaks` tabs are not used or deleted.\n3. Publish the shift roster through **Shift Schedule Management**.\n4. Publish the WB70 workbook through **Weekly WB70 Upload**.\n5. Choose Date + PU + Shift, review the plan, and use **Copy for Lark Base**. Upload BW's activity template once a week on **BW Activity Template**; **Activity Export** then gives the filled file.")
    st.info("Security: A shared roster includes employee information. Set `access_password` in [break_planner] or use your organization's restricted Streamlit access. Only share the app with authorized WFM/leadership staff.")
    st.code('''[break_planner]\nspreadsheet_id = "YOUR_SHEET_ID"\naccess_password = "A_STRONG_TEAM_ACCESS_PASSWORD"\n\n[gcp_service_account]\n# Keep your existing JSON credential keys from V10 exactly as before.''',language="toml")
    st.markdown("### Permanent cutoff and PU mapping")
    st.write("**Earliest accepted roster date:** 2026-11-04, enforced at upload, storage, editing, and planning.")
    st.dataframe(pd.DataFrame([{"Source worksheet":s,"Power Unit":p} for s,p in PU_SHEETS.items()]),hide_index=True,width="stretch")
    st.markdown("### Recovery")
    st.write("Each roster publication is a separate append-only snapshot. The currently active snapshot is recorded in `RosterControl`; the Shift Schedule Management page can restore an older version. The app never overwrites or stores generated break plans.")


if page=="Shift Schedule Management":schedule_management()
elif page=="Weekly WB70 Upload":weekly_wb70_management()
elif page=="BW Activity Template":bw_template_management()
elif page=="Storage & Help":storage_help()
else:break_planner()
