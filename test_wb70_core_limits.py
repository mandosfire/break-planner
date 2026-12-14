"""Offline regression tests for the V11 legacy engine (V11.4.5 rules): fixed WB70 never bypasses core shift rules."""
from __future__ import annotations
import ast
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from optimizer import *
from roster import *
from exclusions import is_excluded_moderator
from exports import generate_wfm_shift_record_csv

MORNING_SHIFT_CODES = ("0730-1630", "0800-1700", "0900-1800")
# V12.0: these functions moved to planning_core.py. This file tests the V11
# legacy engine, whose rule is "fixed WB70 never relaxes core limits"; V12
# relaxes them per person by business decision (see test_v12_engine.py).
from planning_core import shift_rule_defaults, resolve_clock, selected_shift_codes, morning_group_label
from planning_core import compute_breaks_v11 as compute_breaks

DAY='2026-11-19'

def rules(pu, code):
    d=shift_rule_defaults(DAY,code,pu)
    return {
        'earliest':d['earliest'].strftime('%H:%M'),
        'final':d['final'].strftime('%H:%M'),
        'meal_start':d['meal_start'].strftime('%H:%M'),
        'meal_end':d['meal_end'].strftime('%H:%M'),
        # V12.1: HLC defaults equal all other PUs (60-90).
        'min_gap':60,
        'max_gap':90,
        'allow_wb70_second_half':d['preset'] in ('Morning','Night'),
        'durations':{'Short':15,'Meal':30,'WB20':20,'WB70':70},
    }

def person(name, code, fixed='', wb70=None):
    return {'Name':name,'Email':name.replace(' ','').lower()+'@example.test', 'ShiftCode':code,
            'Include':True,'WB70':bool(fixed) if wb70 is None else wb70,
            'Ticket Moderator':False,'Fixed WB70 Start':fixed,'WB70 Duration (mins)':''}

def audit(payload, min_gap, max_gap):
    groups=defaultdict(list)
    for b in payload['schedule']:
        groups[b['Name']].append(b)
    for name, seq in groups.items():
        seq.sort(key=lambda b:b['Start'])
        assert len(seq)==5, name
        assert seq[0]['Resource']!='Meal'
        begin=seq[0]['ShiftStart']; end=seq[0]['ShiftEnd']
        gaps=[(seq[0]['Start']-begin).total_seconds()/60]
        for a,b in zip(seq,seq[1:]):
            assert a['Finish']<=b['Start'], (name,a,b)
            gaps.append((b['Start']-a['Finish']).total_seconds()/60)
        gaps.append((end-seq[-1]['Finish']).total_seconds()/60)
        assert all(min_gap<=g<=max_gap for g in gaps), (name,gaps)
        assert begin<=seq[0]['Start'] and seq[-1]['Finish']<=end
        for b in seq:
            assert b['Start']>=begin and b['Finish']<=end
    return len(groups)

# The optimizer must preserve earliest/latest and all six inside periods even in its
# most permissive fixed-WB70 priority fallback.
base=dict(counts={'Short':3,'Meal':1,'WB20':0,'WB70':1},
          durations={'Short':15,'Meal':30,'WB20':20,'WB70':70},
          total_shift_mins=540,earliest_mins=45,final_mins=480,
          meal_start_mins=270,meal_end_mins=420,
          min_inside=45,max_inside=105,
          fixed_wb70_mins=45,allow_wb70_second_half=True,
          max_patterns=24,first_break_window=(100,110))
strict=build_candidate_patterns(**base,wb70_priority_mode='strict')
neighbor=build_candidate_patterns(**base,wb70_priority_mode='neighbor')
all_fallback=build_candidate_patterns(**base,wb70_priority_mode='all')
assert not strict, 'Strict must enforce first-break overlap window'
assert neighbor and all_fallback, 'Fallback should relax only secondary constraints'
for p in neighbor+all_fallback:
    order=p['Order']; starts=p['Starts']
    ends=[s+base['durations'][k] for s,k in zip(starts,order)]
    assert next(s for k,s in zip(order,starts) if k=='WB70')==45
    assert starts[0]>=base['earliest_mins'] and ends[-1]<=base['final_mins']
    inside=[starts[0]]+[b-a for a,b in zip(ends,starts[1:])]+[base['total_shift_mins']-ends[-1]]
    assert all(45<=x<=105 for x in inside),(order,starts,inside)
print('PASS fixed-WB70 priority modes preserve earliest/final/inside hard limits')

# Ordinary and fixed-WB70 planning should still produce complete, valid plans.
for pu, code, fixed in [
    ('HLC','0730-1630','12:30'),  # V12.1: 12:00 has no valid 60-90 layout
    ('HLC','1500-0000','16:00'),
    ('HLC','2330-0800','00:30'),
    ('Agent','0730-1630',''),
    ('Agent','2330-0800','00:30'),
]:
    r=rules(pu,code)
    payload=compute_breaks(DAY,pu,code,[person(f'Test {pu} {code}',code,fixed)],r)
    assert audit(payload,r['min_gap'],r['max_gap'])==1
    if fixed:
        b=next(b for b in payload['schedule'] if b['Resource']=='WB70')
        assert b['Start'].strftime('%H:%M')==fixed
        assert (b['Finish']-b['Start']).total_seconds()==70*60
    assert b'Moderation Task' in generate_wfm_shift_record_csv(payload), 'WFM export still works'
    print('PASS schedule:',pu,code,fixed or 'WB20')

# A fixed WB70 starting too early / ending after the break deadline must fail,
# without falling back to "all" and silently overriding these rules.
for fixed in ('08:00','15:00'):
    try:
        compute_breaks(DAY,'HLC','0730-1630',[person('Invalid Window','0730-1630',fixed)],rules('HLC','0730-1630'))
    except ValueError as ex:
        assert 'break window' in str(ex), str(ex)
        print('PASS rejected WB70 outside mandatory break window:',fixed)
    else:
        raise AssertionError(f'Fixed WB70 {fixed} should have been rejected')

# Impossible mandatory inside limits must fail, even when WB70 is fixed.
for limits in ((70,90),(30,55)):
    r=rules('HLC','0730-1630')
    r['min_gap'],r['max_gap']=limits
    try:
        compute_breaks(DAY,'HLC','0730-1630',[person('Impossible Gap','0730-1630','12:00')],r)
    except ValueError as ex:
        assert 'inside' in str(ex).lower() or 'feasible' in str(ex).lower(),str(ex)
        print('PASS rejected impossible fixed-WB70 inside limits:',limits)
    else:
        raise AssertionError(f'Impossible inside limits {limits} should have been rejected')

# Alternate Morning shift keeps its own shifted mandatory window.
alt=compute_breaks(DAY,'HLC','0730-1630',[person('Alternate Morning','0900-1800','13:00')],rules('HLC','0730-1630'))
assert audit(alt,60,90)==1
assert {b['ShiftCode'] for b in alt['schedule']}=={'0900-1800'}
print('PASS alternate Morning actual shift + mandatory rules')
print('ALL V11.4.5 REGRESSION TESTS PASSED')
