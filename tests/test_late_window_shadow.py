from pathlib import Path
import tempfile
import unittest

from btc15.late_window_shadow import (
    ShadowDepthStore,
    evaluate_quote_candidate,
)
from btc15.paper import Book


class LateWindowShadowTests(unittest.TestCase):
    def test_evaluate_quote_candidate_tracks_depth_and_edge(self):
        now = 1796000000.0
        book = Book(
            yes_bid=0.69,
            yes_ask=0.70,
            no_bid=0.30,
            no_ask=0.31,
            yes_ask_size=4.0,  # Only 4 contracts available while $10 budget wants ~14
            no_ask_size=50.0,
            as_of=now - 1.0,
        )
        ev = evaluate_quote_candidate(0.84, book, "kalshi_direct", now=now)
        self.assertTrue(ev["eligible"])
        self.assertEqual(ev["side"], "YES")
        self.assertEqual(ev["desired_qty"], 13)
        self.assertEqual(ev["executable_qty"], 4)
        self.assertTrue(ev["depth_constrained"])

        # Zero available depth blocks eligibility
        empty_book = Book(0.69, 0.70, 0.30, 0.31, 0.0, 50.0, now - 1.0)
        ev_empty = evaluate_quote_candidate(0.84, empty_book, "kalshi_direct", now=now)
        self.assertFalse(ev_empty["eligible"])
        self.assertIn("no_depth", ev_empty["reason"])

        # Stale order book > 5s blocks eligibility
        stale_book = Book(0.69, 0.70, 0.30, 0.31, 50.0, 50.0, now - 7.0)
        ev_stale = evaluate_quote_candidate(0.84, stale_book, "kalshi_direct", now=now)
        self.assertFalse(ev_stale["eligible"])
        self.assertIn("stale_book", ev_stale["reason"])

    def test_shadow_store_recheck_promotion_and_official_settlement(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ShadowDepthStore(Path(tmp) / "shadow.sqlite3")
            try:
                now = 1796000000.0
                close_t = int(now + 60)
                book = Book(0.69, 0.70, 0.30, 0.31, 5.0, 20.0, now - 0.5)
                ev = evaluate_quote_candidate(0.85, book, "kalshi_direct", now=now)
                self.assertTrue(store.create_attempt("kalshi_direct", "T1", now, 5.0, close_t, 60000.0, ev))
                self.assertTrue(store.has_attempt_or_entry("kalshi_direct", "T1"))

                # Pending not due before +5s
                self.assertEqual(store.pending_attempts(now + 3.0), [])
                due = store.pending_attempts(now + 5.0)
                self.assertEqual(len(due), 1)

                store.promote_attempt_to_entry("kalshi_direct", "T1", now + 5.0, close_t, 60000.0, ev)
                self.assertEqual(store.pending_settlements(close_t - 1.0), [])
                self.assertEqual(len(store.pending_settlements(close_t + 1.0)), 1)

                # Official win settles both desired ($10) and depth-capped (5 contracts) P&L
                self.assertTrue(store.settle_entry("kalshi_direct", "T1", "yes", close_t + 2.0))
                summ = store.summary()["by_venue"]["kalshi_direct"]
                self.assertEqual(summ["settled"], 1)
                self.assertEqual(summ["wins"], 1)
                self.assertEqual(summ["depth_constrained"], 1)
                self.assertGreater(summ["desired_pnl"], summ["depth_capped_pnl"])
                self.assertGreater(summ["depth_capped_pnl"], 0.0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
