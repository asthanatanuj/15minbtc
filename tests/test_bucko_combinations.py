import csv
import io
import json
import sqlite3
import unittest

from btcdesk import bucko_combinations as study
from btcdesk.bucko_tracker import evaluate
from test_bucko_tracker import snapshot


def case(index=0, side='UP', confidence=.8, win=1, market=None):
    state = snapshot(side=side)
    item, _ = evaluate(state, 1005)
    item.update(created_at=1000 + index * 60, observed_at=1005 + index * 60,
                due_at=1060 + index * 60, ticker=market or f'M{index // 10}', confidence=confidence,
                state='scored', success=win, current_side_success=win,
                flags_json=json.dumps(item['flags']), snapshot_json=json.dumps(item['snapshot']))
    return item


def prepared(row):
    mask, quality = study.features(row)
    assert quality
    return dict(row, _mask=mask)


def variant(*keys, confidence=.5):
    return dict(id='test', label='Test', family='single', indicators=list(keys), minimum_confidence=confidence)


class FeatureTests(unittest.TestCase):
    def test_catalogue_has_all_singles_pairs_triples_without_duplicate_policies(self):
        variants = study.catalogue()
        policies = {(tuple(r['indicators']), r['minimum_confidence']) for r in variants}
        self.assertEqual(len(policies), len(variants))
        self.assertEqual(len({r['id'] for r in variants}), len(variants))
        self.assertEqual(len([r for r in variants if r['family'] == 'single']), 14)
        from itertools import combinations
        for size in (1, 2, 3):
            for keys in combinations(study.INDICATORS, size):
                self.assertIn((keys, .5), policies)
        self.assertEqual(variants, study.catalogue())

    def test_fvg_is_directional_and_uses_frozen_price(self):
        for side, kind, price in [('UP', 'bull_fvg', 117), ('DOWN', 'bear_fvg', 80)]:
            row = case(side=side)
            saved = json.loads(row['snapshot_json'])
            saved['oracle']['price'] = price
            saved['fvgs'] = [{'kind': kind, 'low': 95, 'high': 102}]
            row['snapshot_json'] = json.dumps(saved)
            self.assertTrue(study.features(row)[0] & study.BITS['fvg_alignment'])
            saved['oracle']['price'] = price + (1 if side == 'UP' else -1)
            row['snapshot_json'] = json.dumps(saved)
            self.assertFalse(study.features(row)[0] & study.BITS['fvg_alignment'])

    def test_confirmation_and_grade_remain_separate_filters(self):
        row = case()
        flags = json.loads(row['flags_json'])
        flags['grade_ab'] = False
        row['flags_json'] = json.dumps(flags)
        mask, _ = study.features(row)
        self.assertTrue(mask & study.BITS['zone_confirmation'])
        self.assertFalse(mask & study.BITS['grade_ab'])
        flags['continuation'] = False
        row['flags_json'] = json.dumps(flags)
        self.assertFalse(study.features(row)[0] & study.BITS['zone_confirmation'])

    def test_strict_variant_matches_original_gate_and_stale_chart_is_excluded(self):
        for key in ['chart_fresh', 'flow_30s', 'confirmed_zone_setup', 'continuation', 'setup_fresh_zone_clear', None]:
            row = case()
            flags = json.loads(row['flags_json'])
            if key:
                flags[key] = False
            row['flags_json'] = json.dumps(flags)
            mask, quality = study.features(row)
            strict = next(v for v in study.VARIANTS if v['id'] == 'strict')
            required = sum(study.BITS[k] for k in strict['indicators'])
            self.assertEqual(quality and mask & required == required, key is None)


class MeasurementTests(unittest.TestCase):
    def test_pending_and_missing_are_not_losses_and_sides_are_separate(self):
        rows = [case(0, win=1), case(1, side='DOWN', win=0), case(2), case(3)]
        rows[2].update(state='pending', success=None)
        rows[3].update(state='unobserved', success=None)
        result = study.Sample([prepared(r) for r in rows]).measure(variant())
        self.assertEqual((result['calls'], result['scored'], result['correct']), (4, 2, 1))
        self.assertEqual((result['pending'], result['unobserved']), (1, 1))
        self.assertEqual(result['success_rate'], .5)
        self.assertEqual(result['by_side']['DOWN'], dict(scored=1, correct=0))

    def test_picking_only_easy_calls_does_not_create_matched_lift(self):
        rows = []
        for index in range(40):
            easy = index < 20
            row = case(index, confidence=.99 if easy else .6, win=1 if easy else index % 2)
            flags = json.loads(row['flags_json']); flags['flow_30s'] = easy
            row['flags_json'] = json.dumps(flags)
            rows.append(prepared(row))
        result = study.Sample(rows).measure(variant('flow_30s'))
        self.assertAlmostEqual(result['lift'], .25)
        self.assertAlmostEqual(result['matched_lift'], 0.)
        self.assertEqual(result['scored_retention'], .5)

    def test_same_difficulty_calls_can_show_positive_matched_lift(self):
        rows = []
        for index in range(40):
            row = case(index, win=index % 2)
            flags = json.loads(row['flags_json']); flags['flow_30s'] = bool(index % 2)
            row['flags_json'] = json.dumps(flags)
            rows.append(prepared(row))
        result = study.Sample(rows).measure(variant('flow_30s'))
        self.assertAlmostEqual(result['matched_lift'], .5)
        self.assertAlmostEqual(result['lift'], .5)

    def test_one_market_cannot_establish_an_improvement(self):
        rows = [prepared(case(i, market='ONE')) for i in range(150)]
        result = study.Sample(rows).measure(variant('flow_30s'))
        self.assertIsNone(result['lift_interval'])
        self.assertFalse(study.eligible(result))

    def test_multiple_comparison_interval_is_wider(self):
        rows = []
        for index in range(160):
            row = case(index, win=int(index % 7 != 0))
            flags = json.loads(row['flags_json']); flags['flow_30s'] = index % 3 != 0
            row['flags_json'] = json.dumps(flags)
            rows.append(prepared(row))
        sample = study.Sample(rows)
        one = sample.measure(variant('flow_30s'), comparisons=1)['lift_interval']
        five = sample.measure(variant('flow_30s'), comparisons=5)['lift_interval']
        self.assertLess(five[0], one[0])
        self.assertGreater(five[1], one[1])


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        study.initialize(self.db)

    def tearDown(self):
        self.db.close()

    def test_cutoff_is_persisted_on_whole_market_boundary(self):
        first = study.summarize(self.db, [case()], 'rules', 1100)[0]
        second = study.summarize(self.db, [case()], 'rules', 2000)[0]
        self.assertEqual(first['validation_at'], second['validation_at'])
        self.assertEqual(first['registered_at'], 1100)
        self.assertEqual(first['validation_at'] % 900, 0)
        self.assertGreaterEqual(first['validation_at'] - 1100, 86400)

    def test_outcomes_do_not_change_membership_and_quality_exclusions_are_visible(self):
        rows = [case(), case(1)]
        flags = json.loads(rows[1]['flags_json']); flags['chart_fresh'] = False
        rows[1]['flags_json'] = json.dumps(flags)
        first = study.summarize(self.db, rows, 'rules', 1100)[0]
        rows[0]['success'] = 0
        second = study.summarize(self.db, rows, 'rules', 1200)[0]
        self.assertEqual(first['quality_excluded'], 1)
        self.assertEqual([r['calls'] for r in first['discovery']], [r['calls'] for r in second['discovery']])

    def test_shortlist_excludes_future_outcomes_and_stays_frozen(self):
        rows = []
        for index in range(240):
            row = case(index, win=int(index % 2 == 0))
            flags = json.loads(row['flags_json']); flags['flow_30s'] = index % 2 == 0
            row['flags_json'] = json.dumps(flags)
            rows.append(row)
        registered = study.summarize(self.db, rows, 'rules', 16000)[0]
        cutoff = registered['validation_at']
        future = case(10000, win=0, market='FUTURE')
        future.update(created_at=cutoff + 10, due_at=cutoff + 70)
        first = study.summarize(self.db, rows + [future], 'rules', cutoff + 100)[0]
        self.assertTrue(first['selection']['ids'])
        self.assertEqual(first['selection']['discovery_scored'], 240)
        self.assertEqual(first['validation'][0]['scored'], 1)
        ids = first['selection']['ids']
        # Changing both discovery labels and later validation labels cannot reselect.
        for row in rows:
            row['success'] = 1 - row['success']
        future['success'] = 1
        second = study.summarize(self.db, rows + [future], 'rules', cutoff + 200)[0]
        self.assertEqual(second['selection']['ids'], ids)
        self.assertEqual(second['selection']['selected_at'], first['selection']['selected_at'])
        self.assertEqual(second['validation'][0]['correct'], 1)

    def test_models_are_registered_and_measured_separately(self):
        rows = [case(0, win=1), case(1, win=0)]
        rows[1]['model_id'] = 'second-model'
        results = study.summarize(self.db, rows, 'rules', 1100)
        self.assertEqual(len(results), 2)
        self.assertEqual({s['discovery'][0]['success_rate'] for s in results}, {0., 1.})

    def test_all_stale_calls_produce_empty_scores_without_inventing_outcomes(self):
        row = case()
        flags = json.loads(row['flags_json']); flags['chart_fresh'] = False
        row['flags_json'] = json.dumps(flags)
        result = study.summarize(self.db, [row], 'rules', 1100)[0]
        self.assertEqual(result['quality_excluded'], 1)
        self.assertEqual(result['discovery'][0]['scored'], 0)
        self.assertIsNone(result['discovery'][0]['success_rate'])

    def test_validation_has_fixed_end_and_no_interim_winner(self):
        rows = []
        for index in range(240):
            row = case(index, win=int(index % 2 == 0))
            flags = json.loads(row['flags_json']); flags['flow_30s'] = index % 2 == 0
            row['flags_json'] = json.dumps(flags)
            rows.append(row)
        registered = study.summarize(self.db, rows, 'rules', 16000)[0]
        start, end = registered['validation_at'], registered['validation_ends_at']
        forward = []
        for index in range(240):
            row = case(1000 + index, win=int(index % 2 == 0))
            flags = json.loads(row['flags_json']); flags['flow_30s'] = index % 2 == 0
            row.update(created_at=start + 60 * index, flags_json=json.dumps(flags))
            forward.append(row)
        interim = study.summarize(self.db, rows + forward, 'rules', end - 100)[0]
        self.assertTrue(interim['selection']['ids'])
        self.assertFalse(interim['assessment_complete'])
        self.assertEqual({r['status'] for r in interim['validation'][1:]}, {'Collecting forward calls'})
        late = case(2000); late['created_at'] = end
        final = study.summarize(self.db, rows + forward + [late], 'rules', end + 100)[0]
        self.assertTrue(final['assessment_complete'])
        self.assertEqual(final['validation'][0]['scored'], 240)
        self.assertIn('Higher accuracy vs model', {r['status'] for r in final['validation'][1:]})

    def test_empty_and_saved_reports_render_and_csv_has_definitions(self):
        self.assertEqual(study.summarize(self.db, [], 'rules', 1100), [])
        study.render_studies([])
        results = study.summarize(self.db, [case()], 'rules', 1100)
        markup = study.render_studies(results)
        self.assertIn('Exploratory combinations', markup)
        self.assertIn('Forward validation begins', markup)
        exported = list(csv.DictReader(io.StringIO(study.export_csv(results))))
        self.assertEqual(len(exported), len(study.VARIANTS))
        self.assertEqual(exported[0]['phase'], 'discovery')
        self.assertIn('flow_30s', next(r for r in exported if r['indicators'] == 'flow_30s')['indicators'])


if __name__ == '__main__':
    unittest.main()
