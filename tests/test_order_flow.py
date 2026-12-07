from datetime import datetime, timezone
import unittest
import tempfile
from pathlib import Path

from btc15.order_flow import bbo_flow, BatchedBookFlow
from btc15.microstructure import CoinbaseBook
from btc15.research_store import ResearchStore


class BookFlowTests(unittest.TestCase):
    def test_queue_additions_cancellations_and_price_moves(self):
        old = (99., 2., 101., 3.)
        self.assertEqual(bbo_flow(old, (99., 5., 101., 1.)), 5.)
        self.assertEqual(bbo_flow(old, (100., 4., 101., 3.)), 4.)
        self.assertEqual(bbo_flow(old, (98., 4., 101., 3.)), -2.)
        self.assertEqual(bbo_flow(old, (99., 2., 100., 4.)), -4.)
        self.assertEqual(bbo_flow(old, (99., 2., 102., 4.)), 3.)
        with self.assertRaises(ValueError):
            bbo_flow(old, (102., 2., 101., 3.))

    def test_windows_are_causal_and_gaps_snapshots_restart_coverage(self):
        flow = BatchedBookFlow()
        flow.reset((99., 2., 101., 3.), 100.)
        for at in range(101, 112):
            flow.update((99., 3., 101., 3.), float(at), float(at))
        snap = flow.summary(111.)
        self.assertEqual(snap["bbo_ofi_coverage_10s"], 1.)
        self.assertEqual(snap["bbo_update_count_10s"], 10)
        self.assertEqual(snap["bbo_ofi_10s_btc"], 0.)  # First event aged out.
        self.assertEqual(snap["bbo_ofi_coverage_30s"], 0.)
        flow.update((99., 4., 101., 3.), 112., 112.)
        self.assertEqual(flow.summary(111.)["bbo_ofi_coverage_10s"], 0.)
        with self.assertRaises(ValueError):
            flow.update((99., 4., 101., 3.), 111., 113.)
        flow.update((99., 4., 101., 3.), 120., 120.)
        self.assertEqual(flow.summary(120.)["bbo_ofi_coverage_10s"], 0.)
        self.assertEqual(len(flow.events), 0)
        flow.reset((99., 2., 101., 3.), 130.)
        self.assertEqual(len(flow.events), 0)
        self.assertEqual(flow.summary(130.)["bbo_ofi_coverage_10s"], 0.)

    def test_future_source_is_never_a_valid_research_window(self):
        flow = BatchedBookFlow()
        flow.reset((99., 2., 101., 3.), 100.)
        for at in range(101, 111):
            flow.update((99., 2., 101., 3.), float(at), float(at))
        flow.update((99., 4., 101., 3.), 112., 111.)
        self.assertEqual(flow.summary(111.)["bbo_ofi_coverage_10s"], 0.)

    def test_coinbase_uses_absolute_sizes_and_does_not_count_snapshot(self):
        book = CoinbaseBook()
        book.consume({"type":"snapshot", "product_id":"BTC-USD",
                      "bids":[["99","2"]], "asks":[["101","3"]]}, 100.)
        for at in range(101, 112):
            stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
            book.consume({"type":"heartbeat", "product_id":"BTC-USD", "time":stamp}, at)
            book.consume({"type":"l2update", "product_id":"BTC-USD", "time":stamp,
                          "changes":[["buy","99","4"]]}, at)
        snap = book.summary(111.)
        self.assertEqual(snap["best_bid_size_btc"], 4.)
        self.assertEqual(snap["bbo_ofi_10s_btc"], 0.)
        self.assertEqual(snap["bbo_ofi_coverage_10s"], 1.)
        self.assertEqual(snap["bbo_update_count_10s"], 10)

    def test_raw_retention_keeps_multiweek_inputs_and_bounds_growth(self):
        now = 40*86400
        with tempfile.TemporaryDirectory() as directory:
            store = ResearchStore(Path(directory)/'research.sqlite3')
            try:
                with store.db:
                    for days in (20,30,31):
                        at=now-days*86400
                        store.sample('coinbase_micro',str(days),at,at,{'mid':100})
                        store.db.execute('INSERT INTO trades VALUES(?,?,?,?,?,?,?)',
                            ('coinbase',str(days),at,at,100,1,'buy'))
                    store.sample('news_test','old_news',1,1,{'title':'old'})
                store.prune(now, batch_size=1)
                ids={r[0] for r in store.db.execute("SELECT sample_id FROM samples WHERE source='coinbase_micro'")}
                self.assertEqual(ids,{'20','30'})
                self.assertEqual({r[0] for r in store.db.execute('SELECT trade_id FROM trades')},ids)
                self.assertIsNotNone(store.latest('news_test',now,now))
                # try_status must swallow DB errors instead of crashing collector threads
                store.close()
                self.assertFalse(store.try_status('coinbase_micro', now, 'unavailable', 'db locked'))
            finally:
                try:
                    store.close()
                except Exception:
                    pass
