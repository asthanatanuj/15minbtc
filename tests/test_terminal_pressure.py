import math
import unittest

import numpy as np

from btc15.terminal_chart import compute_terminal_chart_state
from btc15.terminal_pressure import (
    PURGE, TEST_START, VALIDATION_START, QuoteBook, Series, TerminalState,
    class_probabilities, classifier, feature_indices, fit_estimator,
    group_weights, make_bars, partition, regressor, trade_simulation,
)
from threadpoolctl import threadpool_limits


def synthetic_buckets(count=240):
    base = 1796000400
    result = {}
    for i in range(count):
        price = 60000 + 30 * math.sin(i / 8) + .1 * i
        close = price + 3 * math.sin(i / 2)
        result[base + i * 5] = [price, max(price, close) + 4, min(price, close) - 4, close,
                                20000 + (i % 7) * 1000, 13000 + (i % 5) * 1000, 100]
    return result


def quote(at, yes_bid=.39, yes_ask=.40):
    return dict(ticker="example", received_at=at, quote_at=at, yes_bid=yes_bid, yes_ask=yes_ask,
                no_bid=1 - yes_ask, no_ask=1 - yes_bid)


class TerminalPressureTests(unittest.TestCase):
    def test_receipt_and_event_times_both_precede_decision(self):
        rows = [
            dict(event_at=5, available_at=5, payload={}),
            dict(event_at=6, available_at=20, payload={}),
            dict(event_at=12, available_at=10, payload={}),
        ]
        series = Series(sorted(rows, key=lambda r: r["available_at"]))
        self.assertEqual(series.at(10, 10)["available_at"], 5)
        self.assertIsNone(series.at(4))
        self.assertIsNone(series.at(19, 5))

    def test_cached_quote_cannot_be_delayed_entry(self):
        old = quote(10)
        old["quote_at"] = 8
        book = QuoteBook([old, quote(15)])
        self.assertEqual(book.after(9, 16)["received_at"], 15)
        self.assertIsNone(book.at(9))

    def test_boundary_embargo_and_grouping(self):
        self.assertEqual(partition(VALIDATION_START - PURGE - 900, VALIDATION_START - PURGE - 1), "train")
        self.assertIsNone(partition(VALIDATION_START - 100, VALIDATION_START - 10))
        self.assertEqual(partition(VALIDATION_START + 900, VALIDATION_START + 1030), "validation")
        self.assertIsNone(partition(TEST_START - 100, TEST_START + 30))
        self.assertEqual(partition(TEST_START, TEST_START + 130), "historical_test")

    def test_streaming_matches_terminal_on_closed_prefix(self):
        buckets = synthetic_buckets()
        bars = make_bars(buckets)
        times15 = [b["close_ts"] for b in bars[15]]
        end = max(buckets) + 5
        for tf in (5, 10, 15):
            with self.subTest(tf=tf):
                state = TerminalState(tf)
                for b in bars[tf]:
                    state.push(b, bars[15], times15)
                chart = compute_terminal_chart_state(buckets, tf_seconds=tf, max_bars=3000,
                                                 show_c_signals=True, now_ts=end)
                oracle = chart["oracle"]
                self.assertEqual(state.oracle["mtf"], oracle["mtf_sum"])
                self.assertAlmostEqual(state.oracle["range"], oracle["chop"]["range_60s"], places=1)
                self.assertAlmostEqual(state.oracle["eff"], oracle["chop"]["efficiency_3m"], places=3)
                for engine_zones, chart_zones in ((state.supply, chart["supply_zones"]),
                                                   (state.demand, chart["demand_zones"])):
                    self.assertEqual([(z["level"], z["touches"]) for z in engine_zones],
                                     [(z["level"], z["touches"]) for z in chart_zones])
                ours = [(s["close_ts"], s["score"], s["grade"]) for s in list(state.signals)[-40:]]
                theirs = [(s["close_ts"], s["score"], s["grade"]) for s in chart["signals"]]
                self.assertEqual(ours, theirs)

    def test_future_bars_do_not_change_past_features(self):
        buckets = synthetic_buckets(240)
        bars = make_bars(buckets)
        cutoff = sorted(buckets)[209] + 5
        altered = dict(buckets)
        for at in altered:
            if at >= cutoff:
                altered[at] = [1000000, 1000010, 999990, 1000005, 1e12, 0, 10000]
        changed = make_bars(altered)
        states = []
        for all_bars in (bars, changed):
            state = TerminalState(10)
            for b in all_bars[10]:
                if b["close_ts"] <= cutoff:
                    state.push(b, all_bars[15], [r["close_ts"] for r in all_bars[15]])
            states.append(state.features(cutoff))
        self.assertIsNotNone(states[0])
        self.assertEqual(list(states[0]), list(states[1]))
        np.testing.assert_allclose(list(states[0].values()), list(states[1].values()), equal_nan=True)

    def test_gap_resets_indicator_warmup(self):
        bars = make_bars(synthetic_buckets())
        state = TerminalState(10)
        times = [b["close_ts"] for b in bars[15]]
        for b in bars[10]:
            state.push(b, bars[15], times)
        last = dict(bars[10][-1])
        last["ts"] += 60
        last["close_ts"] += 60
        state.push(last, bars[15], times)
        self.assertIsNone(state.features(last["close_ts"]))
        self.assertFalse(state.signals)

    def test_missing_exit_retains_entire_stake_in_lower_bound(self):
        q = quote(0)
        row = dict(ticker="example", quote=q, entry5=quote(5), entry15=quote(15),
                   exit_quote=None, decision_at=0)
        result = trade_simulation([row], np.array([[.25, -.25]]))
        self.assertEqual(result["entries"], 1)
        self.assertEqual(result["missing_exits"], 1)
        self.assertLess(result["net_zero_recovery_bound"], -9)
        self.assertGreater(result["net_upper_missing_pay_one"], 0)

    def test_delayed_price_deterioration_prevents_entry(self):
        row = dict(ticker="example", quote=quote(0), entry5=quote(5, .70, .71),
                   entry15=None, exit_quote=quote(120, .80, .81), decision_at=0)
        result = trade_simulation([row], np.array([[.20, -.20]]))
        self.assertEqual(result["entries"], 0)
        self.assertEqual(result["skips"]["failed_delayed_price_recheck"], 1)

    def test_only_one_entry_per_contract(self):
        row = dict(ticker="example", quote=quote(0), entry5=quote(5), entry15=quote(15),
                   exit_quote=quote(120, .70, .71), decision_at=0)
        result = trade_simulation([row, dict(row, decision_at=180)], np.array([[.25, -.25], [.25, -.25]]))
        self.assertEqual(result["entries"], 1)
        self.assertGreater(result["completed_net"], 0)

    def test_contract_groups_have_equal_total_training_weight(self):
        rows = [dict(close_time=900)] * 4 + [dict(close_time=1800)]
        weights = group_weights(rows)
        self.assertAlmostEqual(sum(weights[:4]), weights[4])

    def test_price_control_excludes_terminal_and_pressure(self):
        names = ["price_return", "quote_yes_bid", "context_target", "terminal_zone", "pressure_queue"]
        self.assertEqual(feature_indices(names, "prices_context"), [0, 1, 2])
        self.assertEqual(feature_indices(names, "terminal"), [0, 1, 2, 3])
        self.assertEqual(feature_indices(names, "terminal_pressure"), [0, 1, 2, 3, 4])

    def test_estimators_handle_fields_missing_for_entire_training_period(self):
        rng = np.random.default_rng(17)
        x = rng.normal(size=(420, 8))
        x[:, 2] = np.nan
        x[::7, 5] = np.nan
        y, weights = np.tile([0, 1, 2], 140), np.ones(420)
        with threadpool_limits(limits=2):
            for kind in ("regularized_logistic", "shallow_boosting"):
                model = fit_estimator(classifier(kind), x, y, weights)
                p = class_probabilities(model, x[:4], 2)
                self.assertEqual(p.shape, (4, 3))
                np.testing.assert_allclose(p.sum(axis=1), 1)
            for kind in ("ridge", "shallow_boosting"):
                model = fit_estimator(regressor(kind), x, rng.normal(size=420), weights)
                self.assertTrue(np.isfinite(model.predict(x[:4])).all())


if __name__ == "__main__":
    unittest.main()
