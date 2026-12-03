from dataclasses import replace
import json
import queue
import threading
from unittest.mock import Mock, patch

from btc15.dashboard import ReviewWorker
from btc15.fees import GOLD, fee_total, sized_order
from btc15.market_model import NAMES, predict as market_predict
from btc15.learning_runtime import LearningRuntime
from btc15.market_model import features as market_features
from btc15.minute_training import train_minute_model
from btc15.notifications import signal_alert
from btc15.paper import Book, PaperLedger, Settings
from btc15.profitability import entry_opportunities, policy_entries, stop_replay
from btc15.profitability_lab import TrialStore, eligible
from tests.test_notifications import fixture
from tests.test_review import NOW, WorkspaceFiles


def quote(at, bid=.7, ask=.71):
    return {"ticker": "x", "quote_at": at, "received_at": at,
            "yes_bid": bid, "yes_ask": ask, "no_bid": 1-ask, "no_ask": 1-bid,
            "fee": .02, "slippage": .01}


class ProfitabilityTests(WorkspaceFiles):
    def cfg(self, **changes):
        return replace(Settings(forecast_schedule="every_minute", paper_entry_policy="value",
                                max_entry_ask=.9, max_spend_per_trade=10), **changes)

    def test_gold_fees_match_published_examples_round_once_per_order_and_cap(self):
        self.assertEqual(fee_total(.90,100,GOLD),1.45)
        self.assertEqual(fee_total(.90,100,"robinhood_standard_2026"),1.90)
        self.assertEqual(fee_total(.50,100,GOLD),2.00)
        self.assertEqual(fee_total(.90,1,GOLD),.02)
        quantity,cost = sized_order(.90,10,GOLD)
        self.assertEqual(quantity,10)
        self.assertEqual(cost,9.15)
        self.assertGreater(.9*(quantity+1)+fee_total(.9,quantity+1,GOLD),10)
        for bad in (float('nan'),0,1,-.1):
            with self.assertRaises(ValueError):fee_total(bad,1,GOLD)

    def test_market_model_zero_strength_preserves_market_probability_without_forcing_eighty(self):
        import math
        import numpy as np
        n=len(NAMES)
        model={"mean":[0.]*n,"scale":[1.]*n,"coefficients":[10.]*n,"intercept":20.,"strength":0.}
        result=market_predict(model,np.ones(n),[math.log(.65/.35)])[0]
        self.assertAlmostEqual(result,.65)

    def test_research_mode_preserves_account_and_blocks_buy_alerts(self):
        cfg = self.cfg(paper_entries_enabled=False, trade_alerts_enabled=False)
        ledger = PaperLedger(self.temp/"paper.sqlite3", cfg)
        self.addCleanup(ledger.db.close)
        before = ledger.status(NOW)
        result = ledger.consider("x", NOW+900, .95, Book(.7,.71,.29,.3,1000,1000,NOW),
                                 "frozen", NOW, forecast_seconds=900)
        self.assertEqual(result["action"], "SKIP")
        self.assertIn("Research mode", result["reason"])
        self.assertEqual(ledger.status(NOW), before)
        market, settings, decision = fixture()
        self.assertIsNone(signal_alert(decision, market, replace(settings, trade_alerts_enabled=False), NOW+1))

    def test_candidate_training_cannot_replace_active_model_or_archive(self):
        active = self.temp/"minute_model.json"
        active.write_text('{"model_id":"existing"}')
        dataset = Mock(y=[0,1], tickers=["a","b"])
        with patch("btc15.minute_training.minute_dataset", return_value=dataset), \
                patch("btc15.minute_training.train", return_value={"model_id":"candidate"}), \
                patch("btc15.minute_training.refit_for_deployment", return_value={"model_id":"candidate"}):
            train_minute_model([], {}, self.temp, publish=False)
        self.assertEqual(json.loads(active.read_text()), {"model_id":"existing"})
        self.assertTrue((self.temp/"candidates/candidate.json").exists())
        self.assertFalse((self.temp/"previous").exists())

    def test_background_candidate_result_preserves_model_and_pending_drafts(self):
        worker = ReviewWorker(self.cfg(), queue.Queue(), queue.Queue(), threading.Event(), threading.Event(), Mock())
        frozen = {"model_id":"frozen"}
        worker.model, worker.store = frozen, Mock()
        worker.refresh_results.put((True, {"candidate_only":True, "model":{"model_id":"new"}}))
        worker.accept_refresh()
        self.assertIs(worker.model, frozen)
        worker.store.cancel_ready.assert_not_called()

    def test_research_runtime_never_consumes_automatically_promoted_auxiliary_weights(self):
        runtime = LearningRuntime.__new__(LearningRuntime)
        runtime.research_only = True
        runtime.context, runtime.predictor, runtime.lead_predictor = Mock(), Mock(), Mock()
        runtime.context.snapshot.return_value = {"test":"observed"}
        observed, result = runtime.snapshot(NOW, 60000, .7, 5, 0)
        self.assertEqual(result["p_yes"], .7)
        runtime.predictor.predict.assert_not_called()
        forecast = {"p_yes":.7}
        self.assertIs(runtime.fast_forecast(forecast,NOW,60000), forecast)
        runtime.lead_predictor.load.assert_not_called()

    def test_value_policy_enforces_daily_loss_budget_and_open_position_cap(self):
        for changes, expected in (({"daily_loss_limit":5}, "daily loss"), ({"max_open_positions":1}, "open-position")):
            cfg = self.cfg(**changes)
            ledger = PaperLedger(self.temp/(expected+".sqlite3"), cfg)
            self.addCleanup(ledger.db.close)
            book = Book(.7,.71,.29,.3,1000,1000,NOW)
            if "max_open_positions" in changes:
                self.assertEqual(ledger.consider("first", NOW+900,.95,book,"m",NOW,forecast_seconds=900)["action"],"PAPER_BUY")
            result = ledger.consider("next",NOW+900,.95,book,"m",NOW,forecast_seconds=900)
            self.assertEqual(result["action"],"SKIP")
            self.assertIn(expected,result["reason"])

    def test_entry_replay_requires_quote_received_inside_causal_entry_window(self):
        f = {"ticker":"x", "forecast_cutoff":NOW, "forecast_created_at":NOW+3,
             "close_time":NOW+900, "p_yes":.9,"model_id":"m"}
        y = [{"ticker":"x","actual_yes":1,"close_time":NOW+900,"confirmed_at":NOW+901}]
        cfg = self.cfg()
        for bad in (quote(NOW+2),quote(NOW+20),quote(NOW+30)):
            self.assertFalse(entry_opportunities([f],y,[bad],cfg,NOW+902))
        rows = entry_opportunities([f],y,[quote(NOW+4)],cfg,NOW+902)
        self.assertEqual(len(policy_entries(rows,cfg,15,.03)),1)
        self.assertFalse(entry_opportunities([f],y,[quote(NOW+4)],cfg,NOW+900))

    def test_stop_executes_at_later_observed_bid_and_can_lose_more_than_threshold(self):
        order = {"ticker":"x","side":"yes","opened_at":NOW,"close_time":NOW+60,
                 "cost":100000,"quantity":10,"payout":0}
        quotes = [quote(NOW+1,.79,.8),quote(NOW+6,.78,.79),quote(NOW+11,.4,.41)]
        result = stop_replay(order,quotes,self.cfg(),.2)
        self.assertTrue(result["filled"])
        self.assertEqual(result["exit_at"],NOW+11)
        self.assertAlmostEqual(result["stop_pnl"],-6.3)
        self.assertFalse(result["coverage_complete"])
        self.assertFalse(stop_replay(order,quotes[:2]+[quote(NOW+61,.9,.91)],self.cfg(),.2)["filled"])

    def test_trial_uses_later_quote_rechecks_signal_and_never_backfills(self):
        store = TrialStore(self.temp/"trials.sqlite3")
        self.addCleanup(store.db.close)
        cfg = self.cfg()
        row = {**quote(NOW),"created_at":NOW,"cutoff":NOW,"close_time":NOW+300}
        self.assertTrue(eligible(row,.9,5,cfg))
        store.intent("t","index_flow_5",row,.9,"m",NOW,cfg)
        store.process_pending({"x":[quote(NOW+4)]},NOW+4,cfg)
        self.assertEqual(store.db.execute("select state from trial_entries").fetchone()[0],"pending")
        changed = {**quote(NOW+6),"created_at":NOW+5,"cutoff":NOW,"close_time":NOW+300}
        store.process_pending({"x":[quote(NOW+6)]},NOW+6,cfg,{("index_flow","x"):(.7,changed)})
        self.assertEqual(store.db.execute("select state from trial_entries").fetchone()[0],"invalidated")
        store.intent("t","baseline_5",row,.9,"m",NOW,cfg)
        store.process_pending({"x":[quote(NOW+6)]},NOW+21,cfg)
        self.assertEqual(store.db.execute("select state from trial_entries where policy='baseline_5'").fetchone()[0],"expired")

    def test_trial_whole_contract_fill_and_official_settlement_are_idempotent(self):
        store = TrialStore(self.temp/"trials.sqlite3")
        self.addCleanup(store.db.close)
        cfg = self.cfg()
        row = {**quote(NOW),"created_at":NOW,"cutoff":NOW,"close_time":NOW+300}
        store.intent("t","baseline_5",row,.9,"m",NOW,cfg)
        store.intent("t","baseline_5",row,.9,"m",NOW,cfg)
        store.process_pending({"x":[quote(NOW+6)]},NOW+6,cfg)
        entry = store.db.execute("select * from trial_entries").fetchone()
        self.assertEqual(entry["state"],"open")
        self.assertLessEqual(entry["cost"],10)
        outcome = {"ticker":"x","actual_yes":1,"close_time":NOW+300,"confirmed_at":NOW+301}
        store.settle([outcome],{},NOW+300,cfg)
        self.assertEqual(store.db.execute("select state from trial_entries").fetchone()[0],"open")
        store.settle([outcome],{},NOW+301,cfg)
        before = store.summary("t")
        store.settle([outcome],{},NOW+302,cfg)
        self.assertEqual(store.summary("t"),before)
        self.assertEqual(before["baseline_5"]["settled"],1)
        self.assertFalse(before["baseline_5"]["eligible_for_manual_review"])

    def test_trial_saves_below_threshold_predictions_once_and_waits_for_official_labels(self):
        store = TrialStore(self.temp/"predictions.sqlite3")
        self.addCleanup(store.db.close)
        row = {**quote(NOW),"created_at":NOW,"cutoff":NOW,"close_time":NOW+300,"slot":NOW}
        self.assertTrue(store.forecast("t","baseline","frozen",row,.75,NOW))
        self.assertFalse(store.forecast("t","baseline","changed",row,.99,NOW))
        self.assertEqual(store.prediction_summary("t"),{})
        outcome = {"ticker":"x","close_time":NOW+300,"actual_yes":1,"confirmed_at":NOW+301}
        store.settle([outcome],{},NOW+301,self.cfg())
        result = store.prediction_summary("t")["baseline"]
        self.assertEqual(result["first_80"]["markets"],0)
        self.assertEqual(result["confidence_bands"]["70_to_80"]["accuracy"],1)
        self.assertAlmostEqual(result["equal_market_brier"],.0625)
        benchmark = store.prediction_summary("t")["market_midpoint"]
        self.assertEqual(benchmark["markets"],result["markets"])
        self.assertEqual(benchmark["labeled_signal_window_forecasts"],result["labeled_signal_window_forecasts"])
        self.assertAlmostEqual(benchmark["equal_market_brier"],(.705-1)**2)
        self.assertFalse(store.forecast("t","baseline","frozen",{**row,"slot":NOW+1},.8,NOW-1))
