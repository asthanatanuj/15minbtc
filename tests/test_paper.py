from __future__ import annotations

import math
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from btc15.cli import watch_cycle
from btc15.data import PublicReply
from btc15.paper import Book, PaperLedger, Settings, parse_book
from tests.test_research import candles_before, reference_market


NOW = 1800000000.0
END = int(NOW + 298)  # Two seconds after the five-minute cutoff.


class PaperTests(unittest.TestCase):
    def ledger(self, **settings):
        ledger = PaperLedger(Path(":memory:"), Settings(**{"decision_minutes_before_close": 5, **settings}))
        self.addCleanup(ledger.db.close)
        return ledger

    def book(self, **changes):
        values = dict(yes_bid=0.69, yes_ask=0.70, no_bid=0.30, no_ask=0.31,
                      yes_ask_size=100, no_ask_size=100, as_of=NOW)
        return Book(**{**values, **changes})

    def consider(self, ledger, ticker="one", p=0.85, book=None, now=NOW, end=END):
        return ledger.consider(ticker, end, p, book or self.book(), "test-model", now)

    def test_high_confidence_still_requires_positive_edge(self):
        ledger = self.ledger()
        result = self.consider(ledger, book=self.book(yes_bid=0.89, yes_ask=0.90))
        self.assertEqual(result["action"], "SKIP")
        self.assertIn("edge", result["reason"])
        self.assertEqual(ledger.status(NOW)["cash"], 1000)

    def test_low_confidence_is_not_purchased(self):
        result = self.consider(self.ledger(), p=0.79)
        self.assertIn("confidence", result["reason"])

    def test_size_fees_slippage_and_cash_are_accounted_for(self):
        ledger = self.ledger()
        result = self.consider(ledger)
        self.assertEqual(result["action"], "PAPER_BUY")
        self.assertEqual(result["quantity"], 13)
        self.assertLessEqual(result["cost"], 10)
        self.assertGreaterEqual(result["cost"], 13 * (0.70 + 0.01 + 0.02) - 1e-9)
        self.assertAlmostEqual(ledger.status(NOW)["cash"], 1000 - result["cost"])

    def test_no_side_can_be_purchased(self):
        result = self.consider(self.ledger(), p=0.1,
                               book=self.book(yes_bid=0.30, yes_ask=0.31, no_bid=0.69, no_ask=0.70))
        self.assertEqual((result["action"], result["side"]), ("PAPER_BUY", "no"))

    def test_one_evaluation_per_contract(self):
        ledger = self.ledger()
        self.consider(ledger)
        cash = ledger.status(NOW)["cash"]
        result = self.consider(ledger)
        self.assertIn("already", result["reason"])
        self.assertEqual(ledger.status(NOW)["cash"], cash)
        self.assertEqual(ledger.status(NOW)["open_positions"], 1)

    def test_timing_and_staleness_do_not_consume_the_window(self):
        for now, book in ((END - 301, self.book()), (END - 279, self.book()),
                          (NOW, self.book(as_of=NOW - 6))):
            with self.subTest(now=now, book=book):
                ledger = self.ledger()
                self.assertEqual(self.consider(ledger, now=now, book=book)["action"], "SKIP")
                self.assertEqual(ledger.status(NOW)["decisions"], 0)

    def test_waiting_for_ledger_rechecks_time_and_quote_freshness(self):
        for delay, reason in ((21, "outside"), (6, "stale")):
            with self.subTest(delay=delay):
                ledger = self.ledger()
                with patch("btc15.paper.time.monotonic", side_effect=[0, delay]):
                    decision = self.consider(ledger)
                self.assertIn(reason, decision["reason"])
                self.assertEqual(ledger.status(NOW)["decisions"], 0)
                self.assertEqual(ledger.status(NOW)["open_positions"], 0)

    def test_top_level_liquidity_limits_size(self):
        result = self.consider(self.ledger(), book=self.book(yes_ask_size=2.9))
        self.assertEqual(result["quantity"], 2)

    def test_large_spread_is_rejected(self):
        result = self.consider(self.ledger(), book=self.book(yes_bid=0.60))
        self.assertIn("spread", result["reason"])

    def test_position_limit(self):
        ledger = self.ledger(max_open_positions=1)
        self.consider(ledger)
        result = self.consider(ledger, ticker="two")
        self.assertIn("position", result["reason"])

    def test_pending_positions_use_daily_loss_budget(self):
        ledger = self.ledger(daily_loss_limit=15)
        self.consider(ledger)
        result = self.consider(ledger, ticker="two")
        self.assertIn("daily loss", result["reason"])

    def test_cash_cannot_go_negative(self):
        ledger = self.ledger(initial_paper_cash=2)
        self.consider(ledger)
        result = self.consider(ledger, ticker="two")
        self.assertEqual(result["action"], "SKIP")
        self.assertGreaterEqual(ledger.status(NOW)["cash"], 0)

    def test_winning_settlement_is_exactly_once(self):
        ledger = self.ledger()
        result = self.consider(ledger)
        self.assertFalse(ledger.settle("one", "yes", NOW))
        self.assertTrue(ledger.settle("one", "yes", END + 1))
        cash = ledger.status(END + 1)["cash"]
        self.assertAlmostEqual(cash, 1000 - result["cost"] + result["quantity"])
        self.assertFalse(ledger.settle("one", "yes", END + 2))
        self.assertEqual(ledger.status(END + 2)["cash"], cash)

    def test_losing_settlement_and_next_utc_day(self):
        ledger = self.ledger(daily_loss_limit=15)
        result = self.consider(ledger)
        ledger.settle("one", "no", END + 1)
        self.assertAlmostEqual(ledger.status(END + 1)["realized_pnl"], -result["cost"])
        blocked = self.consider(ledger, ticker="two", now=END + 2, end=END + 300,
                                book=self.book(as_of=END + 2))
        self.assertIn("daily loss", blocked["reason"])
        tomorrow = (int(NOW) // 86400 + 1) * 86400 + 2
        allowed = self.consider(ledger, ticker="tomorrow", now=tomorrow, end=tomorrow + 298,
                                book=self.book(as_of=tomorrow))
        self.assertEqual(allowed["action"], "PAPER_BUY")

    def test_unknown_settlement_is_not_invented(self):
        ledger = self.ledger()
        self.consider(ledger)
        with self.assertRaises(ValueError):
            ledger.settle("one", "unknown", END + 1)
        self.assertEqual(ledger.status(END + 1)["open_positions"], 1)

    def test_book_uses_opposite_bids_as_asks(self):
        reply = PublicReply({"orderbook_fp": {
            "yes_dollars": [["0.6500", "50.00"], ["0.6900", "12.50"]],
            "no_dollars": [["0.3000", "7.75"]],
        }}, NOW, NOW)
        book = parse_book(reply)
        self.assertAlmostEqual(book.yes_ask, 0.70)
        self.assertAlmostEqual(book.no_ask, 0.31)
        self.assertEqual(book.yes_ask_size, 7.75)
        self.assertEqual(book.no_ask_size, 12.5)

    def test_empty_and_timestamp_free_books_are_rejected(self):
        for reply in (PublicReply({"orderbook_fp": {}}, NOW, NOW),
                      PublicReply({"orderbook_fp": {}}, NOW, None)):
            with self.assertRaises(ValueError):
                parse_book(reply)

    def test_invalid_probability_and_config_fail(self):
        with self.assertRaises(ValueError):
            self.consider(self.ledger(), p=math.nan)
        for kwargs in ({"confidence_threshold": 80}, {"minimum_edge": -0.01},
                       {"fee_per_contract": math.nan}, {"max_open_positions": 1.5}):
            with self.assertRaises(ValueError):
                Settings(**kwargs)

    def test_restart_and_concurrent_watchers_cannot_duplicate_spend(self):
        root = Path(__file__).resolve().parents[1] / "data/test-temp"
        root.mkdir(parents=True, exist_ok=True)
        temp = Path(tempfile.mkdtemp(prefix="ledger-", dir=root))
        path = temp / "paper.sqlite3"
        barrier = threading.Barrier(2)
        seed = PaperLedger(path, Settings(decision_minutes_before_close=5))
        seed.db.close()

        def enter():
            ledger = PaperLedger(path, Settings(decision_minutes_before_close=5))
            try:
                barrier.wait(timeout=5)
                return self.consider(ledger)["action"]
            finally:
                ledger.db.close()

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                actions = list(pool.map(lambda _: enter(), range(2)))
            self.assertEqual(actions.count("PAPER_BUY"), 1)
            restarted = PaperLedger(path, Settings(initial_paper_cash=5000, decision_minutes_before_close=5))
            try:
                state = restarted.status(NOW)
                self.assertEqual(state["initial_paper_cash"], 1000)
                self.assertEqual(state["open_positions"], 1)
                self.assertEqual(state["decisions"], 1)
                self.assertTrue(restarted.settle("one", "yes", END + 1))
                cash = restarted.status(END + 1)["cash"]
                self.assertFalse(restarted.settle("one", "yes", END + 2))
                self.assertEqual(restarted.status(END + 2)["cash"], cash)
            finally:
                restarted.db.close()
        finally:
            if not temp.resolve().is_relative_to(root.resolve()):
                raise RuntimeError("Refusing to clean up outside test workspace")
            shutil.rmtree(temp)


class WatchIntegrationTests(unittest.TestCase):
    def test_network_delay_cannot_cause_a_late_purchase(self):
        end = 1800000300
        clock = [float(end - 298)]
        market = {**reference_market(end), "status": "active"}

        class SlowClient:
            def open_markets(self):
                return [market]

            def context_candles(self, start, cutoff):
                return list(candles_before(cutoff).values())

            def book(self, ticker):
                clock[0] = end - 270
                return PublicReply({"orderbook_fp": {
                    "yes_dollars": [["0.69", "100"]], "no_dollars": [["0.30", "100"]],
                }}, clock[0], clock[0])

        cfg = Settings(decision_minutes_before_close=5)
        ledger = PaperLedger(Path(":memory:"), cfg)
        self.addCleanup(ledger.db.close)
        model = {"latest_data_end": end - 900, "model_id": "test", "decision_seconds_before_close": 300}
        with patch("btc15.cli.time.time", side_effect=lambda: clock[0]), \
                patch("btc15.cli.predict", return_value=0.9), patch("btc15.cli.say"):
            result = watch_cycle(model, cfg, ledger, SlowClient())
        self.assertIn("outside", result)
        self.assertEqual(ledger.status(clock[0])["open_positions"], 0)


if __name__ == "__main__":
    unittest.main()
