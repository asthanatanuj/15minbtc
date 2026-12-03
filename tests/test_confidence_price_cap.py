from dataclasses import replace
from unittest.mock import Mock, patch

from btc15.cli import watch_cycle
from btc15.data import market_window
from btc15.paper import Book, PaperLedger, Settings
from btc15.quotes import paper_entry_book
from btc15.review import build_ticket, recheck_ticket
from tests.test_review import WorkspaceFiles, NOW, draft_fixture
from tests import test_stream, test_forecast_validation


def settings(**changes):
    return Settings(forecast_schedule="every_minute", paper_entry_policy="confidence",
                    max_entry_ask=.9, max_spend_per_trade=100, **changes)


class ConfidencePriceCapTests(WorkspaceFiles):
    def ledger(self):
        ledger = PaperLedger(self.temp / "paper.sqlite3", settings())
        self.addCleanup(ledger.db.close)
        return ledger

    def test_eighty_percent_buys_below_ninety_despite_negative_edge_and_wide_spread(self):
        ledger = self.ledger()
        for ticker, p, book in (("yes", .8, Book(.5, .89, .1, .5, 1000, 1000, NOW)),
                                ("no", .2, Book(.1, .5, .5, .89, 1000, 1000, NOW))):
            result = ledger.consider(ticker, NOW+900, p, book, "model", NOW, forecast_seconds=900)
            self.assertEqual(result["action"], "PAPER_BUY")
            self.assertLess(result["edge"], 0)
            self.assertLessEqual(result["cost"], 100)
            self.assertEqual(result["side"], ticker)

    def test_exactly_ninety_and_higher_skip_then_retry_below_cap_once(self):
        ledger = self.ledger()
        for ask in (.9, .91):
            result = ledger.consider("x", NOW+900, .95, Book(.89, ask, .05, .1, 1000, 1000, NOW),
                                     "model", NOW, forecast_seconds=900)
            self.assertEqual(result["action"], "SKIP")
            self.assertIn("below $0.90", result["reason"])
        result = ledger.consider("x", NOW+900, .8, Book(.88, .89, .11, .12, 1000, 1000, NOW),
                                 "model", NOW, forecast_seconds=900)
        self.assertEqual(result["action"], "PAPER_BUY")
        repeated = ledger.consider("x", NOW+900, .8, Book(.88, .89, .11, .12, 1000, 1000, NOW),
                                   "model", NOW, forecast_seconds=900)
        self.assertEqual(repeated["action"], "SKIP")
        self.assertEqual(ledger.status(NOW)["open_positions"], 1)

    def test_cheaper_price_never_overrides_below_eighty_confidence(self):
        ledger = self.ledger()
        result = ledger.consider("x", NOW+900, .799, Book(.4, .41, .59, .6, 1000, 1000, NOW),
                                 "model", NOW, forecast_seconds=900)
        self.assertEqual(result["action"], "SKIP")
        self.assertEqual(ledger.status(NOW)["cash"], 1000)

    def test_stream_uses_rh_price_not_reference_price_and_records_source(self):
        ledger, model, market, clock, client = test_stream.MinuteUpdateTests.fixtures(self)
        cfg = settings(paper_quote_source="robinhood")
        ledger.settings = cfg
        start, end, strike = market_window(market)
        rh = replace(draft_fixture()[2], symbol=market["ticker"], start=start, close=end, target=strike,
                     yes_bid=.88, yes_ask=.89, no_bid=.11, no_ask=.12, source="Robinhood public quote feed")
        client.paper_robinhood_quote = Mock(return_value=(rh, NOW))
        events = Mock()
        with patch("btc15.stream.time.time", return_value=NOW), patch("btc15.stream.predict", return_value=.8):
            watch_cycle(model, cfg, ledger, client, on_decision=events)
        result = events.call_args.args[0]
        self.assertEqual(result["action"], "PAPER_BUY")
        self.assertEqual(result["ask"], .89)
        self.assertEqual(result["quote_source"], "Robinhood public quote feed")
        self.assertIn("size proxy", result["quote_provenance"]["liquidity_assumption"])

    def test_rh_mode_cannot_silently_use_missing_mismatched_or_stale_quotes(self):
        ref, _, rh, _, _ = draft_fixture()
        rh = replace(rh, source="Robinhood public quote feed")
        cfg = settings(paper_quote_source="robinhood")
        book = Book(.69, .7, .29, .3, 1000, 1000, NOW)
        client = Mock()
        for pair in (None, (replace(rh, symbol="wrong"), NOW),
                     (replace(rh, quote_at=NOW-6), NOW),
                     (replace(rh, source="Robinhood last known snapshot"), NOW), (rh, NOW+1)):
            client.paper_robinhood_quote.return_value = pair
            with patch("btc15.quotes.time.time", return_value=NOW), self.assertRaises(ValueError):
                paper_entry_book(client, ref, book, cfg)

    def test_manual_draft_and_recheck_allow_negative_edge_but_respect_ask_cap(self):
        ref, _, rh, decision, _ = draft_fixture()
        cfg = settings()
        decision = {**decision, "p_yes": .8, "quantity": 100}
        rh = replace(rh, yes_bid=.7, yes_ask=.89)
        ticket = build_ticket(decision, ref, rh, cfg, NOW+1)
        self.assertLess(ticket["estimated_edge"], 0)
        self.assertEqual(recheck_ticket(ticket, rh, cfg, NOW+1)["observed_ask"], .89)
        at_cap = replace(rh, yes_ask=.9)
        for action in (lambda: build_ticket(decision, ref, at_cap, cfg, NOW+1),
                       lambda: recheck_ticket(ticket, at_cap, cfg, NOW+1)):
            with self.assertRaisesRegex(ValueError, "below"):
                action()

    def test_validation_uses_confidence_policy_and_strict_price_cap(self):
        forecasts = [test_forecast_validation.prediction(p=.8)]
        quote = test_forecast_validation.quote(ask=.89, bid=.7)
        report, rows, _, entries = test_forecast_validation.run_analysis(forecasts, quotes=[quote], cfg=settings())
        self.assertTrue(rows[0]["quote_actionable"])
        self.assertTrue(entries)
        self.assertEqual(report["rules"]["paper_entry_policy"], "confidence")
        _, rows, _, entries = test_forecast_validation.run_analysis(forecasts, quotes=[{**quote, "yes_ask": .9}], cfg=settings())
        self.assertEqual(rows[0]["quote_status"], "ask_at_or_above_cap")
        self.assertFalse(entries)

    def test_invalid_cap_and_price_source_are_rejected(self):
        for changes in ({"max_entry_ask": 0}, {"max_entry_ask": 1.1}, {"paper_quote_source": "unknown"}):
            with self.assertRaises(ValueError):
                Settings(**changes)
