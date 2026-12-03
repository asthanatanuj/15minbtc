from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa, ed25519, padding
import base64

from btc15.brti import BrtiClient, brti_observation
from btc15.context import AUX_NAMES, AUX_SCHEMA, ObservableContext
from btc15.external import parse_bea_schedule, parse_headlines
from btc15.feedback import FeedbackStore, FeedbackPredictor, error_report, prospective_gate, train_challenger
from btc15.microstructure import CoinbaseBook
from btc15.model import model_hash, write_json
from btc15.paper import Book, PaperLedger, Settings, parse_book
from btc15.data import PublicReply
from btc15.estimators import probabilities
from btc15.features import Dataset, FEATURE_NAMES
from btc15.minute_training import refit_for_deployment
from btc15.learning_runtime import LearningRuntime
from btc15.regimes import ThirdVenueFrame, THIRD_NAMES
from btc15.research_store import ResearchStore
from tests.test_research import reference_market, candles_before
from tests.test_review import WorkspaceFiles, NOW


def context(now=NOW, **changes):
    data = {name: 0. for name in AUX_NAMES}
    data.update(base_p_yes=.55, minutes_remaining=5, micro_available=1, coverage_60s=1, **changes)
    return {"schema": AUX_SCHEMA, "as_of": now, "values": [data[k] for k in AUX_NAMES]}


class MarketDataTests(WorkspaceFiles):
    def test_book_updates_are_absolute_and_trade_side_is_aggressor(self):
        book = CoinbaseBook()
        book.consume({"type": "snapshot", "product_id": "BTC-USD", "bids": [["99", "2"]], "asks": [["101", "3"]]}, NOW)
        book.consume({"type": "l2update", "product_id": "BTC-USD", "time": "2027-01-15T08:00:00Z",
                      "changes": [["buy", "99", "5"]]}, NOW)
        self.assertEqual(book.bids[99], 5)
        trade = book.consume({"type": "match", "product_id": "BTC-USD", "trade_id": 1,
            "time": "2027-01-15T08:00:00Z", "price": "101", "size": "2", "side": "sell"}, NOW)
        self.assertEqual(trade[-1], "buy")

    def test_trade_gaps_restart_coverage_and_replays_are_ignored(self):
        book = CoinbaseBook()
        msg = {"type": "match", "product_id": "BTC-USD", "trade_id": 1,
               "time": "2027-01-15T08:00:00Z", "price": "100", "size": "1", "side": "buy"}
        book.consume(msg, NOW)
        book.started = NOW - 120
        book.consume({**msg, "trade_id": 3}, NOW + 2)
        self.assertEqual(book.started, NOW + 2)
        self.assertIsNone(book.consume({**msg, "trade_id": 3}, NOW + 3))
        self.assertIsNone(book.consume({**msg, "type": "last_match"}, NOW + 3))

    def test_causal_joins_exclude_data_observed_after_prediction(self):
        path = self.temp / "research.sqlite3"
        store = ResearchStore(path)
        with store.db:
            store.sample("brti", "late", NOW - 1, NOW + 2, {"value": 60001})
            store.sample("bitstamp_quote", "old", NOW - 20, NOW - 20, {"mid": 60000})
        store.close()
        reader = ObservableContext(path)
        self.addCleanup(reader.close)
        snap = dict(zip(AUX_NAMES, reader.snapshot(NOW, 60000, .8, 5, 0)["values"]))
        self.assertEqual(snap["brti_available"], 0)
        self.assertEqual(snap["fresh_venue_count"], 0)
        snap = dict(zip(AUX_NAMES, reader.snapshot(NOW + 2, 60000, .8, 5, 0)["values"]))
        self.assertEqual(snap["brti_available"], 1)

    def test_calendar_revisions_apply_only_after_first_observation(self):
        reader = ObservableContext(self.temp / "calendar.sqlite3")
        self.addCleanup(reader.close)
        with reader.store.db:
            reader.store.db.executemany("INSERT INTO calendar_events VALUES (?,?,?,?,?)", [
                ("release", NOW - 1, NOW + 600, "GDP", "official"),
                ("release", NOW + 1, NOW + 1800, "GDP", "official")])
        before = dict(zip(AUX_NAMES, reader.snapshot(NOW, 60000, .8, 5, 0)["values"]))
        after = dict(zip(AUX_NAMES, reader.snapshot(NOW + 2, 60000, .8, 5, 0)["values"]))
        self.assertEqual(before["release_next_15m"], 1)
        self.assertEqual(after["release_next_15m"], 0)

    def test_third_venue_future_prices_and_gaps_are_not_filled(self):
        candles = candles_before(NOW)
        frame = ThirdVenueFrame(candles)
        first = frame.features(NOW, 60000, 60001, 60000)
        self.assertEqual(first[0], 1)
        from btc15.data import Candle
        candles[NOW] = Candle(NOW, 1e6, 1e6, 1e6, 1e6, 1e6)
        np.testing.assert_array_equal(first, ThirdVenueFrame(candles).features(NOW, 60000, 60001, 60000))
        del candles[NOW - 60]
        absent = ThirdVenueFrame(candles).features(NOW, 60000, 60001, 60000)
        self.assertEqual(absent[0], 0)
        self.assertEqual(absent[THIRD_NAMES.index("bitfinex_basis_bps")], 0)

    def test_news_bytes_and_bea_schedule_timezone_parse(self):
        xml = b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?><rss><channel><item><title>Bitcoin ETF flows</title><link>https://publisher.example/news</link><pubDate>Wed, 25 Nov 2026 10:00:00 GMT</pubDate></item></channel></rss>'
        self.assertEqual(parse_headlines(xml)[0]["topics"], ["etf"])
        raw = '<th>Year 2026</th><tr><td>November 25 8:30 AM</td><td>News</td><td>GDP</td></tr>'
        self.assertEqual(parse_bea_schedule(raw)[0][0], 1795613400)


class BrtiTests(WorkspaceFiles):
    def test_auth_signatures_verify_and_non_data_paths_are_rejected(self):
        for private in (rsa.generate_private_key(public_exponent=65537, key_size=2048), ed25519.Ed25519PrivateKey.generate()):
            client = BrtiClient("test-key", private)
            self.addCleanup(client.session.close)
            headers = client.headers("/trade-api/v2/cfbenchmarks/values?id=BRTI", NOW)
            message = (headers["KALSHI-ACCESS-TIMESTAMP"] + "GET/trade-api/v2/cfbenchmarks/values").encode()
            signature = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"])
            if isinstance(private, ed25519.Ed25519PrivateKey):
                private.public_key().verify(signature, message)
            else:
                private.public_key().verify(signature, message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
            with self.assertRaises(ValueError):
                client.headers("/trade-api/v2/portfolio/orders", NOW)

    def test_brti_requires_matching_id_and_tracks_average_coverage(self):
        raw = {"type": "cfbenchmarks_value", "msg": {"index_id": "BRTI", "data": json.dumps({"id": "BRTI", "time": NOW * 1000, "value": "60000.12"}),
                "avg_60s_data": {"value": "59999", "window_size": 3, "window_start_ts_ms": (NOW - 2) * 1000, "window_end_ts_exclusive": NOW * 1000}}}
        at, data = brti_observation(raw, NOW)
        self.assertEqual(at, NOW)
        self.assertEqual(data["avg_count"], 3)
        raw["msg"]["data"] = json.dumps({"id": "ETHUSD_RTI", "time": NOW * 1000, "value": "3"})
        with self.assertRaises(ValueError):
            brti_observation(raw, NOW)


class FeedbackTests(WorkspaceFiles):
    def test_corrupt_feedback_weights_preserve_base_probability_and_observed_features(self):
        runtime = LearningRuntime.__new__(LearningRuntime)
        runtime.research_only = False
        observed = context(NOW)
        runtime.context = Mock()
        runtime.context.snapshot.return_value = observed
        runtime.predictor = Mock()
        runtime.predictor.predict.side_effect = ValueError("corrupt optional weights")
        actual, prediction = runtime.snapshot(NOW, 60000, .55, 5, 0)
        self.assertIs(actual, observed)
        self.assertEqual(prediction["p_yes"], .55)

    def test_recent_deployment_fit_preserves_evaluation_and_purges_context(self):
        horizons = np.tile(np.arange(900, 0, -60), 960)
        ends = np.repeat(NOW + np.arange(960) * 900, 15)
        X = np.zeros((len(ends), len(FEATURE_NAMES)))
        X[:, -1] = horizons / 60
        ds = Dataset(X, np.repeat(np.arange(960) % 2, 15), ends - horizons, ends,
                     np.repeat(np.arange(960).astype(str), 15).tolist(), remaining_seconds=0)
        frozen = {"synthetic": False, "algorithm": "fixed", "model_id": "evaluation",
                  "report": {"held_out": {"accuracy": .55}}}
        write_json(self.temp / "model.json", frozen)
        write_json(self.temp / "training_plan.json", {"candidates": [{"name": "fixed", "kind": "linear", "C": .01}]})
        original = (self.temp / "model.json").read_bytes()
        with patch("btc15.minute_training.fit_calibrated", return_value={"estimator": {"kind": "test"}}) as fitter:
            deployed = refit_for_deployment(ds, frozen, self.temp)
        _, _, tr, ca = fitter.call_args.args
        self.assertLess(ds.ends[tr].max(), ds.cutoffs[ca].min() - 27 * 3600)
        self.assertEqual(ds.ends[ca].max(), ds.ends.max())
        self.assertTrue(set(np.array(ds.tickers)[tr]).isdisjoint(np.array(ds.tickers)[ca]))
        self.assertEqual((self.temp / "model.json").read_bytes(), original)
        self.assertFalse(deployed["deployment"]["historical_test_metrics_apply"])
        self.assertEqual(deployed["report"]["held_out"], frozen["report"]["held_out"])

    def test_regime_calibration_uses_declared_group_and_falls_back(self):
        fitted = {"estimator": {"kind": "linear", "indices": [0], "mean": [0], "scale": [1], "coef": [1], "intercept": 0},
                  "regime_feature_index": 1, "horizon_calibrations": {"480": {"coefficient": 1., "intercept": 0.,
                      "regimes": {"1": {"coefficient": 1., "intercept": 2.}}}}}
        result = probabilities(fitted, [[0, 0, 8], [0, 1, 8]])
        self.assertAlmostEqual(result[0], .5)
        self.assertAlmostEqual(result[1], 1 / (1 + np.exp(-2)))

    def test_complement_prices_do_not_create_float_rounding_surcharges(self):
        cfg = Settings(forecast_schedule="every_minute", paper_entry_policy="value", max_spend_per_trade=100, daily_loss_limit=200)
        ledger = PaperLedger(self.temp / "exact.sqlite3", cfg)
        self.addCleanup(ledger.db.close)
        book = parse_book(PublicReply({"orderbook_fp": {"yes_dollars": [[".82", "1000"]],
                                                       "no_dollars": [[".17", "1000"]]}}, NOW, NOW))
        result = ledger.consider("exact", NOW + 900, .90, book, "test", NOW, forecast_seconds=900)
        self.assertEqual(result["quantity"], 116)
        self.assertEqual(result["cost"], 99.76)

    def test_verified_outcomes_only_and_future_context_is_rejected(self):
        store = FeedbackStore(self.temp / "feedback.sqlite3")
        self.addCleanup(store.db.close)
        market = reference_market(NOW + 900)
        item = {"ticker": market["ticker"], "forecast_cutoff": NOW, "forecast_created_at": NOW,
                "close_time": NOW + 900, "p_yes": .8, "model_id": "base", "additional_inputs": context(NOW + 1)}
        with self.assertRaises(ValueError):
            store.add_forecast(item)
        item["additional_inputs"] = context(NOW)
        self.assertFalse(store.add_forecast({**item, "forecast_created_at": NOW + 60}))
        store.add_forecast(item)
        for invalid in ({**market, "is_provisional": True}, {**market, "status": "active"}):
            with self.assertRaises(ValueError):
                store.confirm(invalid, NOW + 901)
        self.assertEqual(store.examples(NOW + 902), [])
        store.confirm(market, NOW + 901)
        self.assertEqual(len(store.examples(NOW + 902)), 1)
        with self.assertRaises(ValueError):
            store.confirm({**market, "result": "no"}, NOW + 903)

    def test_too_few_contracts_cannot_change_weights(self):
        model, report = train_challenger([], NOW)
        self.assertIsNone(model)
        self.assertEqual(report["required_contracts"], 500)

    def test_fixed_challenger_fits_past_data_and_stays_in_shadow(self):
        rows = []
        for i in range(240):
            y = i % 2
            ctx = context(NOW + i * 900 - 300, book_imbalance_10=float(y * 2 - 1))
            rows.append({"ticker": str(i), "close_time": NOW + i * 900, "actual_yes": y, "context": json.dumps(ctx)})
        model, report = train_challenger(rows, NOW + 241 * 900, minimum_contracts=200)
        self.assertIsNotNone(model)
        self.assertEqual(report["state"], "shadow_only")
        self.assertNotIn("prospective_validation", model)
        self.assertLess(report["brier_score"], report["base_brier_score"])
        directory = self.temp / "models"
        write_json(directory / "challenger.json", model)
        predictor = FeedbackPredictor(directory)
        current = context(model["created_at"] + 1, book_imbalance_10=1.)
        prediction = predictor.predict(current, .55, model["created_at"] + 1)
        self.assertEqual(prediction["p_yes"], .55)
        self.assertIn("shadow_p_yes", prediction)
        current["values"][AUX_NAMES.index("brti_available")] = 1
        self.assertNotIn("shadow_p_yes", predictor.predict(current, .55, model["created_at"] + 1))

    def test_activation_requires_new_markets_and_multiple_days(self):
        model = {"model_id": "challenger", "created_at": NOW}
        rows = [{"ticker": str(i), "shadow_id": "challenger", "shadow_p": .9, "base_p": .55,
                 "created_at": NOW + i * 3600 + 1, "close_time": NOW + i * 3600 + 900, "actual_yes": 1} for i in range(100)]
        self.assertFalse(prospective_gate(rows[:20], model)["promote"])
        self.assertTrue(prospective_gate(rows, model)["promote"])
        for row in rows:
            row["chosen_p"] = .95
        self.assertFalse(prospective_gate(rows, model)["promote"])
        for row in rows:
            row.pop("chosen_p")
            row["shadow_p"] = .1
        self.assertFalse(prospective_gate(rows, model)["promote"])

    def test_value_policy_blocks_negative_edge_and_preserves_budget(self):
        cfg = Settings(forecast_schedule="every_minute", paper_entry_policy="value", max_spend_per_trade=100, daily_loss_limit=200)
        ledger = PaperLedger(self.temp / "paper.sqlite3", cfg)
        self.addCleanup(ledger.db.close)
        expensive = Book(.89, .90, .09, .10, 10000, 10000, NOW)
        rejected = ledger.consider("expensive", NOW + 900, .85, expensive, "test", NOW, forecast_seconds=900)
        self.assertEqual(rejected["action"], "SKIP")
        self.assertIn("edge", rejected["reason"])
        cheap = Book(.69, .70, .29, .30, 10000, 10000, NOW)
        accepted = ledger.consider("value", NOW + 900, .85, cheap, "test", NOW, forecast_seconds=900)
        self.assertEqual(accepted["action"], "PAPER_BUY")
        self.assertGreater(accepted["cost"], 99)
        self.assertLessEqual(accepted["cost"], 100)
