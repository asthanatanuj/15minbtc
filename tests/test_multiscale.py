from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from threadpoolctl import threadpool_limits

from btc15.data import PublicClient
from btc15.estimators import CANDIDATES, fit_component, raw_scores
from btc15.features import Dataset, FEATURE_NAMES, LOOKBACK_SECONDS, make_features
from btc15.selection import choose_model, walk_forward_splits
from btc15.model import chronological_split
from tests.test_research import candles_before


class MultiscaleTests(unittest.TestCase):
    def test_current_partial_three_hour_candle_cannot_change_completed_bar_patterns(self):
        cutoff = 1800000000 + 420
        candles = candles_before(cutoff)
        original = make_features(candles, cutoff, 61000)
        aligned = cutoff // 10800 * 10800
        self.assertGreater(cutoff, aligned)
        altered = dict(candles)
        for t in range(aligned, cutoff, 60):
            altered[t] = replace(altered[t], high=100000, close=100000)
        updated = make_features(altered, cutoff, 61000)
        for i, name in enumerate(FEATURE_NAMES):
            if name.startswith("bars_180m_") and not name.endswith("partial_return_bps"):
                self.assertEqual(original[i], updated[i], name)
        partial = FEATURE_NAMES.index("bars_180m_partial_return_bps")
        self.assertNotEqual(original[partial], updated[partial])

    def test_missing_or_invalid_old_context_is_rejected(self):
        cutoff = 1800000000
        candles = candles_before(cutoff)
        t = cutoff - 10 * 3600
        invalid = {**candles, t: replace(candles[t], volume=float('nan'))}
        with self.assertRaisesRegex(ValueError, "Invalid"):
            make_features(invalid, cutoff, 61000)
        del candles[t]
        with self.assertRaisesRegex(ValueError, "Missing"):
            make_features(candles, cutoff, 61000)

    def test_live_cache_fetches_only_gaps_and_retries_a_delayed_latest_bar(self):
        cutoff = 1800000000
        candles = candles_before(cutoff)
        missing = candles.pop(cutoff - 60)
        client = PublicClient()
        try:
            client._context = candles
            client.candles = Mock(side_effect=[[], [missing]])
            with patch('btc15.data.time.monotonic', return_value=100):
                bars = client.context_candles(cutoff - LOOKBACK_SECONDS, cutoff)
            self.assertEqual(len(bars), LOOKBACK_SECONDS // 60 - 1)
            with patch('btc15.data.time.monotonic', return_value=102):
                client.context_candles(cutoff - LOOKBACK_SECONDS, cutoff)
            client.candles.assert_called_once_with(cutoff - 60, cutoff)
            with patch('btc15.data.time.monotonic', return_value=106):
                bars = client.context_candles(cutoff - LOOKBACK_SECONDS, cutoff)
            self.assertEqual(len(bars), LOOKBACK_SECONDS // 60)
            with patch('btc15.data.time.monotonic', return_value=110):
                client.context_candles(cutoff - LOOKBACK_SECONDS, cutoff)
            self.assertEqual(client.candles.call_count, 2)
        finally:
            client.session.close()


class ModelSelectionTests(unittest.TestCase):
    def dataset(self):
        n = 4000
        cutoffs = 1767225600 + np.arange(n) * 900
        X = np.zeros((n, len(FEATURE_NAMES)))
        X[:, 0] = np.where(np.arange(n) % 2, 1., -1.)
        return Dataset(X, (X[:, 0] > 0).astype(int), cutoffs, cutoffs + 480,
                       [str(i) for i in range(n)])

    def test_selection_partitions_have_full_context_gaps_and_exclude_the_test(self):
        ds = self.dataset()
        for tr, ca, va in walk_forward_splits(ds, 2200):
            self.assertLess(ds.ends[tr[-1]], ds.cutoffs[ca[0]] - LOOKBACK_SECONDS)
            self.assertLess(ds.ends[ca[-1]], ds.cutoffs[va[0]] - LOOKBACK_SECONDS)
            self.assertLess(va[-1], 2200)

    def test_long_history_reserves_recent_calendar_fortnights(self):
        n = 7000
        ends = 1767225600 + np.arange(n) * 900
        ds = Dataset(np.zeros((n, len(FEATURE_NAMES))), np.arange(n) % 2, ends - 480,
                     ends, [str(i) for i in range(n)])
        tr, ca, te = chronological_split(ds)
        self.assertEqual(len(te), 14 * 96)
        self.assertLess(ds.ends[tr[-1]], ds.cutoffs[ca[0]] - LOOKBACK_SECONDS)
        self.assertLess(ds.ends[ca[-1]], ds.cutoffs[te[0]] - LOOKBACK_SECONDS)

    def test_poisoning_all_later_labels_cannot_change_model_selection(self):
        ds = self.dataset()
        changed = replace(ds, y=ds.y.copy())
        changed.y[2200:] = 1 - changed.y[2200:]

        def fitted(spec, data, tr, ca):
            self.assertLess(max(tr.max(), ca.max()), 2200)
            return {}

        with patch('btc15.selection.fit_calibrated', side_effect=fitted), \
                patch('btc15.selection.probabilities', side_effect=lambda _, X: np.where(X[:, 0] > 0, .8, .2)):
            a = choose_model(ds, 2200, lambda s: None)
            b = choose_model(changed, 2200, lambda s: None)
        self.assertEqual(a, b)
        self.assertFalse(a[1]['test_labels_used_for_selection'])

    def test_json_tree_inference_matches_sklearn_on_unseen_inputs(self):
        rng = np.random.default_rng(42)
        X = rng.normal(size=(1000, 5))
        y = (X[:, 0] * X[:, 1] + X[:, 2] > 0).astype(int)
        spec = {**CANDIDATES[3], 'iterations': 30, 'leaf': 20}
        exported = fit_component(spec, X, y)
        estimator = HistGradientBoostingClassifier(max_iter=30, learning_rate=.04, max_depth=2,
            max_leaf_nodes=4, min_samples_leaf=20, l2_regularization=20., early_stopping=False,
            random_state=17, categorical_features=None)
        unseen = rng.normal(size=(100, 5))
        with threadpool_limits(limits=2):
            estimator.fit(X, y)
            expected = estimator.decision_function(unseen)
        np.testing.assert_allclose(raw_scores(exported, unseen), expected, atol=1e-10)
        for row, value in zip(unseen, expected):
            self.assertAlmostEqual(raw_scores(exported, row)[0], value, places=10)

    def test_tree_threshold_equality_uses_the_left_branch(self):
        tree = {'kind': 'hist', 'baseline': .1, 'trees': [[[0, 1., 1, 2, 0.],
                [-1, 0., 0, 0, .3], [-1, 0., 0, 0, -.4]]]}
        np.testing.assert_allclose(raw_scores(tree, [[1.], [2.]]), [.4, -.3])
        self.assertAlmostEqual(raw_scores(tree, [1.])[0], .4)
