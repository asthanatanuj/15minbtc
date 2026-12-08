import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from btc15.terminal_chart import make_handler
from btc15.manual_paper import (
    ContractMeta,
    KalshiBookTracker,
    ManualPaperLedger,
)
from btc15.paper import Book


class ManualPaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "manual_paper.sqlite3"
        self.ledger = ManualPaperLedger(self.db_path)

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def _fresh_quote(self, ticker="KXBTC15M-TEST-1", *, yes_ask=0.45, yes_bid=0.44, no_ask=0.56, no_bid=0.55):
        return {
            "ticker": ticker,
            "source": "kalshi_ws",
            "updated_at": time.time(),
            "age_ms": 45.0,
            "stale": False,
            "updates_per_sec": 4.0,
            "yes_bid": yes_bid,
            "yes_ask": yes_ask,
            "no_bid": no_bid,
            "no_ask": no_ask,
            "yes_bid_size": 250.0,
            "yes_ask_size": 300.0,
            "no_bid_size": 300.0,
            "no_ask_size": 250.0,
            "strike": 50000.0,
            "close_time": int(time.time()) + 600,
        }

    def test_initial_budget_deposit_and_reset(self):
        snap = self.ledger.state_snapshot()
        self.assertEqual(snap["account"]["cash"], 300.0)
        self.assertEqual(snap["account"]["total_deposited"], 300.0)
        self.assertEqual(snap["account"]["equity"], 300.0)

        with self.assertRaises(ValueError):
            self.ledger.deposit(0.50)

        dep = self.ledger.deposit(150.0)
        self.assertEqual(dep["cash"], 450.0)
        self.assertEqual(dep["total_deposited"], 450.0)

        reset = self.ledger.reset_account()
        self.assertEqual(reset["cash"], 300.0)
        self.assertEqual(self.ledger.state_snapshot()["account"]["total_deposited"], 300.0)

    def test_book_tracker_snapshot_delta_ticker_and_rest_fallback(self):
        tr = KalshiBookTracker("KXBTC15M-TEST-1")
        t0 = 1_000_000.0
        tr.apply_orderbook_snapshot(
            {
                "market_ticker": "KXBTC15M-TEST-1",
                "yes_dollars_fp": [["0.4100", "50.0"], ["0.4200", "120.0"]],
                "no_dollars_fp": [["0.5600", "80.0"], ["0.5700", "200.0"]],
                "ts_ms": int(t0 * 1000),
            },
            seq=1,
            now_ts=t0,
        )
        s1 = tr.snapshot(now_ts=t0 + 0.05)
        self.assertEqual(s1["source"], "kalshi_ws")
        self.assertEqual(s1["yes_bid"], 0.42)
        self.assertEqual(s1["no_bid"], 0.57)
        self.assertEqual(s1["yes_ask"], 0.43)
        self.assertEqual(s1["no_ask"], 0.58)
        self.assertEqual(s1["yes_ask_size"], 200.0)
        self.assertEqual(s1["no_ask_size"], 120.0)
        self.assertFalse(s1["stale"])

        # Remove top NO bid level via negative delta -> yes_ask becomes 1 - 0.56 = 0.44
        res = tr.apply_orderbook_delta(
            {
                "market_ticker": "KXBTC15M-TEST-1",
                "side": "no",
                "price_dollars": "0.5700",
                "delta_fp": "-200.0",
                "ts_ms": int((t0 + 0.1) * 1000),
            },
            seq=2,
            now_ts=t0 + 0.1,
        )
        self.assertFalse(res["seq_gap"])
        s2 = tr.snapshot(now_ts=t0 + 0.12)
        self.assertEqual(s2["yes_ask"], 0.44)
        self.assertEqual(s2["yes_ask_size"], 80.0)

        # Seq jump is flagged cleanly
        res_gap = tr.apply_orderbook_delta(
            {
                "market_ticker": "KXBTC15M-TEST-1",
                "side": "yes",
                "price_dollars": "0.4250",
                "delta_fp": "10.0",
                "ts_ms": int((t0 + 0.2) * 1000),
            },
            seq=5,
            now_ts=t0 + 0.2,
        )
        self.assertTrue(res_gap["seq_gap"])

        # REST fallback kicks in when WS has gone idle past 0.15s relative to fresh REST
        tr.apply_rest_book(
            Book(
                yes_bid=0.43,
                yes_ask=0.44,
                no_bid=0.56,
                no_ask=0.57,
                yes_ask_size=500.0,
                no_ask_size=400.0,
                as_of=t0 + 1.0,
            ),
            fetched_at=t0 + 1.0,
        )
        s3 = tr.snapshot(now_ts=t0 + 1.05)
        self.assertEqual(s3["source"], "kalshi_rest")
        self.assertEqual(s3["yes_bid"], 0.43)
        self.assertEqual(s3["yes_ask_size"], 500.0)

    def test_buy_sell_and_settlement_lifecycle(self):
        q = self._fresh_quote(yes_ask=0.40, yes_bid=0.39, no_ask=0.61, no_bid=0.60)

        # Buy by $ budget
        r_buy = self.ledger.buy(ticker="KXBTC15M-TEST-1", side="yes", quote=q, spend_dollars=42.0)
        self.assertGreaterEqual(r_buy["qty"], 100)
        snap = self.ledger.state_snapshot(live_quote=q)
        self.assertEqual(len(snap["open_positions"]), 1)
        held = snap["open_positions"][0]["qty"]
        self.assertEqual(held, r_buy["qty"])
        self.assertLess(snap["account"]["cash"], 300.0)

        # Partial sell at live bid
        sell_part = held // 2
        r_sell = self.ledger.sell(ticker="KXBTC15M-TEST-1", side="yes", quote=q, qty=sell_part)
        self.assertEqual(r_sell["qty"], sell_part)

        # Official settlement resolves remaining contracts
        # Non-finalized / provisional ignored
        self.assertEqual(
            self.ledger.settle_from_market({"ticker": "KXBTC15M-TEST-1", "status": "open", "result": "yes"}),
            [],
        )
        self.assertEqual(
            self.ledger.settle_from_market(
                {"ticker": "KXBTC15M-TEST-1", "status": "finalized", "result": "yes", "is_provisional": True}
            ),
            [],
        )
        settled = self.ledger.settle_from_market(
            {"ticker": "KXBTC15M-TEST-1", "status": "finalized", "result": "yes"}
        )
        self.assertEqual(len(settled), 1)
        self.assertTrue(settled[0]["won"])
        final_snap = self.ledger.state_snapshot()
        self.assertEqual(len(final_snap["open_positions"]), 0)
        self.assertGreater(final_snap["account"]["cash"], 300.0)
        self.assertEqual(final_snap["account"]["wins"], 1)

    def test_rejections_stale_depth_cash_and_mismatch(self):
        q = self._fresh_quote()
        stale_q = dict(q, stale=True)
        with self.assertRaises(ValueError):
            self.ledger.buy(ticker="KXBTC15M-TEST-1", side="yes", quote=stale_q, qty=5)
        with self.assertRaises(ValueError):
            self.ledger.buy(ticker="OTHER-MKT", side="yes", quote=q, qty=5)
        with self.assertRaises(ValueError):
            self.ledger.buy(ticker="KXBTC15M-TEST-1", side="yes", quote=q, qty=9999)
        big_book_q = dict(q, yes_ask_size=5000.0)
        with self.assertRaises(ValueError):
            self.ledger.buy(ticker="KXBTC15M-TEST-1", side="yes", quote=big_book_q, qty=1000)

    def test_http_endpoints(self):
        quote = self._fresh_quote()
        fake_chart = {
            "tf_seconds": 10,
            "bars": [],
            "supply_zones": [],
            "demand_zones": [],
            "fvgs": [],
            "signals": [],
            "oracle": {"price": 50020.0},
            "market": {"ticker": quote["ticker"], "strike": 50000.0},
            "analytics": {"spot": 50020.0, "spot_source": "BRTI", "fair_yes_c": 54, "fair_no_c": 46},
            "session": {"session": "NY", "utc_time": "19:30 UTC", "open_warning": None},
        }
        fake_feed = SimpleNamespace(snapshot=lambda **kw: fake_chart)
        ledger = self.ledger

        class StubPaperFeed:
            def __init__(self):
                self.ledger = ledger

            def current_quote(self):
                return quote

            def paper_state(self, chart_state=None):
                return {
                    "server_ts": time.time(),
                    "quote": quote,
                    "spot": 50020.0,
                    "spot_source": "BRTI",
                    "fair_yes_c": 54,
                    "fair_no_c": 46,
                    **self.ledger.state_snapshot(live_quote=quote),
                }

        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(fake_feed, paper_feed=StubPaperFeed()))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            html_root = urlopen(f"http://127.0.0.1:{port}/", timeout=2).read().decode("utf-8")
            self.assertIn("/paper", html_root)

            html_paper = urlopen(f"http://127.0.0.1:{port}/paper", timeout=2).read().decode("utf-8")
            self.assertIn("Paper Desk", html_paper)

            st = json.loads(urlopen(f"http://127.0.0.1:{port}/api/paper/state", timeout=2).read())
            self.assertEqual(st["account"]["cash"], 300.0)

            dep_req = Request(
                f"http://127.0.0.1:{port}/api/paper/deposit",
                data=json.dumps({"amount": 100}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            dep_res = json.loads(urlopen(dep_req, timeout=2).read())
            self.assertEqual(dep_res["cash"], 400.0)

            buy_req = Request(
                f"http://127.0.0.1:{port}/api/paper/buy",
                data=json.dumps({"ticker": quote["ticker"], "side": "no", "qty": 10}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            buy_res = json.loads(urlopen(buy_req, timeout=2).read())
            self.assertTrue(buy_res["ok"])
            self.assertEqual(buy_res["qty"], 10)

            sell_req = Request(
                f"http://127.0.0.1:{port}/api/paper/sell",
                data=json.dumps({"ticker": quote["ticker"], "side": "no", "qty": 10}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            sell_res = json.loads(urlopen(sell_req, timeout=2).read())
            self.assertTrue(sell_res["ok"])

            bad_req = Request(
                f"http://127.0.0.1:{port}/api/paper/deposit",
                data=json.dumps({"amount": 0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(bad_req, timeout=2)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
