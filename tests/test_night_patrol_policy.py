"""Night-shift frost patrol dispatch policy.

These tests pin the business rules from the duty brief:

* the crop-group cap only blocks a single group from monopolising the dispatch
  when other groups have qualified plots (concentration stays allowed when no
  alternative group reaches the confidence floor);
* missing/None/NaN/non-finite confidence plots and plots without a bound probe
  are never selected; every selected plot clears the confidence floor;
* probe statistics in the dispatch rows and in the deduplicated recheck list
  reconcile exactly, including plots sharing one probe;
* every recheck moment stays within the plot deadline and the maximum interval.
"""
import math
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from orchardwatch.domain import InputError, OrchardKeeper, finite_unit
from orchardwatch.engine import OrchardDesk
from orchardwatch.frost_calibration.contracts import Selection
from orchardwatch.patrol_orders.contracts import Instruction
from orchardwatch.patrol_orders.outcome import PatrolCard, issue, schedule_recheck

AT = 10_000
ACTOR = OrchardKeeper('night-desk', frozenset({'orchard'}), operator=True)


def record(rid, group, sensor, confidence, baseline=1.0, recheck=600, until=100_000, **meta):
    details = {'sensor': sensor, 'baseline': baseline,
               'recheck_seconds': recheck, 'zone': 'valley', 'profiles': ['screened']}
    if confidence is not _OMIT:
        details['confidence'] = confidence
    details.update(meta)
    return {'id': rid, 'label': f'Frost patrol {rid}', 'group': group,
            'text': f'frost patrol {rid}', 'tags': [], 'roles': [],
            'begin': 0, 'until': until, 'updated': 0, 'meta': details}


_OMIT = object()


def request(context, limit=10, at=AT, text='frost patrol'):
    return {'text': text, 'at': at, 'limit': limit,
            'context': {'zone': 'valley', 'fit': 'screened', 'schema': 2, **context}}


def publish(desk, records, config=None):
    return desk.publish({'expected_cursor': 0, 'effective': AT,
                         'patch': {'records': records, 'signals': [], 'rules': [], 'holds': [],
                                   'config': config or {}}})


class NightPatrolCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = OrchardDesk(Path(self.tmp.name) / 'night.sqlite', lambda: AT)

    def decide(self, req):
        return self.desk.decide(req, ACTOR)

    def assertBounds(self, result, req):
        floor = req['context'].get('confidence_floor', 0)
        max_interval = req['context'].get('max_recheck_seconds')
        for item in result['items']:
            self.assertTrue(math.isfinite(item['confidence']))
            self.assertGreaterEqual(item['confidence'], floor - 1e-9)
            self.assertTrue(item['sensor'])
            self.assertLessEqual(item['recheck_at'], item['reading_deadline'])
            if max_interval is not None:
                self.assertLessEqual(item['recheck_at'], req['at'] + max_interval)

    def test_group_cap_balances_when_other_groups_qualify(self):
        records = [record(f'ap-{i}', 'apricot', f'P-AP-{i}', 0.95, baseline=2.5) for i in range(1, 6)]
        records += [record(f'pe-{i}', 'pear', f'P-PE-{i}', 0.8, baseline=0.6) for i in range(1, 3)]
        records.append(record('pl-1', 'plum', 'P-PL-1', 0.75, baseline=0.4))
        publish(self.desk, records)

        req = request({'group_cap': 2, 'confidence_floor': 0.6})
        result = self.decide(req)

        self.assertEqual(result['status'], 'verify-sensor-baseline')
        ids = [item['id'] for item in result['items']]
        self.assertEqual(ids, ['ap-1', 'ap-2', 'pe-1', 'pe-2', 'pl-1'])
        counts = Counter(item['group'] for item in result['items'])
        self.assertEqual(counts['apricot'], 2)
        self.assertLessEqual(max(counts.values()), 2)
        self.assertEqual(set(counts), {'apricot', 'pear', 'plum'})

        policy = result['group_policy']
        self.assertTrue(policy['applied'])
        self.assertTrue(policy['enabled'])
        self.assertEqual(policy['cap'], 2)
        self.assertEqual(policy['mode'], 'balanced')
        self.assertEqual(policy['source'], 'request')
        self.assertEqual(policy['group_counts'], {'apricot': 2, 'pear': 2, 'plum': 1})
        self.assertGreaterEqual(policy['cap_skipped'], 3)

        reconciliation = result['probe_reconciliation']
        self.assertTrue(reconciliation['totals_match'])
        self.assertEqual(reconciliation['dispatch_order_count'], 5)
        self.assertEqual(reconciliation['dispatch_probe_count'], 5)
        self.assertEqual(reconciliation['checklist_entry_count'], 5)
        self.assertEqual(reconciliation['checklist_probe_count'], 5)
        self.assertEqual(reconciliation['probes_only_in_dispatch'], [])
        self.assertEqual(reconciliation['probes_only_in_checklist'], [])
        self.assertBounds(result, req)

    def test_missing_null_nan_and_low_confidence_plots_are_excluded(self):
        records = [
            record('cf-good', 'apple', 'P-GOOD', 0.9, baseline=1.0),
            record('cf-null', 'apple', 'P-NULL', None, baseline=1.0),
            record('cf-strnan', 'apple', 'P-STRNAN', 'NaN', baseline=1.0),
            record('cf-low', 'apple', 'P-LOW', 0.2, baseline=1.0),
            record('cf-calibrated', 'apple', 'P-CAL', _OMIT, baseline=1.5),
            record('cf-no-probe', 'apple', '', 0.9, baseline=1.0),
        ]
        publish(self.desk, records)
        req = request({'confidence_floor': 0.5, 'group_cap': 20})
        result = self.decide(req)

        selected = {item['id'] for item in result['items']}
        self.assertEqual(selected, {'cf-good', 'cf-calibrated'})
        by_id = {item['id']: item for item in result['items']}
        self.assertAlmostEqual(by_id['cf-calibrated']['confidence'], 0.817574, places=5)
        exclusions = result['ordering']['exclusions']
        self.assertEqual(exclusions['confidence-invalid'], 2)  # null and the "NaN" text marker
        self.assertEqual(exclusions['below-confidence'], 1)   # cf-low
        self.assertEqual(exclusions['missing-probe'], 1)      # cf-no-probe
        self.assertBounds(result, req)

    def test_nan_confidence_never_issues_a_card(self):
        self.assertIsNone(finite_unit(float('nan')))
        self.assertIsNone(finite_unit(float('inf')))
        self.assertIsNone(finite_unit(None))
        self.assertIsNone(finite_unit('NaN'))
        self.assertIsNone(finite_unit(True))
        self.assertEqual(finite_unit(0.7), 0.7)

        nan_hit = SimpleNamespace(
            record=SimpleNamespace(station_details={}, group='apple', key='nan-1', until=1000),
            readings_basis={'calibrated_probability': float('nan'), 'feature_source': 'schema-2'})
        with self.assertRaises(InputError):
            PatrolCard.from_hit(nan_hit, 0, {})

        query = SimpleNamespace(patrol_settings={'priority_confidence': 0.7}, at=0)
        manual = issue(query, Selection((nan_hit,), {}))
        self.assertIsInstance(manual, Instruction)
        self.assertEqual(manual.status, 'manual-review')

        missing_hit = SimpleNamespace(
            record=SimpleNamespace(station_details={}, group='apple', key='miss-1', until=1000),
            readings_basis={})
        self.assertEqual(issue(query, Selection((missing_hit,), {})).status, 'manual-review')

    def test_shared_probe_statistics_reconcile_between_dispatch_and_checklist(self):
        records = [
            record('sh-a', 'apricot', 'SHARED-7', 0.9, recheck=600),
            record('sh-b', 'pear', 'SHARED-7', 0.85, recheck=1200),
            record('sh-c', 'plum', 'SOLO-9', 0.8, recheck=900),
        ]
        publish(self.desk, records)
        req = request({'confidence_floor': 0.5})
        result = self.decide(req)

        sensor_counts = Counter(item['sensor'] for item in result['items'])
        self.assertEqual(sensor_counts, {'SHARED-7': 2, 'SOLO-9': 1})

        rec = result['probe_reconciliation']
        self.assertTrue(rec['totals_match'])
        self.assertEqual(rec['dispatch_order_count'], 3)
        self.assertEqual(rec['dispatch_probe_count'], 2)
        self.assertEqual(rec['checklist_entry_count'], 2)
        self.assertEqual(rec['checklist_probe_count'], 2)
        self.assertEqual(rec['probe_order_counts'], {'SHARED-7': 2, 'SOLO-9': 1})
        self.assertEqual(rec['shared_probe_count'], 1)
        shared = rec['shared_probes'][0]
        self.assertEqual(shared['sensor'], 'SHARED-7')
        self.assertEqual(shared['order_count'], 2)
        self.assertEqual(sorted(shared['plot_ids']), ['sh-a', 'sh-b'])
        self.assertEqual(shared['earliest_recheck_at'], AT + 600)

        checklist = result['shift_readiness']['next_inspections']
        self.assertEqual({row['location'] for row in checklist}, {'SHARED-7', 'SOLO-9'})
        shared_row = next(row for row in checklist if row['location'] == 'SHARED-7')
        self.assertEqual(shared_row['at'], AT + 600)
        self.assertEqual(result['shift_readiness']['probe_count'], 2)
        self.assertEqual(result['operational_checks']['probe_count'], 2)
        self.assertEqual(result['operational_checks']['probe_reconciliation'], rec)
        self.assertEqual(result['shift_readiness']['probe_reconciliation'], rec)

    def test_recheck_time_cannot_cross_deadline_or_max_interval(self):
        # Deadline clamp through the full duty entry.
        publish(self.desk, [record('rc-dead', 'apple', 'P-RC-DEAD', 0.9,
                                   recheck=1200, until=AT + 500)])
        result = self.decide(request({'confidence_floor': 0.5}))
        item = result['items'][0]
        self.assertEqual(item['recheck_at'], AT + 500)
        self.assertEqual(item['recheck_at'], item['reading_deadline'])
        self.assertLessEqual(item['recheck_at'], item['reading_deadline'])

        # Maximum interval clamp in the scheduler itself.
        self.assertEqual(schedule_recheck(AT, 1200, 10**9, {'max_recheck_seconds': 300}), AT + 300)
        self.assertEqual(schedule_recheck(AT, 1200, AT + 200, {}), AT + 200)
        self.assertEqual(schedule_recheck(AT, 600, 10**9, {}), AT + 600)

        # A ticket-level max interval is honoured for emitted orders.
        second = OrchardDesk(Path(self.tmp.name) / 'night2.sqlite', lambda: AT)
        second.publish({'expected_cursor': 0, 'effective': AT,
                        'patch': {'records': [record('rc-max', 'apple', 'P-RC-MAX', 0.9, recheck=120)],
                                  'signals': [], 'rules': [], 'holds': [], 'config': {}}})
        req = request({'confidence_floor': 0.5, 'max_recheck_seconds': 300})
        bounded = second.decide(req, ACTOR)
        bounded_item = bounded['items'][0]
        self.assertEqual(bounded_item['recheck_at'], AT + 120)
        self.assertLessEqual(bounded_item['recheck_at'], AT + 300)
        self.assertBounds(bounded, req)

    def test_cap_does_not_bind_when_no_other_group_qualifies(self):
        records = [record(f'es-a{i}', 'apricot', f'P-ES-A{i}', 0.9, baseline=2.0) for i in range(1, 5)]
        records.append(record('es-p-low', 'pear', 'P-ES-P1', 0.2, baseline=0.4))
        records.append(record('es-p-null', 'pear', 'P-ES-P2', None, baseline=0.4))
        publish(self.desk, records)

        req = request({'group_cap': 2, 'confidence_floor': 0.6, 'limit': 10})
        result = self.decide(req)
        self.assertEqual({item['group'] for item in result['items']}, {'apricot'})
        self.assertEqual(len(result['items']), 4)
        policy = result['group_policy']
        self.assertFalse(policy['applied'])
        self.assertEqual(policy['mode'], 'concentrated')
        self.assertEqual(policy['reason'], 'single-qualified-group')
        self.assertEqual(policy['group_counts'], {'apricot': 4})
        self.assertEqual(result['ordering']['exclusions']['below-confidence'], 1)
        self.assertEqual(result['ordering']['exclusions']['confidence-invalid'], 1)
        self.assertTrue(result['probe_reconciliation']['totals_match'])
        self.assertBounds(result, req)

    def test_disabled_cap_allows_full_concentration(self):
        records = [record(f'dc-ap-{i}', 'apricot', f'P-DC-AP-{i}', 0.95, baseline=2.5) for i in range(1, 6)]
        records += [record(f'dc-pe-{i}', 'pear', f'P-DC-PE-{i}', 0.8, baseline=0.6) for i in range(1, 3)]
        records.append(record('dc-pl-1', 'plum', 'P-DC-PL-1', 0.75, baseline=0.4))
        publish(self.desk, records)

        req = request({'group_cap_enabled': False, 'confidence_floor': 0.6, 'limit': 10})
        result = self.decide(req)
        counts = Counter(item['group'] for item in result['items'])
        self.assertEqual(len(result['items']), 8)
        self.assertEqual(counts['apricot'], 5)
        policy = result['group_policy']
        self.assertFalse(policy['enabled'])
        self.assertFalse(policy['applied'])
        self.assertEqual(policy['reason'], 'cap-disabled')
        self.assertTrue(result['probe_reconciliation']['totals_match'])
        self.assertBounds(result, req)

    def test_ranking_config_group_cap_is_enforced(self):
        records = [record(f'rc-ap-{i}', 'apricot', f'P-RC-AP-{i}', 0.95, baseline=2.5) for i in range(1, 6)]
        records += [record(f'rc-pe-{i}', 'pear', f'P-RC-PE-{i}', 0.8, baseline=0.6) for i in range(1, 3)]
        publish(self.desk, records, config={'ranking': {'group_cap': 2}})

        req = request({'confidence_floor': 0.6})
        result = self.decide(req)
        policy = result['group_policy']
        self.assertEqual(policy['source'], 'ranking')
        self.assertEqual(policy['cap'], 2)
        self.assertTrue(policy['applied'])
        counts = Counter(item['group'] for item in result['items'])
        self.assertEqual(counts['apricot'], 2)
        self.assertEqual(counts['pear'], 2)
        self.assertTrue(result['probe_reconciliation']['totals_match'])
        self.assertBounds(result, req)

    def test_repeated_decisions_and_batch_keep_reconciliation_stable(self):
        records = [
            record('bt-a', 'apricot', 'SHARED-B', 0.9, recheck=600),
            record('bt-b', 'pear', 'SHARED-B', 0.85, recheck=600),
        ]
        publish(self.desk, records)
        req = request({'confidence_floor': 0.5})
        first = self.decide(req)
        again = self.decide(req)
        self.assertEqual(first, again)
        batch = self.desk.batch([req, req], ACTOR)
        self.assertEqual(batch['results'][0], first)
        self.assertEqual(batch['reconciliation']['selected_rows'], 2 * len(first['items']))
        self.assertTrue(first['probe_reconciliation']['totals_match'])


if __name__ == '__main__':
    unittest.main()
