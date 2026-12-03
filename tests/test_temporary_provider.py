from dataclasses import replace
import json
from unittest.mock import Mock, patch

from btc15.data import PublicClient, PublicReply, iso, market_window
from btc15.paper import PaperLedger, Settings, Book, parse_book
from btc15.polymarket_us import PolymarketUS, PREFIX, SOURCE, normalized_market, temporary_schedule
from btc15.model import write_json
from btc15.dashboard import ReviewWorker
from tests.test_review import NOW, WorkspaceFiles
from tests import test_stream
import queue
import threading


def raw_market(**changes):
    return {"slug": "btc-test-window", "active": True, "closed": False, "feeCoefficient": .11,
            "description": "CF Benchmarks BRTI: 60 BRTI prices form a simple average; greater than or equal resolves Up.",
            "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN", "horizon": "15m",
                "asset": {"symbol": "btc"}, "indexSymbol": "BRTI", "windowStart": iso(NOW),
                "windowEnd": iso(NOW+900), "priceToBeat": {"value": "60000.00", "currency": "USD"}}, **changes}


def book_reply(raw=None):
    raw = raw or raw_market()
    return PublicReply({"marketData": {"marketSlug": raw["slug"], "state": "MARKET_STATE_OPEN",
        "bids": [{"px": {"value": ".65", "currency": "USD"}, "qty": "100"}],
        "offers": [{"px": {"value": ".66", "currency": "USD"}, "qty": "3.9"}],
        "transactTime": iso(NOW-60)}}, NOW+1, NOW)


class TemporaryProviderTests(WorkspaceFiles):
    def reader(self):
        reader = PolymarketUS(self.temp)
        self.addCleanup(reader.session.close)
        return reader

    def schedule(self):
        path = self.temp/"temporary_provider.json"
        write_json(path, {"provider": "polymarket_us", "starts_at": iso(NOW), "ends_at": iso(NOW+900)})
        return path

    def test_switch_is_exclusive_at_deadline_and_survives_process_restart(self):
        path = self.schedule()
        self.assertIsNone(temporary_schedule(path, NOW-1))
        self.assertEqual(temporary_schedule(path, NOW)["deadline"], NOW+900)
        self.assertTrue(temporary_schedule(path, NOW+899))
        self.assertIsNone(temporary_schedule(path, NOW+900))
        self.assertIsNone(temporary_schedule(path, NOW+86400))

    def test_public_client_routes_back_to_kalshi_at_exact_deadline(self):
        client = PublicClient(provider_schedule_path=self.schedule())
        self.addCleanup(client.session.close)
        client._polymarket_client = Mock()
        client._polymarket_client.open_markets.return_value = [normalized_market(raw_market())]
        client.get = Mock(return_value=PublicReply({"markets": [{"ticker": "kalshi"}]}, NOW+900, NOW+900))
        with patch("btc15.data.time.time", return_value=NOW+899):
            result = client.open_markets()
            self.assertTrue(result[0]["ticker"].startswith(PREFIX))
            self.assertEqual(result[0]["provider_entry_deadline"], NOW+900)
        with patch("btc15.data.time.time", return_value=NOW+900):
            self.assertEqual(client.open_markets(), [{"ticker": "kalshi"}])
            with self.assertRaisesRegex(ValueError, "ended"):
                client.book(PREFIX+"btc-test-window")
        client._polymarket_client.book.assert_not_called()

    def test_contract_namespace_and_actual_rules_are_checked(self):
        m = normalized_market(raw_market())
        self.assertTrue(m["ticker"].startswith(PREFIX))
        self.assertEqual(market_window(m), (NOW, NOW+900, 60000))
        for raw in (raw_market(description="Chainlink close price"), raw_market(assetPriceTerms={})):
            with self.assertRaises(ValueError):
                normalized_market(raw)
        with self.assertRaises(ValueError):
            market_window({**m, "ticker": "KXBTC15M-imposter"})

    def test_book_preserves_real_sizes_and_snapshot_time(self):
        reader = self.reader(); raw = raw_market();ticker = PREFIX+raw["slug"]
        reader.cache[ticker] = raw; reader.get = Mock(return_value=book_reply(raw))
        reply = reader.book(ticker);book = parse_book(reply)
        self.assertEqual(book.yes_ask, .66)
        self.assertAlmostEqual(book.no_ask, .35)
        self.assertEqual(book.yes_ask_size, 3.9)
        self.assertEqual(book.no_ask_size, 100)
        self.assertEqual(book.as_of, NOW)
        self.assertEqual(reply.payload["quote_provenance"]["book_last_changed_at"], iso(NOW-60))

    def test_unverified_or_nonbinary_settlement_never_labels_a_trade(self):
        reader = self.reader();raw = raw_market(closed=True)
        raw["assetPriceTerms"]["settlementPrice"] = {"value": "60001", "currency": "USD"}
        ticker = PREFIX+raw["slug"]
        for value in (.5, 0):
            reader.get = Mock(side_effect=[PublicReply({"market": raw}, NOW+901, NOW+901),
                PublicReply({"slug": raw["slug"], "settlement": value}, NOW+901, NOW+901)])
            with patch("btc15.polymarket_us.time.time", return_value=NOW+901), self.assertRaises(ValueError):
                reader.market(ticker)

    def test_official_settlement_can_be_read_after_temporary_mode_ends(self):
        reader = self.reader();raw = raw_market(closed=True)
        raw["assetPriceTerms"]["settlementPrice"] = {"value": "60000", "currency": "USD"}
        reader.get = Mock(side_effect=[PublicReply({"market": raw}, NOW+901, NOW+901),
            PublicReply({"slug": raw["slug"], "settlement": 1}, NOW+901, NOW+901)])
        with patch("btc15.polymarket_us.time.time", return_value=NOW+901):
            m = reader.market(PREFIX+raw["slug"])
        self.assertEqual((m["status"], m["result"], m["is_provisional"]), ("settled", "yes", False))

    def ledger(self):
        cfg = Settings(forecast_schedule="every_minute", paper_entry_policy="confidence", paper_quote_source="robinhood",
                       max_spend_per_trade=100, max_entry_ask=.9)
        ledger = PaperLedger(self.temp/"paper.sqlite3", cfg)
        self.addCleanup(ledger.db.close)
        return ledger

    def test_paper_buys_negative_edge_at_80_and_uses_provider_fee_and_same_account(self):
        ledger = self.ledger();ticker = PREFIX+"btc-test-window"
        prov = {"source": SOURCE, "ticker": ticker, "valid_until": NOW+30, "fee_coefficient": .11}
        result = ledger.consider(ticker, NOW+900, .8, Book(.88,.89,.11,.12,1000,1000,NOW), "model",NOW,
            forecast_seconds=900,quote_provenance=prov)
        self.assertEqual(result["action"], "PAPER_BUY")
        self.assertLess(result["edge"], 0)
        self.assertAlmostEqual(result["fee_per_contract"], .11*.9*.1)
        self.assertLessEqual(result["cost"], 100)
        self.assertAlmostEqual(ledger.status(NOW)["cash"], 1000-result["cost"])

    def test_deadline_is_rechecked_after_ledger_lock_wait(self):
        ledger = self.ledger();ticker = PREFIX+"btc-test-window"
        prov = {"source": SOURCE, "ticker": ticker, "valid_until": NOW+15, "fee_coefficient": .11}
        with patch("btc15.paper.time.monotonic", side_effect=[0., 2.]):
            result = ledger.consider(ticker, NOW+900, .8, Book(.7,.71,.29,.3,1000,1000,NOW+14),
                "model",NOW+14,forecast_seconds=900,quote_provenance=prov)
        self.assertEqual(result["action"], "SKIP")
        self.assertIsNone(ledger.position(ticker))

    def test_polymarket_entries_never_create_robinhood_handoffs(self):
        worker = ReviewWorker(Settings(), queue.Queue(), queue.Queue(), threading.Event(), threading.Event(), Mock())
        worker.store = Mock();worker.quote_monitor = Mock()
        worker.on_decision({"action": "PAPER_BUY", "forecast_cutoff": NOW}, {"ticker": PREFIX+"btc-test-window", "provider": "polymarket_us"})
        self.assertEqual(worker.pending, {})
