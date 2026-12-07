"""Offline V11.4.8 integration test: plan-only additions + both Plotly themes."""
from pathlib import Path
import ast
import re
import base64, hashlib, uuid
from datetime import date, datetime, time, timedelta
from collections import Counter, defaultdict
import numpy as np, pandas as pd
from optimizer import *
from roster import *
from exclusions import is_excluded_moderator
from exports import (generate_timetable_png, generate_dark_timetable_png, generate_heatmap_png,
                     generate_dark_heatmap_png, generate_wfm_shift_record_csv)
from PIL import Image
from io import BytesIO

script=Path(__file__).with_name('app.py').read_text()
from planning_core import shift_rule_defaults, resolve_clock, compute_breaks, selected_shift_codes, morning_group_label
names={'validate_manual_plan_moderator','_classify_shift','_clean_field',
       '_break_cell','batch_id_from_payload','build_lark_base_export'}
nodes=[n for n in ast.parse(script).body if isinstance(n,ast.FunctionDef) and n.name in names]
exec(compile(ast.Module(body=nodes,type_ignores=[]),'app-pure','exec'),globals())

class LarkExportError(ValueError): pass
MORNING_SHIFT_CODES=('0730-1630','0800-1700','0900-1800')
MORNING_CODES=frozenset(MORNING_SHIFT_CODES)
EMAIL_PATTERN=re.compile(r'^[^\s@\t\r\n]+@[^\s@\t\r\n]+\.[^\s@\t\r\n]+$')
HEADERS=('Email','Date','PU','Shift','Break 1','Break 2','Break 3','Break 4','Break 5','Batch ID','Status','Shift Code')
EMOJI_LABELS={'Short':'☕ Short','Meal':'🍽️ Meal','WB20':'💙 Wellness','WB70':'💙 Wellness'}

base=[{'name':'Original Person','email':'original@example.com','shift_code':'0730-1630'}]
manual=[]
for name,code in [('Manual Early','0730-1630'),('Manual Eight','0800-1700'),('Manual Nine','0900-1800')]:
    m=validate_manual_plan_moderator(name,name.replace(' ','').lower()+'@example.com',code,
                                      base,manual,selected_shift_codes('0730-1630'))
    manual.append(m)
assert len(manual)==3
for name,email,code in [
    ('Original Person','other@example.com','0730-1630'),
    ('Other','original@example.com','0730-1630'),
    ('Unknown','bad-at-example','0730-1630'),
    ('Hakan Kaçmaz','hakan.kacmaz@concentrix.com','0730-1630'),
    ('Wrong Shift','wrong@example.com','2330-0800'),
]:
    try: validate_manual_plan_moderator(name,email,code,base,manual,selected_shift_codes('0730-1630'))
    except ValueError: pass
    else: raise AssertionError((name,'invalid manual addition accepted'))
print('PASS 3 manual entries and duplicate/email/exclusion/shift validation')

DAY='2026-12-05'; pu='Agent'
d=shift_rule_defaults(DAY,'0730-1630',pu)
r={'earliest':d['earliest'].strftime('%H:%M'), 'final':d['final'].strftime('%H:%M'),
   'meal_start':d['meal_start'].strftime('%H:%M'), 'meal_end':d['meal_end'].strftime('%H:%M'),
   'min_gap':60,'max_gap':90,'allow_wb70_second_half':True,
   'durations':{'Short':15,'Meal':30,'WB20':20,'WB70':70}}
people=[{'Name':m['name'],'Email':m['email'],'ShiftCode':m['shift_code'],'Include':True,
         'WB70':False,'Ticket Moderator':False,'Fixed WB70 Start':'','WB70 Duration (mins)':''} for m in manual]
plan=compute_breaks(DAY,pu,'0730-1630',people,r)
plan['batch_id']='20261205-AGENT-MORNING-TEST'
assert {b['ShiftCode'] for b in plan['schedule']}==set(MORNING_SHIFT_CODES)
assert len(plan['schedule'])==15
lark,previews=build_lark_base_export(plan)
assert len(previews)==3 and all(len(line.split('\t'))==12 for line in lark.splitlines())
assert {r['Shift Code'] for r in previews}==set(MORNING_SHIFT_CODES)
assert all(r['Status']=='Draft' and r['Shift']=='Morning' for r in previews)
assert len(generate_wfm_shift_record_csv(plan))>200
print('PASS mixed Morning optimization, individual shift codes, Lark 12-column + WFM')

from exports import (_schedule_to_v10_dataframe, create_timetable_figure,
                     create_break_overlap_heatmap, _apply_dark_plotly_theme)
import importlib.util

df=_schedule_to_v10_dataframe(plan['schedule'])
fig,fig_height=create_timetable_figure(df,plan['date'],plan['shift_label'],plan['pu'],
                                         plan['shift_start_dt'].strftime('%H:%M'),
                                         plan['shift_end_dt'].strftime('%H:%M'))
assert fig.layout.paper_bgcolor=='white'
assert len(fig.layout.annotations)==3
_apply_dark_plotly_theme(fig)
assert fig.layout.paper_bgcolor=='#0B1220'
assert fig.layout.plot_bgcolor=='#131F31'
assert all(a.font.color=='#E7EDF7' for a in fig.layout.annotations)
assert '#0B1220' in fig.to_json()
print('PASS dark timetable Plotly figure, exact names + grid/contrast')
heat,heat_height=create_break_overlap_heatmap(plan['schedule'],plan['earliest_dt'],plan['final_dt'],
                                              schedule_date=plan['date'],shift_name=plan['shift_label'],
                                              power_unit=plan['pu'])
assert heat.layout.paper_bgcolor=='white'
_apply_dark_plotly_theme(heat,is_heatmap=True)
assert heat.layout.paper_bgcolor=='#0B1220'
assert len(heat.layout.annotations)>0
print('PASS dark heatmap Plotly figure, colored cell labels + grid/contrast')

if importlib.util.find_spec('kaleido'):
    for label,create in [('timetable',generate_timetable_png),('dark timetable',generate_dark_timetable_png),
                         ('heatmap',generate_heatmap_png),('dark heatmap',generate_dark_heatmap_png)]:
        imgbytes=create(plan)
        assert imgbytes.startswith(b'\x89PNG\r\n\x1a\n')
        im=Image.open(BytesIO(imgbytes))
        assert im.width==5400 and im.height>=1500,(label,im.size)
        if 'dark' in label:
            assert sum(im.getpixel((10,10))[:3])<110,(label,im.getpixel((10,10)))
        print('PASS real PNG:',label, im.size, f'{len(imgbytes)} bytes')
else:
    # Local runner omits Kaleido. requirements.txt pins it for Streamlit Cloud.
    print('SKIP PNG binary rendering: Kaleido not installed in local test runner')
print('ALL MANUAL/DARK/EXPORT STRUCTURE TESTS PASSED')
