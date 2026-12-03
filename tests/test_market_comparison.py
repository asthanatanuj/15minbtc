from dataclasses import asdict, replace
import json
import queue
import threading
from unittest.mock import Mock, patch

import numpy as np
import requests

from btc15.comparison import comparison
from btc15.dashboard import ReviewWorker
from btc15.data import Candle, PublicReply, iso
from btc15.estimators import fit_component, raw_scores
from btc15.features import FEATURE_NAMES, make_features
from btc15.paper import Book, PaperLedger, Settings
from btc15.preferences import entry_budget, save_budget
from btc15.quote_audit import QuoteAudit
from btc15.robinhood import HUB, QUOTE_URL, RobinhoodReader, parse_contract
from btc15.secondary import BitstampClient
from tests.test_research import candles_before
from tests.test_review import CID, NOW, URL, WorkspaceFiles, source_fixture


def forecast(now=NOW):
    return {"ticker": "KXBTC15M-TEST", "forecast_cutoff": now, "forecast_created_at": now + 1,
            "close_time": now + 900, "model_id": "test", "p_yes": .85,
            "side": "yes", "confidence": .85}


def quote(now=NOW + 2, **changes):
    return {"ticker": "KXBTC15M-TEST", "quote_at": now, "yes_bid": .69, "yes_ask": .70,
            "no_bid": .29, "no_ask": .32, "source": "Robinhood test fixture", "url": URL, **changes}


class ComparisonTests(WorkspaceFiles):
    def test_actual_asks_and_independent_model_are_not_forced_to_agree(self):
        actual = comparison(forecast(), quote(yes_bid=.88, yes_ask=.90), Settings(), NOW + 2)
        self.assertTrue(actual["fresh"])
        yes, no = actual["sides"]["yes"], actual["sides"]["no"]
        self.assertEqual(yes["model_probability"], .85)
        self.assertEqual(yes["ask_implied_probability"], .90)
        self.assertAlmostEqual(yes["gross_gap"], -.05)
        self.assertAlmostEqual(yes["net_gap"], -.08)
        self.assertEqual(no["ask_implied_probability"], .32)

    def test_wrong_market_missing_price_and_old_quotes_cannot_look_fresh(self):
        self.assertFalse(comparison(forecast(), quote(ticker="OTHER"), Settings(), NOW + 2)["available"])
        self.assertFalse(comparison(forecast(), quote(), Settings(), NOW + 8)["fresh"])
        self.assertFalse(comparison(forecast(), quote(NOW + 60), Settings(), NOW + 60)["fresh"])
        self.assertIsNone(comparison(forecast(), quote(yes_ask=None), Settings(), NOW + 2)["sides"]["yes"])

    def test_budget_is_persisted_without_changing_other_settings(self):
        path = self.temp / "config.json"
        cfg = replace(Settings(), max_spend_per_trade=100, slippage_per_contract=.017)
        path.write_text(json.dumps(asdict(cfg)), encoding="utf-8")
        updated = save_budget(path, cfg, "125.50")
        self.assertEqual(updated.max_spend_per_trade, 125.5)
        self.assertEqual(Settings.load(path), updated)
        self.assertEqual(updated.slippage_per_contract, .017)
        self.assertEqual(entry_budget("1,000.00"), 1000)
        for invalid in ("NaN", "Infinity", "0", "-1", "1.001", "1000000.01", "abc", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                entry_budget(invalid)

    def test_changing_budget_keeps_existing_position_and_sizes_next_entry(self):
        cfg = Settings(forecast_schedule="every_minute", paper_entry_policy="confidence", max_spend_per_trade=100)
        worker = ReviewWorker(cfg, queue.Queue(), queue.Queue(), threading.Event(), threading.Event(),
                              Mock(), self.temp / "config.json")
        worker.paper = PaperLedger(self.temp / "paper.sqlite3", cfg)
        self.addCleanup(worker.paper.db.close)
        worker.store = Mock()
        book = Book(.69, .70, .29, .31, 10000, 10000, NOW)
        worker.paper.consider("FIRST", NOW + 900, .85, book, "test", NOW, forecast_seconds=900)
        before = worker.paper.position("FIRST")
        self.assertGreater(before["cost"], 99)
        worker.change_budget("25")
        self.assertEqual(worker.paper.position("FIRST"), before)
        self.assertEqual(worker.cfg.max_spend_per_trade, 25)
        worker.paper.consider("SECOND", NOW + 900, .85, book, "test", NOW, forecast_seconds=900)
        self.assertLessEqual(worker.paper.position("SECOND")["cost"], 25)
        self.assertGreater(worker.paper.position("SECOND")["cost"], 24)
        self.assertEqual(worker.events.get()[0], "settings")


class PublicQuoteTests(WorkspaceFiles):
    def test_discovery_uses_published_slug_for_exact_symbol(self):
        ref, props = source_fixture()
        event = {**props["event"], "urlSlugs": ["published-btc-15-minutes"]}
        reader = RobinhoodReader()
        self.addCleanup(reader.session.close)
        with patch.object(reader, "get_page", return_value=({"events": [event]}, HUB)):
            reader.warm(ref)
        self.assertEqual(reader.urls[ref["ticker"]], URL.replace("example-btc", "published-btc-15-minutes"))

    def reader_fixture(self, **changes):
        ref, props = source_fixture()
        reader = RobinhoodReader()
        self.addCleanup(reader.session.close)
        response = Mock(url=QUOTE_URL)
        response.json.return_value = {"status": "SUCCESS", "data": [{"status": "SUCCESS", "data": {
            **props["quotes"][CID], "updated_at": iso(NOW + 4), "ask_venue_timestamp": iso(NOW + 3),
            "bid_venue_timestamp": iso(NOW + 2), **changes}}]}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        reader.session.get = Mock(return_value=response)
        return reader, parse_contract(props, ref, URL), ref

    def test_public_poll_uses_verified_id_and_oldest_quote_timestamp(self):
        reader, contract, _ = self.reader_fixture()
        latest = reader.live_quote(contract)
        self.assertEqual(latest.quote_at, NOW + 2)
        self.assertEqual(latest.yes_ask, .70)
        self.assertEqual(latest.source, "Robinhood public quote feed")
        reader.session.get.assert_called_once_with(QUOTE_URL, params={"ids": CID}, timeout=5)

    def test_quote_identity_must_match_and_null_never_becomes_zero(self):
        reader, contract, _ = self.reader_fixture(instrument_id="other")
        with self.assertRaisesRegex(ValueError, "identity"):
            reader.live_quote(contract)
        reader, contract, _ = self.reader_fixture(yes_ask_price=None)
        self.assertIsNone(reader.live_quote(contract).yes_ask)

    def test_failed_refresh_preserves_real_old_timestamp_and_marks_snapshot(self):
        reader, contract, ref = self.reader_fixture()
        reader.urls[ref["ticker"]] = URL
        reader.contracts[ref["ticker"]] = contract
        reader.session.get.side_effect = requests.Timeout("offline")
        actual = reader.read(ref)
        self.assertEqual(actual.quote_at, contract.quote_at)
        self.assertEqual(actual.source, "Robinhood last known snapshot")


class QuoteAuditTests(WorkspaceFiles):
    def audit_fixture(self):
        audit = QuoteAudit(self.temp / "audit.sqlite3")
        self.addCleanup(audit.db.close)
        return audit

    def test_quote_must_arrive_after_prediction_and_be_fresh(self):
        audit = self.audit_fixture()
        for q, now in ((quote(NOW), NOW + 2), (quote(), NOW + 8),
                       (quote(ticker="OTHER"), NOW + 2), (quote(yes_ask=None), NOW + 2)):
            audit.observe(forecast(), q, Settings(), now)
        self.assertEqual(audit.report()["observed_forecasts"], 0)

    def test_deduplication_and_executable_bid_followups_include_costs(self):
        audit = self.audit_fixture()
        audit.observe(forecast(), quote(), Settings(), NOW + 2)
        audit.observe(forecast(), quote(NOW + 3, yes_ask=.71), Settings(), NOW + 3)
        audit.observe(forecast(), quote(NOW + 32, yes_bid=.75, yes_ask=.76), Settings(), NOW + 32)
        next_forecast = forecast(NOW + 60)
        audit.observe(next_forecast, quote(NOW + 62, yes_bid=.78, yes_ask=.79), Settings(), NOW + 62)
        report = audit.report()
        self.assertEqual(report["observed_forecasts"], 2)
        for horizon, expected_net in (("30", -.01), ("60", .02)):
            sample = report["followups"][horizon]
            self.assertEqual(sample["count"], 1)
            self.assertEqual(sample["contracts"], 1)
            self.assertAlmostEqual(sample["mean_change_after_assumed_round_trip_costs"], expected_net)

    def test_missing_or_replayed_quote_does_not_invent_followup(self):
        audit = self.audit_fixture()
        audit.observe(forecast(), quote(), Settings(), NOW + 2)
        audit.observe(forecast(), quote(), Settings(), NOW + 32)
        audit.observe(forecast(), quote(NOW + 32, yes_bid=None), Settings(), NOW + 32)
        self.assertEqual(audit.report()["followups"]["30"]["count"], 0)


class SecondaryFeedTests(WorkspaceFiles):
    def test_secondary_features_use_only_completed_minutes_and_detect_basis(self):
        primary = candles_before(NOW)
        secondary = {t: Candle(t, c.open * 1.001, c.high * 1.001, c.low * 1.001,
                               c.close * 1.001, c.volume) for t, c in primary.items()}
        expected = make_features(primary, NOW, 60000, 900, secondary)
        self.assertEqual(len(expected), 164)
        self.assertAlmostEqual(expected[FEATURE_NAMES.index("bitstamp_basis_bps")], np.log(1.001) * 10000)
        secondary[NOW] = Candle(NOW, 1e6, 1e6, 1e6, 1e6, 1e6)
        np.testing.assert_array_equal(expected, make_features(primary, NOW, 60000, 900, secondary))
        del secondary[NOW - 120]
        with self.assertRaisesRegex(ValueError, "Missing"):
            make_features(primary, NOW, 60000, 900, secondary)

    def test_bitstamp_parser_excludes_open_or_out_of_range_candles(self):
        client = BitstampClient()
        self.addCleanup(client.session.close)
        rows = [{"timestamp": str(t), "open": "10", "high": "12", "low": "9", "close": "11", "volume": "2"}
                for t in (NOW - 120, NOW - 60, NOW, NOW + 60)]
        with patch.object(client, "get", return_value=PublicReply({"data": {"ohlc": rows}}, NOW + 30, NOW + 30)), \
                patch("btc15.secondary.time.time", return_value=NOW + 30):
            self.assertEqual([c.time for c in client.candles(NOW - 60, NOW + 60)], [NOW - 60])
        with self.assertRaises(ValueError):
            client.candles(NOW, NOW + 1001 * 60)

    def test_selected_tree_features_retain_global_indices_on_export(self):
        rng = np.random.default_rng(54)
        X = rng.normal(size=(800, 6))
        y = (X[:, 4] + X[:, 1] > 0).astype(int)
        spec = {"kind": "hist", "depth": 2, "leaf": 15, "l2": 1., "iterations": 30}
        selected = [4, 1]
        restricted = fit_component({**spec, "feature_indices": selected}, X, y)
        compact = fit_component(spec, X[:, selected], y)
        unseen = rng.normal(size=(100, 6))
        np.testing.assert_allclose(raw_scores(restricted, unseen), raw_scores(compact, unseen[:, selected]), atol=1e-12)
