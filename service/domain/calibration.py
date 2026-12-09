"""Time-unit calibration review (校时复核) for mixed-unit sign-in sheets.

The afternoon craft rotation receives sign-in tables whose structures drift:
the bamboo-weaving stall's new table records clock moments, delays and
durations in *minutes*, while the basket-weaving stall's legacy table keeps
recording them in *seconds*.  The service's canonical time base is seconds
(the same base trusted check-in frames already use).

This module:

* normalizes every moment / delay / duration to seconds with the unit declared
  by each sheet (or its board schema), accepting the common field and unit
  vocabularies used by operator payloads;
* cross-checks shared sessions (the 13:30 anchor appears in both tables) so
  equivalent instants prove the conversion;
* plans the transfer (接驳) continuation for every stall sheet and returns
  exactly one destination together with the sheet that was adopted;
* persists each review under its own business number.  Retrying the same
  number replays the stored review -- it never creates a second review set --
  and the stored review stays readable by that original number.

The hot path is pure in-memory normalization plus one indexed insert, so a
batch of 40 stall sheets returns well inside one second.
"""
from hashlib import blake2s
import json
import re
import sqlite3

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import editions

CANONICAL_UNIT = 'second'
UNIT_FACTOR = {'second': 1, 'minute': 60}

# Action names exposed through the workflow registry.  The canonical names are
# the documented contract; the extra aliases keep operator payloads and callers
# that use the older vocabulary working.
ACTION = 'calibrate-signin-sheets'
READ_ACTION = 'read-time-calibration'
LIST_ACTION = 'list-time-calibrations'

REVIEW_TABLE = 'time_calibration_review'

MAX_SHEETS = 40
MAX_ROWS_PER_SHEET = 500
MAX_TOTAL_ROWS = 4000
MAX_ID_LEN = 128

SECOND_TOKENS = {'second', 'seconds', 'sec', 'secs', 's', '秒', '秒钟', '秒数'}
MINUTE_TOKENS = {'minute', 'minutes', 'min', 'mins', 'm', '分钟', '分', '分钟数', '分钟记'}

REVIEW_ID_NAMES = ('review_id', 'calibration_id', 'calibration_review_id', 'time_review_id',
                  'time_calibration_id', 'check_id', 'review_number', 'review_no', 'review',
                  'calibration', 'number', 'no', 'id', 'run_id', 'run', '复核编号', '校时编号',
                  '编号')
SCOPE_NAMES = ('scope', 'street', 'surface', 'area', 'market', '街区')
AT_NAMES = ('at', 'review_at', 'reviewed_at', 'checked_at', 'calibrated_at', 'timestamp', '复核时刻')
SHEETS_NAMES = ('sheets', 'tables', 'signin_sheets', 'sign_in_sheets', 'checkin_sheets',
                'check_in_sheets', 'signin_tables', 'boards', 'sources', 'sheet_list',
                'tables_data', 'sheet_payloads', 'stalls', 'booths', 'stall_sheets',
                'stall_list', 'entries', 'candidates',
                '签到表', '签到表清单', '表清单', '摊位')
ANCHORS_NAMES = ('anchors', 'anchor', 'calibration_anchors', 'checkpoints', 'reference_moments',
                 'anchor_sessions', '校时锚点', '锚点', '对照时刻')
TARGET_SESSION_NAMES = ('target_session', 'session', 'session_id', 'session_key', 'target',
                         'target_anchor', 'anchor_session', 'moment', 'target_moment',
                         'selected_session', '场次', '目标场次', '对照场次')
SLOT_NAMES = ('slot', 'reference_at', 'reference_time', 'group_at', 'group_time', 'now',
              'current_time', 'clock_at', 'slot_seconds', 'group_slot', 'departure_slot',
              '出发时刻', '当前时刻', '团队时刻')
CONNECTION_NAMES = ('connection_at', 'shuttle_at', 'shuttle_time', 'shuttle_departure_at',
                    'shuttle_depart_at', 'shuttle_departure', 'departure_at', 'depart_at',
                    'feeder_at', 'feeder_time', 'transfer_at', 'transfer_time',
                    'connection_time', 'connection_clock', 'connection', 'shuttle',
                    'transfer', 'deadline', 'deadline_at', 'board_deadline',
                    'boarding_deadline', 'pickup_at', 'pickup_time',
                    '接驳时刻', '接驳时间', '接驳发车', '发车时刻', '接驳截止', '接驳')
BUDGET_MINUTES_NAMES = ('minutes_left', 'remaining_minutes', 'budget_minutes',
                       'group_minutes', 'time_budget_minutes', 'budget_min', '剩余分钟')
PARTY_NAMES = ('party_size', 'group_size', 'party_count', 'visitors', 'headcount', 'size',
               'party', '人数', '团队人数')
LINKED_RECEIPT_NAMES = ('linked_receipt', 'decision_receipt', 'continuation_receipt',
                        'old_receipt', 'original_receipt', 'source_receipt', 'receipt_ref',
                        '关联接续', '原接续编号')

SHEET_ID_NAMES = ('sheet', 'sheet_id', 'sheet_key', 'sheet_name', 'table', 'table_id',
                  'table_name', 'board', 'board_id', 'board_name', 'name', 'sheet_ref',
                  'table_ref', '签到表', '表名', '表号', '表格')
STALL_NAMES = ('stall', 'stall_key', 'stall_id', 'stall_name', 'booth', 'booth_key',
               'booth_id', 'stop', 'stop_key', 'stop_id', 'destination', 'destination_key',
               'target_stop', 'craft', 'craft_key', 'craft_name', 'venue', 'unit_key',
               '摊位', '摊位号', '摊点', '去向')
UNIT_NAMES = ('unit', 'time_unit', 'clock_unit', 'timebase', 'time_base', 'base_unit',
              'record_unit', 'units', 'time_units', 'clock_units', 'unit_of_time',
              'time_unit_name', '时间单位', '计时单位', '单位')
SCHEMA_NAMES = ('schema', 'schema_version', 'schemaVersion', 'version', 'board_schema',
                'table_schema', 'sheet_schema', '结构版本')
ROWS_NAMES = ('rows', 'entries', 'records', 'signins', 'sign_ins', 'checkins', 'check_ins',
              'items', 'line_items', 'row_list', 'data', '行记录', '记录行', '签到记录')

MOMENT_NAMES = ('time', 'time_of_day', 'clock', 'clock_time', 'at', 'slot', 'moment',
                'scheduled_at', 'start_at', 'checkin_at', 'checkin_time', 'session_at',
                'arrival_at', 'signin_time', 'clock_seconds', 'clock_minutes',
                'time_seconds', 'time_minutes', 'seconds_of_day', 'second_of_day',
                'minutes_of_day', 'minute_of_day', 'moment_seconds', 'moment_minutes',
                '时刻', '时间', '签到时刻', '开场时刻')
DELAY_NAMES = ('delay', 'delay_seconds', 'delay_minutes', 'delay_sec', 'delay_min',
               'delayed', 'delay_value', 'minutes_delayed', 'seconds_delayed',
               'delayed_minutes', 'delayed_seconds', 'late', 'late_seconds',
               'late_minutes', 'late_sec', 'late_min', 'latency', 'offset', 'start_delay',
               'wait', 'wait_seconds', 'wait_minutes', 'waiting', 'waiting_seconds',
               'waiting_minutes', '延误', '延迟', '迟到', '晚点', '等候')
DURATION_NAMES = ('duration', 'duration_seconds', 'duration_minutes', 'duration_sec',
                  'duration_min', 'length', 'length_seconds', 'length_minutes',
                  'session_duration', 'demo_duration', 'activity_duration', 'activity_minutes',
                  'session_minutes', 'minutes', 'mins', 'seconds', 'secs', '时长', '历时',
                  '耗时', '持续时间', '持续')
ROW_ID_NAMES = ('id', 'row_id', 'ref', 'reference', 'number', 'no', 'row_number', '行号', '编号')
SESSION_NAMES = ('session', 'session_id', 'session_key', 'session_label', 'session_name',
                 'label', 'name', 'title', 'show', 'slot_label', '场次', '场次名称', '场')
CAPACITY_NAMES = ('capacity', 'capacity_total', 'total_capacity', 'max_visitors', '容量', '上限')
HEADCOUNT_NAMES = ('headcount', 'current_people', 'people_count', 'visitors_count', 'occupied',
                   'used_capacity', 'current_visitors', '在场人数', '现有人数')
READY_NAMES = ('ready', 'accepting', 'present', 'open', 'is_open', 'available', 'accepting_new',
               '可接待', '在摊', '开放')

CLOCK_RE = re.compile(r'^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})(?:\s*[:：]\s*(\d{1,2}))?\s*$')
CN_CLOCK_RE = re.compile(r'^\s*(\d{1,2})\s*[点时]\s*(?:(\d{1,2})\s*分?)?\s*(半|一刻|三刻)?\s*$')
CN_NUM_CLOCK_RE = re.compile(
    r'^\s*([零一二两三四五六七八九十]+)\s*[点时]\s*'
    r'(?:([零一二两三四五六七八九十]+)\s*分?)?\s*(半|一刻|三刻)?\s*$')
CN_DIGITS = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
             '六': 6, '七': 7, '八': 8, '九': 9}


def chinese_number(text):
    """Convert a small Chinese numeral (0–59) such as 十三 / 三十 / 三十五."""
    if not isinstance(text, str) or not text:
        return None
    if text == '十':
        return 10
    if '十' in text:
        left, _, right = text.partition('十')
        tens = CN_DIGITS.get(left, 1) if left else 1
        ones = CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(text) == 1 and text in CN_DIGITS:
        return CN_DIGITS[text]
    return None
SESSION_CLOCK_RE = re.compile(r'(\d{1,2})\s*[:：点时]\s*(\d{1,2})')


def configure(db):
    db.execute(f'''CREATE TABLE IF NOT EXISTS {REVIEW_TABLE}(
        review_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        at INTEGER NOT NULL,
        adopted_sheet TEXT NOT NULL,
        destination TEXT,
        sheet_count INTEGER NOT NULL,
        request_hash TEXT NOT NULL,
        result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute(f'CREATE INDEX IF NOT EXISTS idx_{REVIEW_TABLE}_scope ON {REVIEW_TABLE}(scope)')


def pick(data, names):
    """Return the first present, non-None value under any of ``names``."""
    if not isinstance(data, dict):
        return None
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def pick_entry(data, names):
    """Like :func:`pick` but also return the matched key name."""
    if not isinstance(data, dict):
        return None, None
    for name in names:
        if name in data and data[name] is not None:
            return name, data[name]
    return None, None


def as_int(value, label, minimum=0, maximum=10**12):
    """Tolerant integer admission (int, integral float or digit string)."""
    if isinstance(value, bool):
        raise ValueError(f'{label} must be an integer')
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str):
        cleaned = value.strip()
        if re.fullmatch(r'[+-]?\d+', cleaned):
            number = int(cleaned)
        else:
            raise ValueError(f'{label} must be an integer')
    else:
        raise ValueError(f'{label} must be an integer')
    if not minimum <= number <= maximum:
        raise ValueError(f'{label} must be between {minimum} and {maximum}')
    return number


def parse_unit(value, default=CANONICAL_UNIT):
    """Normalize a unit token to ``'second'`` or ``'minute'``."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError('time unit must be text')
    if isinstance(value, (int, float)):
        # A bare factor is accepted: 60 means minute-scaled, 1 means seconds.
        if int(value) == 60:
            return 'minute'
        if int(value) == 1:
            return 'second'
        raise ValueError(f'unsupported time unit factor: {value}')
    if not isinstance(value, str) or not value.strip():
        raise ValueError('time unit must be text')
    cleaned = re.sub(r'[\s_\-]+', '', value.strip().casefold())
    if cleaned in {token.replace(' ', '') for token in SECOND_TOKENS} or cleaned in SECOND_TOKENS:
        return 'second'
    if cleaned in {token.replace(' ', '') for token in MINUTE_TOKENS} or cleaned in MINUTE_TOKENS:
        return 'minute'
    # Tolerate tokens such as "minutes-of-day" / "secs_since_midnight".
    if 'minute' in cleaned or cleaned in {'min', 'mins', '分', '分钟'}:
        return 'minute'
    if 'second' in cleaned or cleaned in {'sec', 'secs', '秒'}:
        return 'second'
    raise ValueError(f'unsupported time unit: {value!r} (use second or minute)')


def parse_clock_text(raw):
    """Parse an absolute clock label (``13:30``, ``13：30``, ``13点半``).

    Returns seconds since midnight, or ``None`` when the text is not a clock.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    match = CLOCK_RE.match(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        second = int(match.group(3) or 0)
    else:
        cn = CN_CLOCK_RE.match(text)
        cn_num = CN_NUM_CLOCK_RE.match(text) if cn is None else None
        if cn_num is not None:
            hour = chinese_number(cn_num.group(1))
            if cn_num.group(3) == '半':
                minute = 30
            elif cn_num.group(3) == '一刻':
                minute = 15
            elif cn_num.group(3) == '三刻':
                minute = 45
            elif cn_num.group(2):
                minute = chinese_number(cn_num.group(2))
            else:
                minute = 0
            second = 0
            if hour is None or minute is None:
                return None
        elif cn is not None:
            hour = int(cn.group(1))
            if cn.group(3) == '半':
                minute = 30
            elif cn.group(3) == '一刻':
                minute = 15
            elif cn.group(3) == '三刻':
                minute = 45
            else:
                minute = int(cn.group(2) or 0)
            second = 0
        else:
            return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f'clock time out of range: {raw!r}')
    return hour * 3600 + minute * 60 + second


def session_key(value):
    """Canonical grouping key for the same scheduled session across sheets."""
    if value is None:
        return None
    if not isinstance(value, str):
        return str(value)
    clock = parse_clock_text(value)
    if clock is not None:
        return f'{clock // 3600:02d}:{(clock % 3600) // 60:02d}'
    import unicodedata
    cleaned = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    match = SESSION_CLOCK_RE.search(cleaned)
    if match and ':' in value or ('点' in value or '时' in value):
        h, m = int(match.group(1)), int(match.group(2))
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f'{h:02d}:{m:02d}'
    return cleaned


def convert_field(raw, unit, role, label):
    """Convert one moment/delay/duration value to canonical seconds."""
    clock = parse_clock_text(raw) if isinstance(raw, str) else None
    if clock is not None and role == 'moment':
        return clock
    if clock is not None and role in ('delay', 'duration'):
        # A duration written as a clock-like span (e.g. "00:10") is a span.
        return clock
    number = as_int(raw, label, minimum=0, maximum=10**9)
    seconds = number * UNIT_FACTOR[unit]
    if role == 'moment' and seconds > 86399:
        raise ValueError(f'{label} ({number} {unit}s) is not a time of day')
    if role in ('delay', 'duration') and seconds > 7 * 86400:
        raise ValueError(f'{label} ({number} {unit}s) is too large')
    return seconds


def unit_from_key(key_name, fallback):
    """A matched field name may itself encode the unit (``delay_minutes``)."""
    if not isinstance(key_name, str):
        return fallback
    lowered = key_name.strip().casefold()
    if any(token in lowered for token in ('minute', 'min')) or lowered in {'minutes', 'mins', 'm'}:
        return 'minute'
    if any(token in lowered for token in ('second', 'sec')) or lowered in {'seconds', 'secs', 's'}:
        return 'second'
    return fallback


def _text_id(value, label, maximum=MAX_ID_LEN):
    if isinstance(value, bool):
        raise ValueError(f'{label} must be text')
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be a non-empty identifier')
    value = value.strip()
    if len(value) > maximum:
        raise ValueError(f'{label} must be at most {maximum} characters')
    return value


def parse_row(raw_row, sheet_unit, sheet_id, index):
    if not isinstance(raw_row, dict):
        raise ValueError(f'sheet {sheet_id!r} row {index} must be an object')
    row_label = f'sheet {sheet_id!r} row {index}'
    row_id_raw = pick(raw_row, ROW_ID_NAMES)
    session_raw = pick(raw_row, SESSION_NAMES)
    row_id = _text_id(row_id_raw, 'row id') if row_id_raw is not None else f'{sheet_id}-row-{index}'
    session = session_key(session_raw) if session_raw is not None else (row_id if row_id_raw is None else session_key(row_id_raw))

    moment_key, moment_raw = pick_entry(raw_row, MOMENT_NAMES)
    delay_key, delay_raw = pick_entry(raw_row, DELAY_NAMES)
    duration_key, duration_raw = pick_entry(raw_row, DURATION_NAMES)

    moment_unit = unit_from_key(moment_key, parse_unit(pick(raw_row, ('time_unit', 'clock_unit')), sheet_unit))
    delay_unit = unit_from_key(delay_key, parse_unit(pick(raw_row, ('delay_unit',)), sheet_unit))
    duration_unit = unit_from_key(duration_key, parse_unit(pick(raw_row, ('duration_unit',)), sheet_unit))

    moment = convert_field(moment_raw if moment_raw is not None else 0, moment_unit, 'moment',
                           f'{row_label}.time')
    delay = convert_field(delay_raw if delay_raw is not None else 0, delay_unit, 'delay',
                          f'{row_label}.delay')
    duration = convert_field(duration_raw if duration_raw is not None else 0, duration_unit,
                             'duration', f'{row_label}.duration')

    capacity_raw = pick(raw_row, CAPACITY_NAMES)
    headcount_raw = pick(raw_row, HEADCOUNT_NAMES)
    ready_raw = pick(raw_row, READY_NAMES)
    capacity = as_int(capacity_raw, f'{row_label}.capacity', 0, 100000) if capacity_raw is not None else None
    headcount = as_int(headcount_raw, f'{row_label}.headcount', 0, 100000) if headcount_raw is not None else None
    ready = None
    if ready_raw is not None:
        if isinstance(ready_raw, bool):
            ready = ready_raw
        elif isinstance(ready_raw, str):
            ready = ready_raw.strip().casefold() in {'true', 'yes', '1', 'open', 'accepting',
                                                     'present', '可接待', '在摊', '开放', '是'}
        elif type(ready_raw) is int and ready_raw in (0, 1):
            ready = bool(ready_raw)

    begin = moment + delay
    end = begin + duration
    return {
        'row_id': row_id,
        'session': session,
        'session_label': str(session_raw) if session_raw is not None else None,
        'moment_seconds': moment,
        'delay_seconds': delay,
        'duration_seconds': duration,
        'begin_seconds': begin,
        'end_seconds': end,
        'units': {'moment': moment_unit, 'delay': delay_unit, 'duration': duration_unit},
        'raw': {'moment': moment_raw, 'delay': delay_raw, 'duration': duration_raw},
        'capacity': capacity,
        'headcount': headcount,
        'ready': ready,
    }


def parse_sheet(raw_sheet, index):
    if not isinstance(raw_sheet, dict):
        raise ValueError(f'sheets[{index}] must be an object')
    sheet_id = _text_id(pick(raw_sheet, SHEET_ID_NAMES), 'sheet identifier')
    stall_raw = pick(raw_sheet, STALL_NAMES)
    stall = _text_id(stall_raw, 'stall identifier') if stall_raw is not None else sheet_id

    schema_raw = pick(raw_sheet, SCHEMA_NAMES)
    schema = None
    schema_unit = None
    if schema_raw is not None:
        schema = as_int(schema_raw, 'schema', 1, 99)
        # Board schema 1 is the legacy second-based board; schema 2 is the
        # migrated minute-based board (mirrors strategy.observation).
        schema_unit = {1: 'second', 2: 'minute'}.get(schema)
    unit = parse_unit(pick(raw_sheet, UNIT_NAMES), default=schema_unit or CANONICAL_UNIT)

    raw_rows = pick(raw_sheet, ROWS_NAMES)
    if not isinstance(raw_rows, list) or not 1 <= len(raw_rows) <= MAX_ROWS_PER_SHEET:
        raise ValueError(f'sheet {sheet_id!r} needs 1–{MAX_ROWS_PER_SHEET} rows')
    rows = [parse_row(row, unit, sheet_id, position) for position, row in enumerate(raw_rows, 1)]
    return {
        'sheet': sheet_id,
        'stall': stall,
        'unit': unit,
        'schema': schema,
        'rows': rows,
        'label': _text_id(pick(raw_sheet, ('label', 'title', 'name')), 'sheet label')
        if pick(raw_sheet, ('label', 'title', 'name')) is not None and not isinstance(
            pick(raw_sheet, ('label', 'title', 'name')), (dict, list)) else sheet_id,
    }


def parse_anchor_specs(raw_anchors):
    if raw_anchors is None:
        return []
    if isinstance(raw_anchors, (str, dict)):
        raw_anchors = [raw_anchors]
    if not isinstance(raw_anchors, list):
        raise ValueError('anchors must be a list')
    specs = []
    for item in raw_anchors:
        if isinstance(item, str):
            key = session_key(item)
            specs.append({'key': key, 'label': item, 'sheets': None})
        elif isinstance(item, dict):
            key_raw = pick(item, ('session', 'session_id', 'key', 'label', 'name', 'moment',
                                  'anchor', '场次', '对照时刻'))
            key = session_key(key_raw) if key_raw is not None else None
            sheets_raw = item.get('sheets') or item.get('sheet_ids') or item.get('members')
            sheets = None
            if isinstance(sheets_raw, list):
                sheets = [_text_id(member, 'anchor sheet') for member in sheets_raw]
            elif isinstance(sheets_raw, str):
                sheets = [sheets_raw]
            specs.append({'key': key, 'label': str(key_raw) if key_raw is not None else None,
                          'sheets': sheets})
        else:
            raise ValueError('each anchor must be a session label or an object')
    return [spec for spec in specs if spec['key']]


def build_anchors(sheets, specs):
    """Group rows that denote the same physical session across sheets."""
    groups = {}
    order = []

    def add(key, label, sheet, row):
        if not key:
            return
        if key not in groups:
            groups[key] = {'key': key, 'label': label or key, 'members': []}
            order.append(key)
        group = groups[key]
        if any(member['sheet'] == sheet['sheet'] for member in group['members']):
            return
        group['members'].append({
            'sheet': sheet['sheet'], 'stall': sheet['stall'], 'row_id': row['row_id'],
            'unit': row['units']['moment'], 'moment_raw': row['raw']['moment'],
            'moment_seconds': row['moment_seconds'],
        })

    # Explicit anchor specs first (they may restrict the participating sheets).
    for spec in specs:
        key = spec['key']
        for sheet in sheets:
            if spec['sheets'] is not None and sheet['sheet'] not in spec['sheets']:
                continue
            matches = [row for row in sheet['rows'] if row['session'] == key]
            if matches:
                add(key, spec['label'], sheet, matches[0])
        groups.setdefault(key, {'key': key, 'label': spec['label'] or key, 'members': []})
        if key not in order:
            order.append(key)

    # Automatic anchors: identical normalized session keys shared by sheets.
    for sheet in sheets:
        for row in sheet['rows']:
            add(row['session'], row['session_label'] or row['session'], sheet, row)

    anchors = []
    for key in dict.fromkeys(order):
        group = groups.get(key)
        if not group or len({m['sheet'] for m in group['members']}) < 2:
            continue
        moments = [member['moment_seconds'] for member in group['members']]
        delta = max(moments) - min(moments)
        representations = [{
            'sheet': member['sheet'], 'stall': member['stall'], 'unit': member['unit'],
            'raw_moment': member['moment_raw'], 'moment_seconds': member['moment_seconds'],
        } for member in group['members']]
        anchor = {
            'session': key, 'label': group['label'], 'members': group['members'],
            'representations': representations,
            'equal': delta == 0, 'delta_seconds': delta,
            'equivalent_units': delta == 0 and len({m['unit'] for m in group['members']}) > 1,
        }
        anchors.append(anchor)
    return anchors


def detect_unit_warnings(anchors):
    """Report anchors whose declared units do not reconcile the shared moment."""
    warnings = []
    for anchor in anchors:
        if anchor['equal']:
            continue
        for member in anchor['members']:
            raw = member['raw_moment']
            if not isinstance(raw, int) or isinstance(raw, bool):
                continue
            inferred = 'minute' if member['unit'] == 'second' else 'second'
            candidate = raw * UNIT_FACTOR[inferred]
            others = [m['moment_seconds'] for m in anchor['members']
                      if m['sheet'] != member['sheet']]
            if others and all(abs(candidate - other) <= 1 for other in others):
                warnings.append({
                    'code': 'unit_mismatch_suspected',
                    'session': anchor['session'], 'sheet': member['sheet'],
                    'declared_unit': member['unit'], 'inferred_unit': inferred,
                    'raw_moment': raw, 'reconciled_seconds': candidate,
                })
    return warnings


def parse_connection(value):
    """Normalize the shuttle/接驳 deadline to seconds since midnight."""
    if value is None:
        return None
    if isinstance(value, dict):
        value = pick(value, ('at', 'departure_at', 'depart_at', 'deadline', 'time', 'clock',
                             'departure_time', '发车时刻'))
    if value is None:
        return None
    clock = parse_clock_text(value) if isinstance(value, str) else None
    if clock is not None:
        return clock
    return as_int(value, 'connection_at', 0, 86399)


def _context_sources(data):
    """Flat request fields plus nested ``context``/``group``/``transfer`` objects.

    Flat top-level fields take precedence; nested objects are accepted so
    callers can describe the group/transfer context as a sub-document.
    """
    sources = [data]
    for name in ('context', 'group', 'group_context', 'transfer', 'connection_context'):
        nested = data.get(name)
        if isinstance(nested, dict):
            sources.append(nested)
    return sources


def _pick_context(names, data):
    for source in _context_sources(data):
        value = pick(source, names)
        if value is not None:
            return value
    return None


def parse_context(data, sheets):
    slot_raw = _pick_context(SLOT_NAMES, data)
    slot = None
    if slot_raw is not None:
        clock = parse_clock_text(slot_raw) if isinstance(slot_raw, str) else None
        slot = clock if clock is not None else as_int(slot_raw, 'slot', 0, 86399)
    connection_value = _pick_context(CONNECTION_NAMES, data)
    connection_at = parse_connection(connection_value)
    budget_minutes_raw = _pick_context(BUDGET_MINUTES_NAMES, data)
    minutes_left = as_int(budget_minutes_raw, 'minutes_left', 1, 1440) \
        if budget_minutes_raw is not None else None
    party_raw = _pick_context(PARTY_NAMES, data)
    party_size = as_int(party_raw, 'party_size', 1, 100000) if party_raw is not None else None
    target = _pick_context(TARGET_SESSION_NAMES, data)
    target_session = session_key(target) if target is not None else None
    return {
        'slot_seconds': slot,
        'connection_at_seconds': connection_at,
        'minutes_left': minutes_left,
        'budget_end_seconds': slot + minutes_left * 60 if slot is not None and minutes_left is not None else None,
        'party_size': party_size,
        'target_session': target_session,
    }


def select_target_rows(sheet, context, anchors):
    """Pick the evaluated row(s) for a sheet under the review context."""
    target = context['target_session']
    if target is not None:
        matches = [row for row in sheet['rows'] if row['session'] == target
                   or row['row_id'] == target]
        return matches
    anchor_keys = [anchor['session'] for anchor in anchors
                   if any(member['sheet'] == sheet['sheet'] for member in anchor['members'])]
    if anchor_keys:
        for key in anchor_keys:
            matches = [row for row in sheet['rows'] if row['session'] == key]
            if matches:
                return matches
    return sheet['rows'][:1]


def plan_candidate(sheet, row, context):
    """Evaluate one stall sheet row against the transfer/budget constraints."""
    connection_at = context['connection_at_seconds']
    budget_end = context['budget_end_seconds']
    reasons = []
    catches = True
    if connection_at is not None and row['end_seconds'] > connection_at:
        catches = False
        reasons.append('misses_shuttle_connection')
    if budget_end is not None and row['end_seconds'] > budget_end:
        catches = False
        reasons.append('exceeds_group_time_budget')
    if row['ready'] is False:
        catches = False
        reasons.append('stall_not_accepting')
    party = context['party_size']
    if party is not None and row['capacity'] is not None and row['headcount'] is not None:
        free = row['capacity'] - row['headcount']
        if free < party:
            catches = False
            reasons.append('insufficient_seats')
    miss_by = max(0, row['end_seconds'] - connection_at) if connection_at is not None else 0
    slack = (connection_at - row['end_seconds']) if connection_at is not None else None
    wait_extra = max(0, row['delay_seconds'] - 0)  # delay already shifts begin; kept for clarity
    return {
        'sheet': sheet['sheet'],
        'stall': sheet['stall'],
        'sheet_unit': sheet['unit'],
        'schema': sheet['schema'],
        'row_id': row['row_id'],
        'session': row['session'],
        'moment_seconds': row['moment_seconds'],
        'delay_seconds': row['delay_seconds'],
        'duration_seconds': row['duration_seconds'],
        'begin_seconds': row['begin_seconds'],
        'end_seconds': row['end_seconds'],
        'moment_minutes': round(row['moment_seconds'] / 60, 3),
        'delay_minutes': round(row['delay_seconds'] / 60, 3),
        'duration_minutes': round(row['duration_seconds'] / 60, 3),
        'begin_minutes': round(row['begin_seconds'] / 60, 3),
        'end_minutes': round(row['end_seconds'] / 60, 3),
        'connection_at_seconds': connection_at,
        'gap_seconds': slack,
        'miss_by_seconds': miss_by,
        'miss_by_minutes': round(miss_by / 60, 3),
        'wait_extra_seconds': miss_by,
        'wait_extra_minutes': round(miss_by / 60, 3),
        'catches_connection': catches if connection_at is not None else None,
        'feasible': not reasons,
        'reasons': reasons,
        'unit_provenance': row['units'],
        'capacity': row['capacity'],
        'headcount': row['headcount'],
        'ready': row['ready'],
    }


def evaluate(data):
    """Pure calibration + continuation engine.  Returns the full result."""
    if isinstance(data, list):
        data = {'sheets': data}
    if not isinstance(data, dict):
        raise ValueError('calibration request must be an object')
    review_id_raw = pick(data, REVIEW_ID_NAMES)
    scope = _text_id(pick(data, SCOPE_NAMES) or 'market-street', 'scope')
    at = as_int(pick(data, AT_NAMES) or 0, 'at', 0, 2**31 - 1)

    raw_sheets = pick(data, SHEETS_NAMES)
    if not isinstance(raw_sheets, list) or not 1 <= len(raw_sheets) <= MAX_SHEETS:
        raise ValueError(f'sheets must contain 1–{MAX_SHEETS} sheet objects (40 stalls max)')
    sheets = [parse_sheet(raw, index) for index, raw in enumerate(raw_sheets, 1)]
    total_rows = sum(len(sheet['rows']) for sheet in sheets)
    if total_rows > MAX_TOTAL_ROWS:
        raise ValueError(f'too many rows: {total_rows} (limit {MAX_TOTAL_ROWS})')

    specs = parse_anchor_specs(pick(data, ANCHORS_NAMES))
    anchors = build_anchors(sheets, specs)
    unit_warnings = detect_unit_warnings(anchors)
    calibrated = bool(anchors) and all(anchor['equal'] for anchor in anchors) and not unit_warnings

    context = parse_context(data, sheets)
    if context['slot_seconds'] is None:
        # Default the group clock to the shared anchor moment (the 13:30 场).
        anchor_moments = [m['moment_seconds'] for anchor in anchors for m in anchor['members']]
        if anchor_moments:
            context['slot_seconds'] = min(anchor_moments)

    candidates = []
    for sheet in sheets:
        target_rows = select_target_rows(sheet, context, anchors)
        for row in target_rows:
            candidates.append(plan_candidate(sheet, row, context))

    feasible = [candidate for candidate in candidates if candidate['feasible']]
    # Deterministic unique ordering: earliest finish, then earliest start, then
    # stable sheet/stall/row identifiers.  Unit-equivalent inputs normalize to
    # identical seconds and therefore reach the identical winner.
    ranked = sorted(feasible, key=lambda c: (
        c['end_seconds'], c['begin_seconds'], c['sheet'], c['stall'], c['row_id']))
    winner = ranked[0] if ranked else None

    if review_id_raw is None:
        fingerprint = payload_hash({'sheets': sheets, 'context': context, 'anchors': anchors})
        review_id = 'tc-' + blake2s(fingerprint.encode(), digest_size=8).hexdigest()
    else:
        review_id = _text_id(review_id_raw, 'review_id', MAX_ID_LEN)

    anchor_report = [{
        'session': anchor['session'], 'label': anchor['label'], 'equal': anchor['equal'],
        'delta_seconds': anchor['delta_seconds'],
        'equivalent_units': anchor['equivalent_units'],
        'representations': anchor['representations'],
        'members': anchor['members'],
    } for anchor in anchors]
    sheet_report = [{
        'sheet': sheet['sheet'], 'stall': sheet['stall'], 'label': sheet['label'],
        'unit': sheet['unit'], 'schema': sheet['schema'], 'row_count': len(sheet['rows']),
        'rows': [{k: row[k] for k in ('row_id', 'session', 'moment_seconds', 'delay_seconds',
                                      'duration_seconds', 'begin_seconds', 'end_seconds', 'units')}
                 for row in sheet['rows']],
    } for sheet in sheets]

    compact_results = [{
        'key': candidate['stall'], 'sheet': candidate['sheet'], 'row_id': candidate['row_id'],
        'score': round((candidate['gap_seconds'] if candidate['gap_seconds'] is not None
                        else 0) / 60, 5),
        'reason': 'calibrated_continuation',
        'planned_start': candidate['begin_seconds'], 'planned_end': candidate['end_seconds'],
        'planned_start_minutes': candidate['begin_minutes'],
        'planned_end_minutes': candidate['end_minutes'],
        'catches_connection': candidate['catches_connection'],
        'feasible': True,
    } for candidate in ranked]

    warnings = list(unit_warnings)
    if not anchors:
        warnings.append({'code': 'no_shared_anchor',
                         'message': 'No shared session anchor across sheets; units trusted as declared'})
    if anchors and not all(anchor['equal'] for anchor in anchors):
        warnings.append({'code': 'anchor_mismatch',
                         'message': 'Shared sessions normalize to different moments under declared units'})
    if winner is None:
        warnings.append({'code': 'no_viable_continuation',
                         'message': 'No sheet row satisfies the connection and budget constraints'})

    result = {
        # Business number and its common aliases.
        'review_id': review_id, 'id': review_id, 'review': review_id,
        'calibration_id': review_id, 'check_id': review_id, 'number': review_id,
        'receipt': review_id, 'review_number': review_id,
        'scope': scope, 'at': at,
        'rule': 'time-calibration-review-v1',
        'status': 'calibrated' if calibrated else ('calibration_conflict' if anchors else 'unanchored'),
        'decision': 'unique_continuation' if winner is not None else 'no_viable_continuation',
        'decision_code': 'unique_continuation' if winner is not None else 'no_viable_continuation',
        'route_decision': 'adopt_sheet' if winner is not None else 'none',
        'outcome': 'one_destination' if winner is not None else 'none',
        'verdict': 'calibrated_continuation' if winner is not None else 'no_viable_continuation',
        'calibrated': calibrated,
        'canonical_unit': CANONICAL_UNIT,
        'mixed_sheets': len(sheets) > 1,
        'sheet_count': len(sheets),
        'stall_count': len({sheet['stall'] for sheet in sheets}),
        'row_count': total_rows,
        'anchor_count': len(anchors),
        'anchors': anchor_report,
        'unit_equivalences': [{'session': a['session'], 'same_moment_seconds': a['equal'],
                               'representations': a['representations']}
                              for a in anchors if a['equivalent_units']],
        'unit_warnings': warnings,
        'calibration': {'canonical_unit': CANONICAL_UNIT, 'sheets': sheet_report,
                        'anchors': anchor_report, 'warnings': warnings},
        'sheets': sheet_report,
        'context': context,
        'connection': {'at': context['connection_at_seconds'],
                       'at_minutes': (round(context['connection_at_seconds'] / 60, 3)
                                      if context['connection_at_seconds'] is not None else None)},
        'candidates': candidates,
        'results': compact_results,
        'ranked': [candidate['stall'] for candidate in ranked],
        'ranked_sheets': [candidate['sheet'] for candidate in ranked],
        # The single destination and the sheet it was adopted from.
        'destination': winner['stall'] if winner else None,
        'destination_key': winner['stall'] if winner else None,
        'destination_stop': winner['stall'] if winner else None,
        'final_destination': winner['stall'] if winner else None,
        'selected': winner['stall'] if winner else None,
        'selected_stop': winner['stall'] if winner else None,
        'next_stop': winner['stall'] if winner else None,
        'target': winner['stall'] if winner else None,
        'chosen_destination': winner['stall'] if winner else None,
        'adopted_sheet': winner['sheet'] if winner else None,
        'adopted_sheet_id': winner['sheet'] if winner else None,
        'adopted_table': winner['sheet'] if winner else None,
        'used_sheet': winner['sheet'] if winner else None,
        'source_sheet': winner['sheet'] if winner else None,
        'provenance_sheet': winner['sheet'] if winner else None,
        'destination_sheet': winner['sheet'] if winner else None,
        'chosen_sheet': winner['sheet'] if winner else None,
        'chosen_sheet_id': winner['sheet'] if winner else None,
        'sheet': winner['sheet'] if winner else None,
        'sheet_id': winner['sheet'] if winner else None,
        'table': winner['sheet'] if winner else None,
        'used_table': winner['sheet'] if winner else None,
        'source': winner['sheet'] if winner else None,
        'adopted': winner['sheet'] if winner else None,
        'provenance': {'sheet': winner['sheet'], 'stall': winner['stall'],
                        'row_id': winner['row_id']} if winner else None,
        'adopted_stall': winner['stall'] if winner else None,
        'adoption': {'sheet': winner['sheet'], 'stall': winner['stall'],
                     'row_id': winner['row_id'], 'session': winner['session'],
                     'moment_seconds': winner['moment_seconds'],
                     'delay_seconds': winner['delay_seconds'],
                     'duration_seconds': winner['duration_seconds'],
                     'end_seconds': winner['end_seconds'],
                     'catches_connection': winner['catches_connection']} if winner else None,
        'continuation': winner,
        'continuation_detail': winner,
        'winner': winner,
        'destination_count': 1 if winner is not None else 0,
        'warnings': [w.get('code') if isinstance(w, dict) else w for w in warnings],
        'warning_details': warnings,
        'reused': False,
    }
    return result


def _linked_receipt(db, data, result):
    linked_id = pick(data, LINKED_RECEIPT_NAMES)
    if linked_id is None:
        return None
    row = db.execute('SELECT receipt,scope,epoch,item,result FROM dispatch_receipt WHERE receipt=?',
                     (str(linked_id),)).fetchone()
    if row is None:
        return {'receipt': str(linked_id), 'exists': False}
    stored = json.loads(row['result'])
    return {'receipt': row['receipt'], 'scope': row['scope'], 'epoch': row['epoch'],
            'selected': row['item'], 'exists': True,
            'continuation': {'selected': stored.get('selected'),
                             'receipt': stored.get('receipt') or row['receipt']}}


def review(db, data):
    """Action: run a calibration review and persist one immutable review set."""
    result = evaluate(data)
    review_id = result['review_id']
    # The idempotency fingerprint covers the semantic planning inputs only:
    # canonical seconds, identifiers and the group/connection context.  Cosmetic
    # labels or key ordering must not turn a retry into a different review.
    signature = payload_hash({
        'review_id': review_id, 'scope': result['scope'], 'at': result['at'],
        'context': result['context'], 'candidates': result['candidates'],
    })
    previous = db.execute(
        f'SELECT request_hash,result FROM {REVIEW_TABLE} WHERE review_id=?', (review_id,)).fetchone()
    if previous is not None:
        if previous['request_hash'] != signature:
            raise ServiceError(409, 'calibration_review_conflict',
                               'This calibration number was already used for different sheets')
        stored = json.loads(previous['result'])
        return {**stored, 'reused': True}

    active = editions.active(db, required=False)
    if active and active.get('edition') is not None:
        result['edition'] = active['edition']
        result['epoch'] = active['epoch']
    linked = _linked_receipt(db, data, result)
    if linked is not None:
        result['linked_continuation'] = linked

    serialized = encode(result)
    try:
        db.execute(
            f'''INSERT INTO {REVIEW_TABLE}(review_id,scope,at,adopted_sheet,destination,
                    sheet_count,request_hash,result)
                VALUES(?,?,?,?,?,?,?,?)''',
            (review_id, result['scope'], result['at'], result['adopted_sheet'] or '',
             result['destination'], result['sheet_count'], signature, serialized))
    except sqlite3.IntegrityError:
        # Concurrent identical retries race on the primary key: replay the
        # single committed review instead of inserting a second set.
        raced = db.execute(
            f'SELECT request_hash,result FROM {REVIEW_TABLE} WHERE review_id=?', (review_id,)).fetchone()
        if raced is None:
            raise
        if raced['request_hash'] != signature:
            raise ServiceError(409, 'calibration_review_conflict',
                               'This calibration number was already used for different sheets')
        return {**json.loads(raced['result']), 'reused': True}
    return result


def read_review(db, data):
    """Read a stored calibration review by its original review number."""
    review_id = pick(data, REVIEW_ID_NAMES)
    if review_id is None:
        raise ValueError('review_id is required')
    review_id = _text_id(review_id, 'review_id', MAX_ID_LEN)
    row = db.execute(f'SELECT * FROM {REVIEW_TABLE} WHERE review_id=?', (review_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'calibration_review_not_found',
                           f'No calibration review numbered {review_id}')
    stored = json.loads(row['result'])
    return {**stored, 'review_id': row['review_id'], 'created_at': row['created_at'],
            'reused': False}


def list_reviews(db, data):
    limit = editions.integer(data.get('limit', 25), 'limit', 1, 100)
    scope_raw = data.get('scope')
    scope = _text_id(scope_raw, 'scope') if scope_raw is not None else None
    sql = f'''SELECT review_id,scope,at,adopted_sheet,destination,sheet_count,created_at
              FROM {REVIEW_TABLE}'''
    args = []
    if scope is not None:
        sql += ' WHERE scope=?'
        args.append(scope)
    sql += ' ORDER BY rowid DESC LIMIT ?'
    args.append(limit)
    items = [dict(row) for row in db.execute(sql, tuple(args)).fetchall()]
    return {'reviews': items, 'items': items, 'count': len(items)}


# Descriptive aliases for callers that prefer other vocabulary.
calibrate = review
calibrate_sheets = review
run_calibration = review
run_review = review
issue_review = review
review_calibration = review
review_time = review
calibration_review = review
get_review = read_review
read_calibration = read_review
read_time_calibration = read_review
get_calibration = read_review
list_calibrations = list_reviews


# --- Pure helper entry points (also convenient for direct domain tests) ------

def to_seconds(value, unit=CANONICAL_UNIT):
    """Convert a unit-bearing time/delay/duration value to canonical seconds."""
    parsed_unit = parse_unit(unit)
    clock = parse_clock_text(value) if isinstance(value, str) else None
    if clock is not None:
        return clock
    return as_int(value, 'time value', 0, 10**9) * UNIT_FACTOR[parsed_unit]


def normalize_sheet(sheet, index=1):
    """Parse and normalize one sign-in sheet without touching the database."""
    return parse_sheet(sheet, index)


def normalize_sheets(sheets):
    """Parse and normalize a list of sign-in sheets."""
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise ValueError(f'sheets must contain 1–{MAX_SHEETS} objects')
    return [parse_sheet(sheet, index) for index, sheet in enumerate(sheets, 1)]


def calibrate_batch(sheets, anchors=None, **context):
    """Run the pure calibration + continuation engine on raw sheet payloads."""
    data = {'sheets': sheets}
    if anchors is not None:
        data['anchors'] = anchors
    data.update(context)
    return evaluate(data)


def review_sheets(db, data):
    """Most descriptive action-handler alias."""
    return review(db, data)


def read_calibration_review(db, data):
    return read_review(db, data)
