import csv
import json
import sqlite3

from btc15.forecast_validation import analyze, refresh
from btc15.paper import Settings
from tests.test_review import WorkspaceFiles, NOW


def prediction(ticker="x", minute=15, p=.7, model="m", **changes):
    cutoff = NOW + (15-minute)*60
    return {"ticker": ticker, "cutoff": cutoff, "created_at": cutoff+3,
            "close_time": NOW+900, "chosen_p": p, "model_id": model, **changes}


def outcome(ticker="x", actual=1):
    return {"ticker": ticker, "close_time": NOW+900, "confirmed_at": NOW+910, "actual_yes": actual}


def quote(ticker="x", offset=5, ask=.6, bid=.59, **changes):
    return {"ticker": ticker, "quote_at": NOW+offset, "received_at": NOW+offset+1,
            "yes_bid": bid, "yes_ask": ask, "no_bid": 1-ask, "no_ask": 1-bid,
            "fee": .02, "slippage": .01, **changes}


def run_analysis(predictions, outcomes=None, orders=(), quotes=(), cfg=None, now=NOW+2000):
    return analyze(predictions, [outcome()] if outcomes is None else outcomes,
                   orders, quotes, cfg or Settings(), now)


class ForecastValidationTests(WorkspaceFiles):
    def test_wrong_trajectory_is_counted_even_if_last_minute_recovers(self):
        forecasts = [prediction(minute=m, p=.7 if m>1 else .3) for m in range(15, 0, -1)]
        report, rows, markets, _ = run_analysis(forecasts, [outcome(actual=0)])
        self.assertEqual(len(rows), 15)
        self.assertEqual(report["all_available_trajectories"]["majority_wrong"], 1)
        self.assertEqual(report["complete_trajectories"]["markets"], 1)
        self.assertEqual(markets[0]["wrong_minutes"], 14)
        self.assertEqual(markets[0]["last_correct"], 1)

    def test_partial_coverage_and_ties_are_explicit(self):
        forecasts = [prediction(minute=15, p=.6), prediction(minute=14, p=.4), prediction(minute=13, p=.5)]
        report, _, markets, _ = run_analysis(forecasts)
        self.assertEqual(report["complete_trajectories"]["markets"], 0)
        self.assertIsNone(markets[0]["majority_correct"])
        self.assertEqual(markets[0]["neutral_minutes"], 1)
        self.assertEqual(len(markets[0]["missing_minutes_remaining"]), 12)
        self.assertEqual(report["all_available_trajectories"]["majority_calls"], 0)

    def test_calibration_counts_first_call_per_market_per_bin_and_separates_models(self):
        forecasts = [prediction(minute=15, p=.72), prediction(minute=14, p=.79),
                     prediction(minute=13, p=.71, model="new")]
        report, _, _, _ = run_analysis(forecasts)
        band = report["confidence_bands"][2]
        self.assertEqual(band["markets"], 1)
        self.assertEqual(band["mean_confidence"], .72)
        self.assertEqual(report["by_model"]["new"]["confidence_bands"][2]["mean_confidence"], .71)
        self.assertEqual(report["by_minutes_remaining"]["15"]["markets"], 1)

    def test_seventy_percent_winners_and_losers_both_enter_counterfactual(self):
        forecasts = [prediction(ticker=t, p=.72) for t in ("win", "loss")]
        outcomes = [outcome("win", 1), outcome("loss", 0)]
        quotes = [quote(ticker=t) for t in ("win", "loss")]
        report, _, _, entries = run_analysis(forecasts, outcomes, quotes=quotes)
        lower = report["lower_confidence_no_prior_paper_order"]
        self.assertEqual(lower["winning_calls"], 1)
        self.assertEqual(lower["losing_calls"], 1)
        self.assertAlmostEqual(lower["mean_quote_based_settlement_net_per_contract"], -.13)
        self.assertEqual(len(entries), 2)
        self.assertEqual(report["policy_experiments"]["80%"]["selected_markets"], 0)

    def test_correct_seventy_call_with_expensive_ask_is_not_eligible(self):
        report, rows, _, entries = run_analysis([prediction(p=.7)], quotes=[quote(ask=.78, bid=.77)])
        self.assertEqual(rows[0]["correct"], 1)
        self.assertEqual(rows[0]["quote_status"], "net_edge_too_small")
        self.assertEqual(entries, [])
        self.assertEqual(report["confidence_bands"][2]["wins"], 1)

    def test_pre_forecast_stale_delayed_and_cross_contract_quotes_never_pair(self):
        bad = [quote(offset=2), quote(offset=4, received_at=NOW+14),
               quote(offset=15), quote(ticker="other")]
        report, rows, _, entries = run_analysis([prediction()], quotes=bad)
        self.assertEqual(rows[0]["quote_status"], "missing_causal_quote")
        self.assertEqual(entries, [])
        self.assertEqual(report["quote_coverage"], {"missing_causal_quote": 1})

    def test_input_deadline_and_spread_apply_without_looking_at_outcome(self):
        forecast = prediction(created_at=NOW+18)
        report, rows, _, entries = run_analysis([forecast], quotes=[quote(offset=21)])
        self.assertEqual(rows[0]["quote_status"], "outside_entry_window")
        self.assertFalse(entries)
        _, rows, _, entries = run_analysis([prediction()], quotes=[quote(bid=.5)])
        self.assertEqual(rows[0]["quote_status"], "spread_too_wide")
        self.assertFalse(entries)

    def test_prices_use_later_executable_bid_and_round_trip_costs(self):
        quotes = [quote(), quote(offset=36, ask=.65, bid=.64), quote(offset=66, ask=.66, bid=.65),
                  quote(offset=35, ask=.9, bid=.89, received_at=NOW+50)]
        report, rows, _, _ = run_analysis([prediction()], quotes=quotes)
        row = rows[0]
        self.assertAlmostEqual(row["bid_change_30s"], .04)
        self.assertAlmostEqual(row["round_trip_net_30s"], -.02)
        self.assertAlmostEqual(row["round_trip_net_60s"], -.01)
        self.assertEqual(report["policy_experiments"]["70%"]["price_followup_30s"]["markets"], 1)

    def test_entry_selection_does_not_depend_on_labels_or_later_paper_orders(self):
        predictions = [prediction(p=.71), prediction(minute=14, p=.9)]
        quotes = [quote(), quote(offset=65, ask=.6)]
        later_order = [{"ticker": "x", "opened_at": NOW+70}]
        a, _, _, entries_a = run_analysis(predictions, [outcome(actual=1)], orders=later_order, quotes=quotes)
        b, _, _, entries_b = run_analysis(predictions, [outcome(actual=0)], orders=later_order, quotes=quotes)
        self.assertEqual([(r["policy"], r["cutoff"]) for r in entries_a], [(r["policy"], r["cutoff"]) for r in entries_b])
        self.assertEqual(a["lower_confidence_no_prior_paper_order"]["selected_markets"], 1)
        self.assertEqual(b["lower_confidence_no_prior_paper_order"]["selected_markets"], 1)
        self.assertTrue(entries_a[0]["paper_order_eventually_recorded"])
        self.assertFalse(entries_a[0]["paper_order_already_open"])

    def test_pending_labels_remain_pending_and_late_forecasts_are_excluded(self):
        forecasts = [prediction(), prediction(minute=14, created_at=NOW+900)]
        report, rows, markets, entries = run_analysis(forecasts, quotes=[quote()], now=NOW+100)
        self.assertEqual(report["pending_forecasts"], 1)
        self.assertEqual(report["labeled_forecasts"], 0)
        self.assertEqual(report["rejected"]["invalid_or_late_forecast"], 1)
        self.assertIsNone(rows[0]["actual_yes"])
        self.assertNotIn("quote_based_settlement_net", entries[0])
        self.assertFalse(markets)

    def test_reporting_is_read_only_and_exports_every_forecast(self):
        data = self.temp / "data"
        data.mkdir()
        path = data / "feedback.sqlite3"
        db = sqlite3.connect(path)
        try:
            db.executescript("CREATE TABLE predictions(ticker,cutoff,created_at,close_time,chosen_p,model_id);"
                             "CREATE TABLE outcomes(ticker,close_time,actual_yes,confirmed_at);")
            f, o = prediction(), outcome()
            db.execute("INSERT INTO predictions VALUES (:ticker,:cutoff,:created_at,:close_time,:chosen_p,:model_id)", f)
            db.execute("INSERT INTO outcomes VALUES (:ticker,:close_time,:actual_yes,:confirmed_at)", o)
            db.commit()
        finally:
            db.close()
        before = path.read_bytes()
        report = refresh(self.temp, Settings(), NOW+2000)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(report["labeled_forecasts"], 1)
        directory = self.temp / "data/reports/forecast-validation/latest"
        with (directory / "forecast_rows.csv").open(newline="", encoding="utf-8") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 1)
        self.assertEqual(json.loads((directory / "report.json").read_text())["schema"], report["schema"])
        self.assertIn("Every minute counts", (directory / "report.html").read_text(encoding="utf-8"))
