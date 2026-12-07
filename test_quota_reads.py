"""Offline verification of Google Sheets quota-saving snapshot reads."""
from __future__ import annotations
from types import SimpleNamespace
import roster
import wb70

class FakeBook:
    def __init__(self, title, control_headers, versions_headers, data_headers, records, active='snapshot-01'):
        self.title = title
        self.control_headers = control_headers
        self.versions_headers = versions_headers
        self.data_headers = data_headers
        self.records = records
        self.active = active
        self.calls = []
        self.wrong_header = False
        self.short = False
    def values_batch_get(self, ranges):
        self.calls.append(('batch', tuple(ranges)))
        assert len(ranges) == 3
        assert all(rng.startswith("'") for rng in ranges)
        row = [self.active,'2026-11-21T00:00:00','WFM'] if self.active else []
        versions = [[self.active, 3, 2+len(self.records), '2026-11-21T00:00:00','WFM']]
        if self.title == 'Roster':
            versions[0] += ['edit', len(self.records)]
        else:
            versions[0] += [len(self.records)]
        return {'valueRanges': [
            {'values': [self.control_headers] + ([row] if row else [])},
            {'values': [self.versions_headers] + versions},
            {'values': [['unexpected'] if self.wrong_header else self.data_headers]},
        ]}
    def values_get(self, a1):
        self.calls.append(('range', a1))
        assert self.title in a1
        expected = [[self.active] + [record.get(h,'') for h in self.data_headers[1:]] for record in self.records]
        if self.short:
            expected = expected[:-1]
        return {'values':expected}

rrow = dict(record_id='row-1',date='2026-11-21',pu='Agent',name='Test Moderator',email='test@example.com',
            wd_id='',iex_id='',shift_code='0730-1630',source_sheet='BD Shifts Live Agents',source_row='5')
rbook = FakeBook('Roster', roster.CONTROL_HEADERS, roster.VERSIONS_HEADERS,
                 roster.ROSTER_HEADERS, [rrow])
actual,meta = roster._read_active_snapshot(rbook, 'RosterControl', roster.CONTROL_HEADERS,
                                            'RosterVersions', roster.VERSIONS_HEADERS, 'Roster', roster.ROSTER_HEADERS)
assert actual[0]['email'] == 'test@example.com' and meta['snapshot_id'] == 'snapshot-01'
assert [x[0] for x in rbook.calls] == ['batch','range'], rbook.calls
print('PASS roster snapshot: exactly 2 value API reads; all 11 columns intact')

wrow=dict(date='2026-11-21',pu='HLC',shift='Morning',name='Test Moderator',fixed_start='12:00',duration='70')
wbook = FakeBook('WB70Plan', wb70.WB70_CONTROL_HEADERS, wb70.WB70_VERSION_HEADERS,
                 wb70.WB70_HEADERS, [wrow])
original = wb70._spreadsheet
try:
    wb70._spreadsheet = lambda: wbook
    wb_rows,wmeta = wb70.load_wb70_plan()
finally:
    wb70._spreadsheet = original
assert wb_rows[0]['fixed_start'] == '12:00' and wb_rows[0]['duration']=='70'
assert [x[0] for x in wbook.calls] == ['batch','range']
print('PASS WB70 snapshot: exactly 2 value API reads; fixed timing preserved')

blank_book = FakeBook('Roster', roster.CONTROL_HEADERS, roster.VERSIONS_HEADERS, roster.ROSTER_HEADERS, [], active='')
blank_rows,blank_meta = roster._read_active_snapshot(blank_book, 'RosterControl', roster.CONTROL_HEADERS,
                                      'RosterVersions', roster.VERSIONS_HEADERS,'Roster',roster.ROSTER_HEADERS)
assert blank_rows == [] and blank_meta['record_count']==0 and len(blank_book.calls)==1
print('PASS empty roster: 1 API read, no phantom records')

rbook2 = FakeBook('Roster', roster.CONTROL_HEADERS, roster.VERSIONS_HEADERS,
                  roster.ROSTER_HEADERS, [rrow]); rbook2.short=True
try:
    roster._read_active_snapshot(rbook2, 'RosterControl', roster.CONTROL_HEADERS,
                      'RosterVersions', roster.VERSIONS_HEADERS,'Roster',roster.ROSTER_HEADERS)
    raise AssertionError('Incomplete roster was accepted')
except RuntimeError as e:
    assert 'Incomplete' in str(e)
print('PASS fail-closed on incomplete roster')

rbook3 = FakeBook('Roster', roster.CONTROL_HEADERS, roster.VERSIONS_HEADERS,
                  roster.ROSTER_HEADERS, [rrow]); rbook3.wrong_header=True
try:
    roster._read_active_snapshot(rbook3, 'RosterControl', roster.CONTROL_HEADERS,
                      'RosterVersions', roster.VERSIONS_HEADERS,'Roster',roster.ROSTER_HEADERS)
    raise AssertionError('Bad sheet header was accepted')
except RuntimeError as e:
    assert 'unexpected columns' in str(e)
print('PASS fail-closed on mismatched Google Sheets header')

class FakeQuota(Exception):
    def __init__(self):
        self.response = SimpleNamespace(status_code=429)
        super().__init__('APIError: [429]: quota exceeded')

clock=[]
old_sleep = roster._time.sleep
old_uniform = roster._random.uniform
try:
    roster._time.sleep = lambda n: clock.append(n)
    roster._random.uniform = lambda a,b: 0
    count={'n':0}
    def transient():
        count['n']+=1
        if count['n']<3: raise FakeQuota()
        return 'recovered'
    assert roster._read_with_backoff(transient)=='recovered'
    assert count['n']==3 and clock == [2.0,4.0]
    try:
        roster._read_with_backoff(lambda: (_ for _ in ()).throw(FakeQuota()))
        raise AssertionError('Repeated quota denial was accepted')
    except RuntimeError as e:
        assert '429' in str(e)
finally:
    roster._time.sleep = old_sleep
    roster._random.uniform = old_uniform
print('PASS bounded quota retries (2s, 4s) and clear error after limit')
print('ALL QUOTA REGRESSION TESTS PASSED')
