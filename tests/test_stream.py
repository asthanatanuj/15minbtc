from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from unittest.mock import Mock, patch

import numpy as np

from btc15.cli import watch_cycle
from btc15.data import PublicReply
from btc15.features import FEATURE_NAMES, Dataset
from btc15.estimators import fit_calibrated, probabilities
from btc15.model import chronological_split
from btc15.paper import PaperLedger, Settings, Book
from btc15.signals import signal_side
from btc15.timing import SUPPORTED_SECONDS
from tests.test_research import candles_before, reference_market
from tests.test_review import WorkspaceFiles, NOW


def settings(**changes):
    return Settings(**{"forecast_schedule": "every_minute", "paper_entry_policy": "confidence", **changes})


class MinuteUpdateTests(WorkspaceFiles):
    def fixtures(self):
        ledger = PaperLedger(self.temp / 'paper.sqlite3', settings())
        self.addCleanup(ledger.db.close)
        model = {"forecast_schedule": "every_minute", "supported_horizons_seconds": list(SUPPORTED_SECONDS),
                 "synthetic": False, "latest_data_end": NOW - 900, "model_id": "stream-test"}
        market = {**reference_market(NOW + 900), "status": "active"}
        clock = [float(NOW)]
        client = Mock()
        client.open_markets.return_value = [market]
        client.context_candles.side_effect = lambda start, end: list(candles_before(end).values())
        client.book.side_effect = lambda _: PublicReply({"orderbook_fp": {
            "yes_dollars": [[".70", "100"]], "no_dollars": [[".10", "100"]]}}, clock[0], clock[0])
        return ledger, model, market, clock, client

    def test_opening_updates_later_threshold_crossing_and_one_entry_despite_reversal(self):
        ledger, model, market, clock, client = self.fixtures()
        events = Mock()
        with patch('btc15.stream.time.time', side_effect=lambda: clock[0]), \
                patch('btc15.stream.predict', side_effect=[.60, .70, .80, .05]) as predictor:
            watch_cycle(model, settings(), ledger, client, on_decision=events)
            self.assertEqual(events.call_args.args[0]['decision_seconds_before_close'], 900)
            self.assertIsNone(ledger.position(market['ticker']))
            clock[0] = NOW + 60
            watch_cycle(model, settings(), ledger, client, on_decision=events)
            self.assertIsNone(ledger.position(market['ticker']))
            clock[0] = NOW + 120
            watch_cycle(model, settings(), ledger, client, on_decision=events)
            first = events.call_args.args[0]
            self.assertEqual(first['action'], 'PAPER_BUY')
            self.assertLess(first['edge'], 0)  # Confidence-only simulation ignores the old edge filter.
            self.assertLessEqual(first['cost'], 10)
            self.assertGreater(first['cost'], 9)
            cash = ledger.status(clock[0])['cash']
            clock[0] += 5
            watch_cycle(model, settings(), ledger, client, on_decision=events)
            self.assertEqual(predictor.call_count, 3)
            clock[0] = NOW + 180
            watch_cycle(model, settings(), ledger, client, on_decision=events)
            latest = events.call_args.args[0]
            self.assertEqual(latest['side'], 'no')
            self.assertEqual(latest['paper_position']['side'], 'yes')
            self.assertEqual(ledger.status(clock[0])['cash'], cash)
            self.assertEqual(ledger.status(clock[0])['open_positions'], 1)
            client.book.assert_called_once()
        self.assertEqual(ledger.db.execute('SELECT COUNT(*) FROM minute_forecasts').fetchone()[0], 4)

    def test_prediction_is_shown_even_when_order_book_is_unavailable(self):
        ledger, model, _, clock, client = self.fixtures()
        client.book.side_effect = RuntimeError('offline')
        callback = Mock()
        with patch('btc15.stream.time.time', return_value=NOW), patch('btc15.stream.predict', return_value=.9):
            watch_cycle(model, settings(), ledger, client, on_decision=callback)
        self.assertEqual(callback.call_args.args[0]['p_yes'], .9)
        self.assertIn('quote', callback.call_args.args[0]['reason'])
        self.assertEqual(ledger.status(NOW)['cash'], 1000)

    def test_pause_during_quote_fetch_prevents_a_paper_entry(self):
        ledger, model, _, clock, client = self.fixtures()
        active = [True]
        reply = client.book.side_effect('test')
        def fetch(_):
            active[0] = False
            return reply
        client.book.side_effect = fetch
        with patch('btc15.stream.time.time', return_value=NOW), patch('btc15.stream.predict', return_value=.9):
            watch_cycle(model, settings(), ledger, client, is_active=lambda: active[0])
        self.assertEqual(ledger.status(NOW)['cash'], 1000)

    def test_start_inside_entry_grace_can_enter_and_next_minute_cannot_duplicate_it(self):
        ledger, model, _, clock, client = self.fixtures()
        clock[0] = NOW + 10
        callback = Mock()
        with patch('btc15.stream.time.time', side_effect=lambda: clock[0]), patch('btc15.stream.predict', return_value=.9):
            watch_cycle(model, settings(), ledger, client, on_decision=callback)
            self.assertEqual(callback.call_args.args[0]['action'], 'PAPER_BUY')
            cash = ledger.status(clock[0])['cash']
            clock[0] = NOW + 60
            watch_cycle(model, settings(), ledger, client, on_decision=callback)
            self.assertEqual(callback.call_args.args[0]['action'], 'HOLD')
            self.assertEqual(ledger.status(clock[0])['cash'], cash)

    def test_quote_request_finishing_in_the_next_minute_cannot_enter_on_old_forecast(self):
        ledger, model, _, clock, client = self.fixtures()
        def slow_quote(_):
            clock[0] = NOW + 60
            return PublicReply({'orderbook_fp': {'yes_dollars': [['.70', '100']],
                                                 'no_dollars': [['.10', '100']]}}, clock[0], clock[0])
        client.book.side_effect = slow_quote
        with patch('btc15.stream.time.time', side_effect=lambda: clock[0]), patch('btc15.stream.predict', return_value=.9):
            watch_cycle(model, settings(), ledger, client)
        self.assertEqual(ledger.status(clock[0])['cash'], 1000)

    def test_restart_and_two_active_instances_cannot_buy_the_same_market_twice(self):
        path = self.temp / 'shared.sqlite3'
        seed = PaperLedger(path, settings())
        seed.db.close()
        barrier = threading.Barrier(2)
        def attempt():
            ledger = PaperLedger(path, settings())
            try:
                barrier.wait(timeout=5)
                book = Book(.69, .70, .30, .31, 100, 100, NOW)
                return ledger.consider('same', NOW + 900, .9, book, 'test', NOW, forecast_seconds=900)
            finally:
                ledger.db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sum(r['action'] == 'PAPER_BUY' for r in results), 1)
        ledger = PaperLedger(path, settings())
        try:
            self.assertEqual(ledger.status(NOW)['open_positions'], 1)
            self.assertIsNotNone(ledger.position('same'))
        finally:
            ledger.db.close()

    def test_signal_colors_follow_chosen_side_and_clear_below_threshold(self):
        self.assertEqual(signal_side(.8), 'yes')
        self.assertEqual(signal_side(.2), 'no')
        self.assertIsNone(signal_side(.79))
        self.assertIsNone(signal_side(.21))
        self.assertIsNone(signal_side(.5))

    def test_pooled_calibration_uses_the_requested_horizon_and_can_abstain_at_opening(self):
        X = np.zeros((600, len(FEATURE_NAMES)))
        minutes = np.repeat(np.arange(1, 16), 40)
        X[:, -1] = minutes
        X[:, 0] = np.tile([-1., 1.], 300)
        y = (X[:, 0] > 0).astype(int)
        y[minutes == 15] = 1 - y[minutes == 15]
        ds = Dataset(X, y, np.arange(600), np.arange(600) + minutes * 60,
                     [str(i) for i in range(600)], remaining_seconds=0)
        linear = {'kind': 'linear', 'indices': [0], 'mean': [0.], 'scale': [1.], 'coef': [1.], 'intercept': 0.}
        calibration = np.flatnonzero(np.arange(600) % 40 >= 20)
        with patch('btc15.estimators.fit_component', return_value=linear):
            fitted = fit_calibrated({'kind': 'linear', 'C': .1}, ds, np.arange(20), calibration)
        self.assertEqual(len(fitted['horizon_calibrations']), 15)
        self.assertEqual(fitted['horizon_calibrations']['900']['method'], 'base_rate_only')
        p = probabilities(fitted, X)
        np.testing.assert_allclose(p[minutes == 15], .5)

    def test_all_minutes_of_a_contract_remain_on_one_side_of_each_final_split(self):
        n = 1000
        ends = np.repeat(NOW + np.arange(n) * 900, 15)
        seconds = np.tile(np.arange(900, 0, -60), n)
        ds = Dataset(np.zeros((n * 15, len(FEATURE_NAMES))), np.repeat(np.arange(n) % 2, 15),
                     ends - seconds, ends, np.repeat(np.arange(n).astype(str), 15).tolist(), remaining_seconds=0)
        tr, ca, te = chronological_split(ds)
        groups = [set(ds.ends[i]) for i in (tr, ca, te)]
        self.assertFalse(groups[0] & groups[1])
        self.assertFalse(groups[1] & groups[2])
