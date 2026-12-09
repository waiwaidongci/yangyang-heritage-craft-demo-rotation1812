"""Regression tests for the mixed-unit time-calibration review (校时复核).

Covers the afternoon bamboo/basket sign-in incident:

* equivalent moments/delays/durations in minutes vs seconds converge to the
  same canonical plan and continuation;
* a mixed-sheet review returns exactly one destination and names the adopted
  sheet;
* the 13:30 anchor is verified across the minute-based bamboo table and the
  second-based basket table (basket's 1200 s delay is exactly 20 minutes);
* retries (including concurrent ones) reuse the single persisted review set;
* stored reviews and the older dispatch continuations stay readable by their
  original numbers;
* a 40-stall calibration returns inside one second;
* CLI/HTTP/alias/shim entry points expose the same contract.
"""
import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from service.application import Application
from service.domain import calibration, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests.test_operator import OperatorSetup

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / 'fixtures' / 'time-calibration.json'
ACTION = calibration.ACTION
READ_ACTION = calibration.READ_ACTION

STORY_PAYLOAD = {
    'review_id': 'tc-afternoon-1330',
    'scope': 'market-street',
    'at': 1300,
    'connection_at': '13:40',
    'party_size': 4,
    'sheets': [
        {
            'sheet': 'bamboo-new', 'stall': 'bamboo-weave', 'unit': 'minute', 'schema': 2,
            'label': '午后竹编摊新签到表（分钟）',
            'rows': [{'session': '13:30', 'time': 810, 'delay': 0, 'duration': 10,
                      'label': '十三点半那场'}],
        },
        {
            'sheet': 'basket-old', 'stall': 'basket-weaving', 'unit': 'second', 'schema': 1,
            'label': '织篮摊旧签到表（秒）',
            'rows': [{'session': '13:30', 'time': 48600, 'delay': 1200, 'duration': 600,
                      'label': '十三点半那场'}],
        },
    ],
}


class CalibrationSetup:
    def start(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'calibration.sqlite3'
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS,
                                workflow.REPLAY_ACTIONS)

    def invoke(self, action, data):
        return self.app.dispatch(action, data)[0]

    def review_rows(self):
        with self.app.storage.connection() as db:
            return db.execute(f'SELECT count(*) FROM {calibration.REVIEW_TABLE}').fetchone()[0]


class UnitNormalizationTests(unittest.TestCase):
    def test_minute_and_second_values_are_equivalent(self):
        self.assertEqual(calibration.to_seconds(810, 'minute'), 48600)   # 13:30
        self.assertEqual(calibration.to_seconds(48600, 'second'), 48600)
        self.assertEqual(calibration.to_seconds(20, 'minute'), 1200)    # 多等二十分钟
        self.assertEqual(calibration.to_seconds(1200, 'second'), 1200)
        self.assertEqual(calibration.to_seconds(10, 'minute'), 600)
        self.assertEqual(calibration.to_seconds(600, 'second'), 600)

    def test_clock_labels_parse_independently_of_unit(self):
        self.assertEqual(calibration.parse_clock_text('13:30'), 48600)
        self.assertEqual(calibration.parse_clock_text('13:30:00'), 48600)
        self.assertEqual(calibration.parse_clock_text('13：40'), 49200)
        self.assertEqual(calibration.parse_clock_text('13点半'), 48600)
        self.assertEqual(calibration.parse_clock_text('十三点半'), 48600)
        self.assertEqual(calibration.parse_clock_text('13点30分'), 48600)
        self.assertIsNone(calibration.parse_clock_text('not-a-clock'))

    def test_unit_tokens_cover_both_vocabularies(self):
        self.assertEqual(calibration.parse_unit('minute'), 'minute')
        self.assertEqual(calibration.parse_unit('minutes'), 'minute')
        self.assertEqual(calibration.parse_unit('min'), 'minute')
        self.assertEqual(calibration.parse_unit('分钟'), 'minute')
        self.assertEqual(calibration.parse_unit('second'), 'second')
        self.assertEqual(calibration.parse_unit('SECONDS'), 'second')
        self.assertEqual(calibration.parse_unit('secs'), 'second')
        self.assertEqual(calibration.parse_unit('秒'), 'second')
        self.assertEqual(calibration.parse_unit(None), 'second')  # service base is seconds
        with self.assertRaises(ValueError):
            calibration.parse_unit('fortnight')

    def test_equivalent_payloads_produce_identical_canonical_plans(self):
        minute = {
            'review_id': 'equiv-minute', 'connection_at': 49200,
            'sheets': [{'sheet': 'm-table', 'stall': 'same-stall', 'unit': 'minute', 'rows': [
                {'session': '13:30', 'time': 810, 'delay': 20, 'duration': 10}]}],
        }
        second = {
            'review_id': 'equiv-second', 'connection_at': 49200,
            'sheets': [{'sheet': 's-table', 'stall': 'same-stall', 'unit': 'second', 'rows': [
                {'session': '13:30', 'time': 48600, 'delay': 1200, 'duration': 600}]}],
        }
        left = calibration.evaluate(minute)['candidates'][0]
        right = calibration.evaluate(second)['candidates'][0]
        canonical_fields = ('moment_seconds', 'delay_seconds', 'duration_seconds',
                           'begin_seconds', 'end_seconds', 'gap_seconds', 'miss_by_seconds',
                           'feasible', 'catches_connection', 'reasons')
        for field in canonical_fields:
            self.assertEqual(left[field], right[field], field)
        self.assertEqual(left['end_seconds'], 50400)  # 13:30 + 20m delay + 10m demo
        self.assertEqual(left['miss_by_minutes'], 20)

    def test_field_name_suffixes_encode_units(self):
        result = calibration.evaluate({
            'review_id': 'suffix-fields', 'shuttle_at': '13:40',
            'sheets': [{'sheet': 'alias-table', 'stall': 'alias-stall', 'rows': [
                {'session': '13:30', 'clock': '13:30', 'delay_minutes': 0,
                 'duration_minutes': 10}]}],
        })
        candidate = result['candidates'][0]
        self.assertEqual(candidate['moment_seconds'], 48600)
        self.assertEqual(candidate['duration_seconds'], 600)
        self.assertEqual(candidate['end_seconds'], 49200)
        self.assertTrue(candidate['feasible'])
        self.assertEqual(result['selected'], 'alias-stall')

    def test_uses_the_checkin_contract_field_names(self):
        # Mirrors service.domain.strategy.observation schema 2 vocabulary.
        result = calibration.evaluate({
            'review_id': 'checkin-contract', 'connection_at': 49200,
            'entries': [
                {'sheet': 'zhubian-new', 'stall': 'bamboo-weave', 'schema': 2,
                 'rows': [{'session': '13:30', 'minutes_of_day': 810,
                           'minutes_delayed': 0, 'duration_minutes': 10}]},
                {'sheet': 'zhilan-old', 'stall': 'basket-weaving', 'schema': 1,
                 'rows': [{'session': '13:30', 'seconds_of_day': 48600,
                           'seconds_delayed': 1200, 'duration_seconds': 600}]},
            ],
        })
        self.assertEqual(result['sheet_count'], 2)
        self.assertTrue(result['calibrated'])
        self.assertEqual(result['selected'], 'bamboo-weave')
        self.assertEqual(result['adopted_sheet'], 'zhubian-new')
        basket = next(c for c in result['candidates'] if c['sheet'] == 'zhilan-old')
        self.assertEqual(basket['delay_seconds'], 1200)
        self.assertFalse(basket['feasible'])
        self.assertEqual(basket['miss_by_minutes'], 20)


class StoryCalibrationTests(CalibrationSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_mixed_sheets_anchor_and_single_adopted_destination(self):
        result = self.invoke(ACTION, STORY_PAYLOAD)
        self.assertFalse(result['reused'])
        self.assertEqual(result['status'], 'calibrated')
        self.assertTrue(result['calibrated'])
        self.assertTrue(result['mixed_sheets'])
        self.assertEqual(result['sheet_count'], 2)
        self.assertEqual(result['anchor_count'], 1)
        # The 13:30 anchor is the same instant under both unit conventions.
        anchor = result['anchors'][0]
        self.assertEqual(anchor['session'], '13:30')
        self.assertTrue(anchor['equal'])
        self.assertEqual(anchor['delta_seconds'], 0)
        seconds_by_sheet = {m['sheet']: m['moment_seconds'] for m in anchor['members']}
        self.assertEqual(seconds_by_sheet, {'bamboo-new': 48600, 'basket-old': 48600})
        units_by_sheet = {m['sheet']: m['unit'] for m in anchor['members']}
        self.assertEqual(units_by_sheet, {'bamboo-new': 'minute', 'basket-old': 'second'})
        # Exactly one destination, with the adopted sheet stated explicitly.
        self.assertEqual(result['destination_count'], 1)
        self.assertEqual(result['selected'], 'bamboo-weave')
        self.assertEqual(result['destination'], 'bamboo-weave')
        self.assertEqual(result['adopted_sheet'], 'bamboo-new')
        self.assertEqual(result['adopted_table'], 'bamboo-new')
        self.assertEqual(result['adopted_stall'], 'bamboo-weave')
        self.assertEqual(result['decision'], 'unique_continuation')
        # Bamboo new table finishes exactly at the 13:40 shuttle.
        bamboo = next(c for c in result['candidates'] if c['sheet'] == 'bamboo-new')
        self.assertEqual(bamboo['end_seconds'], 49200)
        self.assertEqual(bamboo['gap_seconds'], 0)
        self.assertTrue(bamboo['catches_connection'])
        self.assertTrue(bamboo['feasible'])
        # Basket old table's 1200 s delay is the legendary extra twenty minutes.
        basket = next(c for c in result['candidates'] if c['sheet'] == 'basket-old')
        self.assertEqual(basket['delay_seconds'], 1200)
        self.assertEqual(basket['end_seconds'], 50400)
        self.assertFalse(basket['feasible'])
        self.assertIn('misses_shuttle_connection', basket['reasons'])
        self.assertEqual(basket['miss_by_seconds'], 1200)
        self.assertEqual(basket['miss_by_minutes'], 20)
        # Only the feasible winner is ranked as a result row.
        self.assertEqual([row['key'] for row in result['results']], ['bamboo-weave'])
        self.assertEqual(result['ranked'], ['bamboo-weave'])

    def test_retry_replays_the_single_review_set(self):
        first = self.invoke(ACTION, STORY_PAYLOAD)
        second = self.invoke(ACTION, STORY_PAYLOAD)
        self.assertFalse(first['reused'])
        self.assertTrue(second['reused'])
        self.assertEqual(second['review_id'], first['review_id'])
        self.assertEqual(second['selected'], first['selected'])
        self.assertEqual(second['adopted_sheet'], first['adopted_sheet'])
        self.assertEqual(self.review_rows(), 1)
        # The read action returns the original numbered review.
        stored = self.invoke(READ_ACTION, {'review_id': 'tc-afternoon-1330'})
        self.assertEqual(stored['selected'], 'bamboo-weave')
        self.assertEqual(stored['adopted_sheet'], 'bamboo-new')
        self.assertIn('created_at', stored)
        listed = self.invoke(calibration.LIST_ACTION, {'limit': 10})
        self.assertEqual(listed['count'], 1)
        self.assertEqual(listed['reviews'][0]['review_id'], 'tc-afternoon-1330')

    def test_action_aliases_share_the_same_review_set(self):
        self.invoke(ACTION, STORY_PAYLOAD)
        for alias in ('time-calibration-review', 'review-time-calibration',
                      'calibrate-time-units', 'review-signin-sheets'):
            again = self.invoke(alias, STORY_PAYLOAD)
            self.assertTrue(again['reused'], alias)
            self.assertEqual(again['adopted_sheet'], 'bamboo-new', alias)
        self.assertEqual(self.review_rows(), 1)
        read = self.invoke('read-calibration-review', {'id': 'tc-afternoon-1330'})
        self.assertEqual(read['selected'], 'bamboo-weave')
        for name in (ACTION, 'time-calibration-review', READ_ACTION,
                     calibration.LIST_ACTION, 'read-calibration-review'):
            self.assertIn(name, self.app.actions)

    def test_concurrent_identical_retries_create_one_review(self):
        action = ACTION
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch(action, STORY_PAYLOAD)[0], range(12)))
        self.assertEqual(sum(not item['reused'] for item in results), 1)
        self.assertEqual({item['review_id'] for item in results}, {'tc-afternoon-1330'})
        self.assertEqual(self.review_rows(), 1)

    def test_same_number_different_input_is_conflict(self):
        self.invoke(ACTION, STORY_PAYLOAD)
        changed = {**STORY_PAYLOAD, 'connection_at': 50000,
                   'sheets': STORY_PAYLOAD['sheets'][:1]}
        with self.assertRaises(ServiceError) as raised:
            self.invoke(ACTION, changed)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(raised.exception.code, 'calibration_review_conflict')
        self.assertEqual(self.review_rows(), 1)

    def test_read_unknown_number_is_404(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke(READ_ACTION, {'review_id': 'never-issued'})
        self.assertEqual(raised.exception.status, 404)
        self.assertEqual(raised.exception.code, 'calibration_review_not_found')

    def test_invalid_unit_and_empty_sheets_are_422(self):
        bad_unit = {'review_id': 'bad-unit', 'sheets': [
            {'sheet': 'x', 'stall': 'x', 'unit': 'fortnight', 'rows': [
                {'session': '13:30', 'time': 810}]}]}
        with self.assertRaises(ServiceError) as raised:
            self.invoke(ACTION, bad_unit)
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(raised.exception.code, 'invalid_action_input')
        with self.assertRaises(ValueError):
            calibration.evaluate({'sheets': []})
        with self.assertRaises(ValueError):
            calibration.evaluate({'sheets': [{'sheet': 'x', 'rows': []}]})

    def test_40_stalls_return_within_one_second(self):
        sheets = []
        for index in range(40):
            minute_sheet = index % 2 == 0
            sheets.append({
                'sheet': f'sheet-{index:02d}',
                'stall': f'stall-{index:02d}',
                'unit': 'minute' if minute_sheet else 'second',
                'schema': 2 if minute_sheet else 1,
                'rows': [{
                    'session': '13:30',
                    'time': 810 if minute_sheet else 48600,
                    'delay': 0,
                    'duration': 10 if minute_sheet else 600,
                }],
            })
        payload = {'review_id': 'tc-forty-stalls', 'scope': 'market-street',
                   'at': 1400, 'connection_at': 49200, 'sheets': sheets}
        started = time.perf_counter()
        result = self.invoke(ACTION, payload)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 1.0, f'40-stall calibration took {elapsed:.3f}s')
        self.assertEqual(result['sheet_count'], 40)
        self.assertEqual(len(result['candidates']), 40)
        self.assertEqual(result['anchor_count'], 1)
        self.assertTrue(result['calibrated'])
        self.assertEqual(result['selected'], 'stall-00')
        self.assertEqual(result['adopted_sheet'], 'sheet-00')
        # A retry is also fast and does not add a second review set.
        started = time.perf_counter()
        replay = self.invoke(ACTION, payload)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertTrue(replay['reused'])
        self.assertEqual(self.review_rows(), 1)


class LegacyContinuationCompatibilityTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.issued = self.invoke('decide', self.request)

    def test_old_continuation_remains_queryable_by_original_number(self):
        original = self.invoke('read-decision-receipt', {'receipt': self.request['receipt']})
        self.assertEqual(original['receipt']['selected'], self.issued['selected'])
        self.assertTrue(original['is_active_epoch'])

        payload = {**STORY_PAYLOAD, 'review_id': 'tc-linked-old',
                   'linked_receipt': self.request['receipt']}
        review = self.invoke(ACTION, payload)
        self.assertTrue(review['linked_continuation']['exists'])
        self.assertEqual(review['linked_continuation']['receipt'], self.request['receipt'])
        self.assertEqual(review['linked_continuation']['selected'], self.issued['selected'])

        # The old continuation is untouched and still readable under its number.
        again = self.invoke('read-decision-receipt', {'receipt': self.request['receipt']})
        self.assertEqual(again['receipt']['selected'], self.issued['selected'])
        self.assertEqual(again['receipt']['receipt'], self.request['receipt'])
        # The new review is independently readable under its own number.
        stored = self.invoke(READ_ACTION, {'review_id': 'tc-linked-old'})
        self.assertEqual(stored['adopted_sheet'], 'bamboo-new')


class ScenarioFixtureTests(unittest.TestCase):
    def test_time_calibration_fixture_plays(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'fixture.sqlite3', workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        steps = load_steps(FIXTURE)
        played = play(app, steps)
        self.assertEqual(played['passed'], len(steps))
        self.assertGreaterEqual(len(steps), 9)

    def test_cli_demo_retry_and_action_discovery(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = Path(directory.name) / 'cli-calibration.sqlite3'
        demo = subprocess.run(
            [sys.executable, '-m', 'service', '--db', str(db), 'demo',
             '--scenario', str(FIXTURE)],
            check=False, capture_output=True, text=True, cwd=REPO_ROOT)
        self.assertEqual(demo.returncode, 0, demo.stderr)
        played = json.loads(demo.stdout)
        self.assertEqual(played['passed'], 9)

        retry = subprocess.run(
            [sys.executable, '-m', 'service', '--db', str(db), ACTION, '--json',
             json.dumps(STORY_PAYLOAD)],
            check=False, capture_output=True, text=True, cwd=REPO_ROOT)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        envelope = json.loads(retry.stdout)
        self.assertTrue(envelope['result']['reused'])
        self.assertEqual(envelope['result']['selected'], 'bamboo-weave')

        actions = subprocess.run([sys.executable, '-m', 'service', 'actions'],
                                 check=True, capture_output=True, text=True, cwd=REPO_ROOT)
        names = json.loads(actions.stdout)['actions']
        for name in (ACTION, 'time-calibration-review', 'review-time-calibration',
                     READ_ACTION, 'read-calibration-review', calibration.LIST_ACTION):
            self.assertIn(name, names)

    def test_cli_reports_structured_error_for_unknown_unit(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = Path(directory.name) / 'cli-bad.sqlite3'
        bad = {'review_id': 'cli-bad', 'sheets': [
            {'sheet': 'x', 'stall': 'x', 'unit': 'never', 'rows': [{'time': 1}]}]}
        completed = subprocess.run(
            [sys.executable, '-m', 'service', '--db', str(db), ACTION, '--json',
             json.dumps(bad)],
            check=False, capture_output=True, text=True, cwd=REPO_ROOT)
        self.assertEqual(completed.returncode, 2)
        self.assertIn('"code":"invalid_action_input"', completed.stderr)


class CalibrationHttpTests(CalibrationSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.api = ApiServer(('127.0.0.1', 0), self.app)
        self.addCleanup(self.api.server_close)
        worker = threading.Thread(target=self.api.serve_forever,
                                  kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.api.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode('utf-8') if body is not None else b''
        merged = {'Content-Type': 'application/json'}
        merged.update(headers or {})
        conn.request(method, path, raw, merged)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_http_action_discovery_and_retry(self):
        status, body = self.request('GET', '/v1/actions')
        self.assertEqual(status, 200)
        self.assertIn(ACTION, body['actions'])
        self.assertIn(READ_ACTION, body['actions'])

        status, body = self.request('POST', f'/v1/actions/{ACTION}', STORY_PAYLOAD)
        self.assertEqual(status, 200, body)
        self.assertFalse(body['replayed'])
        self.assertEqual(body['result']['selected'], 'bamboo-weave')
        self.assertEqual(body['result']['adopted_sheet'], 'bamboo-new')

        status, body = self.request('POST', f'/v1/actions/{ACTION}', STORY_PAYLOAD)
        self.assertEqual(status, 200, body)
        self.assertTrue(body['result']['reused'])
        self.assertEqual(self.review_rows(), 1)

        status, body = self.request(
            'POST', f'/v1/actions/{READ_ACTION}', {'review_id': 'tc-afternoon-1330'})
        self.assertEqual(status, 200, body)
        self.assertEqual(body['result']['adopted_sheet'], 'bamboo-new')

    def test_http_idempotency_key_replays_envelope_and_conflicts(self):
        payload = {**STORY_PAYLOAD, 'review_id': 'tc-http-key'}
        headers = {'Idempotency-Key': 'tc-http-idem-1'}
        status, first = self.request('POST', f'/v1/actions/{ACTION}', payload, headers)
        self.assertEqual(status, 200, first)
        self.assertFalse(first['replayed'])
        self.assertEqual(first['result']['review_id'], 'tc-http-key')

        status, replay = self.request('POST', f'/v1/actions/{ACTION}', payload, headers)
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['result'], first['result'])
        # The business review set is still exactly one row.
        with self.app.storage.connection() as db:
            self.assertEqual(
                db.execute(f'SELECT count(*) FROM {calibration.REVIEW_TABLE} '
                           "WHERE review_id='tc-http-key'").fetchone()[0], 1)

        changed = {**payload, 'party_size': 9}
        status, conflict = self.request('POST', f'/v1/actions/{ACTION}', changed, headers)
        self.assertEqual(status, 409)
        self.assertEqual(conflict['error']['code'], 'request_conflict')


class ShimModuleTests(unittest.TestCase):
    def test_compatibility_shims_export_the_api(self):
        from service.domain import (calibration_review, clock_review, signin_calibration,
                                    time_calibration, time_calibration_review, time_review,
                                    timesheet)
        modules = (time_calibration, calibration_review, time_review, timesheet,
                   clock_review, time_calibration_review, signin_calibration)
        for module in modules:
            self.assertTrue(callable(module.review))
            self.assertTrue(callable(module.read_review))
            self.assertTrue(callable(module.configure))
        self.assertIs(time_calibration.review, calibration.review)
        self.assertIs(timesheet.normalize_sheets, calibration.normalize_sheets)
        self.assertIs(signin_calibration.calibrate_signin_sheets, calibration.review)


if __name__ == '__main__':
    unittest.main()
