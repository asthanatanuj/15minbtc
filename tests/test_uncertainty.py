import math
import unittest

import numpy as np

from btc15.selection_validation import selection_reliability
from btc15.paper import Settings
from btc15.uncertainty import probabilities, volatility_statistics
from btc15.uncertainty_lab import ExecutionStudyStore, latest_uncertainty
from btc15.uncertainty_lab import UncertaintyLab
from btc15.uncertainty import SCHEMA as UNCERTAINTY_SCHEMA
from btc15.model import model_hash
from btc15.research_store import ResearchStore
from btc15.index_queue_lab import TrialSettings
from tests.test_index_queue import forecast
from tests.test_index_queue import micro, model as queue_model
from tests.test_profitability import quote
from tests.test_review import WorkspaceFiles, NOW
import json
import sqlite3
from unittest.mock import patch


class UncertaintyTests(unittest.TestCase):
    def series(self, end=4000):
        t = np.arange(end-3600, end+1, 5, dtype=float)
        return np.column_stack([t, t+.1, 100*np.exp(.0001*np.sin(np.arange(len(t))*.7))])

    def test_late_corrections_and_future_index_values_cannot_change_variance(self):
        a = self.series()
        expected = volatility_statistics(a, 4000)
        extra = [[3995, 4010, 10000], [4005, 4000, 10000]]
        b = np.array(sorted([*a.tolist(), *extra]))
        self.assertEqual(volatility_statistics(b, 4000), expected)
        self.assertLessEqual(expected['latest_variance_receipt'], 4001)
        self.assertLessEqual(expected['latest_variance_event'], 4000)

    def test_a_large_recent_return_increases_variance_and_is_not_clipped(self):
        a = self.series()
        base = volatility_statistics(a, 4000)
        a[-1, 2] *= 1.01
        jump = volatility_statistics(a, 4000)
        self.assertGreater(jump['adaptive_variance'], base['adaptive_variance']*100)
        self.assertGreater(jump['volatility_surge'], 2)
        self.assertGreaterEqual(jump['adaptive_variance'], .5*jump['variance_1m'])

    def test_gaps_and_incomplete_windows_are_rejected(self):
        a = self.series()
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
            volatility_statistics(a[100:], 4000)
        with self.assertRaisesRegex(ValueError, 'Gap'):
            volatility_statistics(np.delete(a, [100, 101, 102], axis=0), 4000)

    def test_distributions_have_correct_symmetry_and_heavier_extreme_tails(self):
        for family in ['normal', 'student4', 'student8']:
            self.assertEqual(float(probabilities(0, family, 1)), .5)
            self.assertAlmostEqual(float(probabilities(-2, family, 1)), 1-float(probabilities(2, family, 1)))
            self.assertLess(float(probabilities(1, family, 2)), float(probabilities(1, family, 1)))
        self.assertGreater(float(probabilities(-4, 'student4', 1)), float(probabilities(-4, 'normal', 1)))
        with self.assertRaises(ValueError):
            probabilities(float('nan'), 'normal', 1)


class SelectionReliabilityTests(unittest.TestCase):
    def row(self, **changes):
        return dict(ticker='x', source_created=10, quote_at=11, received_at=12, observed=12,
                    close_time=100, p_yes=.85, actual_yes=0, yes_bid=.69, yes_ask=.7,
                    no_bid=.29, no_ask=.3, volatility_surge=3, **changes)

    def test_repeated_snapshots_do_not_create_independent_market_counts(self):
        r = self.row()
        result = selection_reliability([r]*100, Settings())
        self.assertEqual(result['entry_candidates']['markets'], 1)
        self.assertEqual(result['entry_candidates']['accuracy'], 0)
        self.assertAlmostEqual(result['entry_candidates']['forecast_minus_outcome'], .85)
        self.assertEqual(result['volatility_surge:2..1e+12']['markets'], 1)

    def test_first_entry_candidate_is_not_replaced_by_later_correct_direction(self):
        early = self.row()
        later = {**early, 'source_created': 20, 'quote_at': 21, 'received_at': 22, 'observed': 22, 'p_yes': .1}
        result = selection_reliability([later, early], Settings())
        self.assertEqual(result['entry_candidates']['correct'], 0)
        self.assertEqual(result['all']['markets'], 1)

    def test_costs_and_timestamp_alignment_are_part_of_candidate_validation(self):
        r = {**self.row(), 'yes_bid': .82, 'yes_ask': .83}
        self.assertNotIn('entry_candidates', selection_reliability([r], Settings()))
        with self.assertRaisesRegex(ValueError, 'noncausal'):
            selection_reliability([{**r, 'source_created': 13}], Settings())


class UncertaintyExecutionTests(WorkspaceFiles):
    def setUp(self):
        super().setUp()
        self.store = ExecutionStudyStore(self.temp/'study.sqlite3')
        self.addCleanup(self.store.db.close)
        self.cfg = TrialSettings(entry_grace_seconds=60)

    def emit(self, at=NOW, cutoff=NOW):
        f = forecast(at=cutoff, forecast_created_at=at)
        self.store.emit('study', 'uncertainty', 'new', f,
                        {'as_of': at, 'volatility_surge': 3}, .9, at)
        return dict(self.store.db.execute('SELECT * FROM emitted ORDER BY created_at DESC LIMIT 1').fetchone())

    def current(self, delay, at, cutoff=NOW, p=.9):
        return {('uncertainty_d'+str(delay), 'x'):
                dict(created_at=at, cutoff=cutoff, p_yes=p, model_id='new')}

    def test_each_delay_requires_its_own_later_source_quote_and_recheck(self):
        raw = self.emit()
        for delay in [5, 15, 30]:
            policy = f'uncertainty_d{delay}_5'
            self.assertTrue(self.store.attempt('study', policy, raw, quote(NOW+1), NOW+1, self.cfg))
            at = NOW+delay
            self.store.process('study', {'x': [quote(at)]}, self.current(delay, at), at, self.cfg)
            self.assertIsNone(self.store.db.execute('SELECT 1 FROM trial_entries WHERE policy=?', (policy,)).fetchone())
            at += 2
            self.store.process('study', {'x': [quote(at)]}, self.current(delay, at), at, self.cfg)
            r = self.store.db.execute('SELECT * FROM trial_entries WHERE policy=?', (policy,)).fetchone()
            self.assertEqual(r['entry_at'], at)
            self.assertLessEqual(r['cost'], 10)
            self.assertFalse(self.store.attempt('study', policy, raw, quote(at), at, self.cfg))

    def test_long_delay_cannot_fill_after_minute_deadline_and_can_retry_next_minute(self):
        raw = self.emit(NOW+30)
        self.assertFalse(self.store.attempt('study', 'uncertainty_d30_5', raw, quote(NOW+31), NOW+31, self.cfg))
        self.assertEqual(self.store.db.execute('SELECT state FROM attempts').fetchone()[0], 'too_late')
        raw = self.emit(NOW+60, NOW+60)
        self.assertTrue(self.store.attempt('study', 'uncertainty_d30_5', raw, quote(NOW+61), NOW+61, self.cfg))
        self.store.process('study', {'x': [quote(NOW+92)]}, self.current(30, NOW+92, NOW+60), NOW+92, self.cfg)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM trial_entries').fetchone()[0], 1)

    def test_a_wrong_model_alias_or_unregistered_delay_is_rejected(self):
        raw = self.emit()
        for policy in ['other_d5_5', 'uncertainty_d1_5', 'uncertainty_d5_15']:
            with self.assertRaises(ValueError):
                self.store.attempt('study', policy, raw, quote(NOW+1), NOW+1, self.cfg)

    def test_selected_reliability_uses_official_labels_and_one_market(self):
        raw = self.emit()
        self.store.forecast('study', 'uncertainty', 'new', {**raw, **quote(NOW+1)}, .9, NOW+1)
        self.assertEqual(self.store.selection_summary('study', self.cfg), {})
        self.store.settle([dict(ticker='x', close_time=NOW+300, actual_yes=0, confirmed_at=NOW+301)], {}, NOW+301, self.cfg)
        r = self.store.selection_summary('study', self.cfg)['uncertainty']['entry_candidates']
        self.assertEqual(r['markets'], 1)
        self.assertEqual(r['correct'], 0)

    def test_display_hides_expired_predictions(self):
        raw = self.emit()
        path = self.temp/'status.json'
        path.write_text(json.dumps({'latest': {'uncertainty': raw}}))
        self.assertEqual(latest_uncertainty(path, NOW+1)['shadow_p'], .9)
        self.assertIsNone(latest_uncertainty(path, NOW+16))

    def test_worker_issues_all_controls_before_quotes_and_keeps_account_disabled(self):
        root = self.temp/'workspace'
        (root/'artifacts').mkdir(parents=True)
        (root/'data').mkdir()
        new = dict(schema=UNCERTAINTY_SCHEMA, family='normal', sd_scale=1., created_at=NOW-1100)
        new['model_id'] = model_hash(new)
        old = {**queue_model(), 'created_at': NOW-1100}
        old['model_id'] = model_hash(old)
        for name, value in [('new', new), ('queue', old)]:
            (root/f'artifacts/{name}.json').write_text(json.dumps(value))
        policies = [f'{name}_d{delay}_5' for name in ['baseline', 'index_queue', 'gaussian_index', 'uncertainty'] for delay in [5, 15, 30]]
        registry = dict(trial_id='forward', model_path='artifacts/new.json', queue_model_path='artifacts/queue.json',
                        model_id=new['model_id'], queue_model_id=old['model_id'], baseline_model_id='baseline',
                        gaussian_model_id='gaussian', created_at=NOW-1000, evaluation_start=NOW-900,
                        evaluation_end=NOW+86400, development_review_at=NOW+1000, latencies=[5, 15, 30],
                        entry_settings={'entry_grace_seconds': 60}, primary_policy='uncertainty_d5_5',
                        diagnostic_policies=[p for p in policies if p != 'uncertainty_d5_5'])
        (root/'artifacts/uncertainty_trial.json').write_text(json.dumps(registry))
        data = ResearchStore(root/'data/research.sqlite3')
        with data.db:
            for at in range(NOW-3700, NOW+1):
                data.sample('brti', str(at), at, at+.1, {'value': 100*math.exp(.0001*math.sin(at*.07))})
            data.sample('coinbase_micro', str(NOW), NOW, NOW+.1, micro())
        data.close()
        with sqlite3.connect(root/'data/paper.sqlite3') as c:
            c.execute('CREATE TABLE minute_forecasts(cutoff,details)')
            c.execute('INSERT INTO minute_forecasts VALUES(?,?)', (NOW, json.dumps(forecast())))
        c.close()
        with sqlite3.connect(root/'data/lead.sqlite3') as c:
            c.execute('CREATE TABLE quotes(ticker,quote_at,received_at,yes_bid,yes_ask,no_bid,no_ask,fee,slippage)')
        c.close()
        with sqlite3.connect(root/'data/feedback.sqlite3') as c:
            c.execute('CREATE TABLE outcomes(ticker,close_time,actual_yes,confirmed_at)')
        c.close()
        class Once:
            done = False
            def is_set(self): return self.done
            def wait(self, seconds): self.done = True
        with patch('btc15.uncertainty_lab.time.time', return_value=NOW+1):
            UncertaintyLab(root, Once(), Settings(paper_entries_enabled=False, trade_alerts_enabled=False)).run()
        status = json.loads((root/'artifacts/uncertainty/status.json').read_text())
        self.assertNotIn('error', status)
        self.assertEqual(set(status['latest']), {'baseline', 'index_queue', 'gaussian_index', 'uncertainty'})
        self.assertFalse(status['automatic_promotion'])
        with sqlite3.connect(root/'data/uncertainty_trials.sqlite3') as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM emitted').fetchone()[0], 4)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM trial_entries').fetchone()[0], 0)
        c.close()
        self.assertFalse((root/'data/paper_orders.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()
