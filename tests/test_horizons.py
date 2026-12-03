from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import queue
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from btc15.cli import watch_cycle
from btc15.dashboard import ReviewWorker
from btc15.data import PublicReply
from btc15.features import FEATURE_NAMES, LOOKBACK_SECONDS, build_dataset, make_features
from btc15.model import chronological_split
from btc15.paper import PaperLedger, Settings
from btc15.review import build_ticket, recheck_ticket
from tests.test_research import candles_before, reference_market
from tests.test_review import draft_fixture, NOW


class HorizonTests(unittest.TestCase):
    def test_config_defaults_to_eight_and_rejects_unsupported_horizons(self):
        self.assertEqual(Settings().remaining_seconds, 480)
        self.assertEqual(Settings().training_history_days, 365)
        for minutes in (0, 16, -1, 7.0, True):
            with self.subTest(minutes=minutes), self.assertRaises(ValueError):
                Settings(decision_minutes_before_close=minutes)

    def test_training_examples_use_only_information_at_the_requested_horizon(self):
        end = 9000
        candles = candles_before(end)
        # Include the additional lookback required at every earlier cutoff.
        for cutoff in (end - 480, end - 420, end - 300):
            candles.update(candles_before(cutoff))
        for seconds in (300, 420, 480):
            with self.subTest(seconds=seconds):
                ds = build_dataset([reference_market(end, "no")], candles, seconds)
                self.assertEqual(ds.cutoffs.tolist(), [end - seconds])
                self.assertEqual(ds.remaining_seconds, seconds)
                self.assertEqual(ds.y.tolist(), [0])
                expected = make_features(candles, end - seconds, 60000, seconds)
                np.testing.assert_array_equal(ds.X[0], expected)
                altered = dict(candles)
                for t in range(end - seconds, end, 60):
                    altered[t] = replace(altered[t], high=1e9, close=1e9)
                actual = build_dataset([reference_market(end, "no")], altered, seconds)
                np.testing.assert_array_equal(ds.X, actual.X)

    def test_volatility_distance_accounts_for_the_remaining_time(self):
        candles = candles_before(7200)
        five = make_features(candles, 7200, 60000, 300)
        eight = make_features(candles, 7200, 60000, 480)
        self.assertAlmostEqual(eight[1] / five[1], np.sqrt(5 / 8))
        scaled = [i for i, name in enumerate(FEATURE_NAMES) if name.startswith("distance_in_vol")]
        for index in scaled:
            self.assertAlmostEqual(eight[index] / five[index], np.sqrt(5 / 8))
        ignored = scaled + [FEATURE_NAMES.index("minutes_remaining")]
        self.assertEqual(five[-1], 5)
        self.assertEqual(eight[-1], 8)
        np.testing.assert_array_equal(np.delete(five, ignored), np.delete(eight, ignored))

    def test_mismatched_dataset_horizon_is_rejected_before_training(self):
        cutoffs = np.arange(1000) * 900
        from btc15.features import Dataset
        ds = Dataset(np.zeros((1000, 18)), np.arange(1000) % 2, cutoffs,
                     cutoffs + 300, [str(i) for i in range(1000)], remaining_seconds=480)
        with self.assertRaisesRegex(ValueError, "horizon"):
            chronological_split(ds)

    def test_live_evaluation_at_seven_and_eight_minutes(self):
        for minutes in (7, 8):
            with self.subTest(minutes=minutes):
                cfg = Settings(decision_minutes_before_close=minutes)
                end = NOW + cfg.remaining_seconds
                market = {**reference_market(end), "status": "active"}
                client = Mock()
                client.open_markets.return_value = [market]
                client.context_candles.return_value = list(candles_before(NOW).values())
                client.book.return_value = PublicReply({"orderbook_fp": {
                    "yes_dollars": [[".69", "100"]], "no_dollars": [[".30", "100"]]}}, NOW, NOW)
                ledger = PaperLedger(Path(":memory:"), cfg)
                try:
                    model = {"model_id": "test", "latest_data_end": NOW - 900,
                             "decision_seconds_before_close": cfg.remaining_seconds}
                    callback = Mock()
                    with patch("btc15.cli.time.time", return_value=NOW), \
                            patch("btc15.cli.predict", return_value=.85), patch("btc15.cli.say"):
                        watch_cycle(model, cfg, ledger, client, on_decision=callback)
                    client.context_candles.assert_called_once_with(NOW - LOOKBACK_SECONDS, NOW)
                    decision = callback.call_args.args[0]
                    self.assertEqual(decision["action"], "PAPER_BUY")
                    self.assertEqual(decision["decision_seconds_before_close"], minutes * 60)
                    with self.assertRaisesRegex(ValueError, "horizon"):
                        watch_cycle({**model, "decision_seconds_before_close": 300}, cfg, ledger, client)
                finally:
                    ledger.db.close()

    def test_review_cannot_reuse_a_forecast_from_a_different_horizon(self):
        ref, _, rh, decision, ticket = draft_fixture()
        with self.assertRaisesRegex(ValueError, "horizon"):
            build_ticket({**decision, "decision_seconds_before_close": 300}, ref, rh, Settings(), NOW + 1)
        with self.assertRaisesRegex(ValueError, "horizon"):
            recheck_ticket(ticket, rh, Settings(decision_minutes_before_close=7), NOW + 2)

    def test_refresh_does_not_block_the_loaded_model(self):
        worker = ReviewWorker(Settings(), queue.Queue(), queue.Queue(), threading.Event(),
                              threading.Event(), Mock())
        entered, release = threading.Event(), threading.Event()
        worker.model = old = {"model_id": "existing"}
        worker.store = Mock()

        def slow_training():
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Test refresh timed out")
            return {"model_id": "new"}

        worker.refresh = slow_training
        try:
            worker.start_refresh()
            self.assertTrue(entered.wait(2))
            worker.accept_refresh()
            self.assertIs(worker.model, old)
            thread = worker.refresher
            worker.start_refresh()
            self.assertIs(worker.refresher, thread)
        finally:
            release.set()
            worker.refresher.join(5)
        worker.accept_refresh()
        self.assertIs(worker.model, old)
        worker.store.cancel_ready.assert_not_called()
