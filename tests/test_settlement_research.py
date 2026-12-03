from dataclasses import replace
import math
from unittest.mock import Mock, patch

import numpy as np

from btc15.features import FEATURE_NAMES
from btc15.paper import Settings
from btc15.profitability_lab import TrialStore
from btc15.retraining_policy import progress, record_training, read_progress
from btc15.settlement_research import average_moments, baseline_probabilities, apply_calibration, fit_beta
from btc15.cli import watch_cycle
from tests.test_research import reference_market
from tests.test_review import NOW, WorkspaceFiles
from tests import test_stream


class SettlementResearchTests(WorkspaceFiles):
    def test_average_variance_matches_integrated_brownian_formula_in_seconds(self):
        mean, variance = average_moments(100,2,900)
        self.assertEqual(mean,100)
        self.assertAlmostEqual(variance,4*(900-40))
        self.assertEqual(average_moments(100,2,60),(100,80))
        self.assertEqual(average_moments(100,2,120,drift_per_second=1),(190,320))

    def test_partial_window_requires_causal_integral_and_variance_shrinks_cubically(self):
        with self.assertRaises(ValueError):average_moments(100,2,30)
        self.assertEqual(average_moments(100,2,30,observed_integral=3000),(100,10))
        self.assertEqual(average_moments(100,2,0,observed_integral=6060),(101,0))
        with self.assertRaises(ValueError):average_moments(100,2,-1)
        with self.assertRaises(ValueError):average_moments(100,float('nan'),30,observed_integral=3000)

    def test_gaussian_baseline_treats_at_target_as_half_and_rejects_unknown_partial_window(self):
        X=np.zeros((2,len(FEATURE_NAMES)))
        X[:,FEATURE_NAMES.index('volatility_59_bps')]=10
        X[:,-1]=[1,15]
        np.testing.assert_allclose(baseline_probabilities(X),[.5,.5])
        X[0,-1]=.5
        with self.assertRaises(ValueError):baseline_probabilities(X)

    def test_beta_map_can_preserve_identity_and_does_not_force_high_confidence(self):
        p=np.array([.1,.4,.6,.9])
        params={"1":[1,1,0]}
        np.testing.assert_allclose(apply_calibration(p,np.ones(4,dtype=int),params),p)
        self.assertEqual(fit_beta([.9]*20,[1]*20),[1.,1.,0.])

    def test_retraining_counts_distinct_finalized_markets_not_repeated_rows(self):
        markets=[reference_market(NOW+i*900) for i in range(1,501)]
        self.assertFalse(progress(markets[:499]*15,NOW,NOW+501*900)['training_due'])
        status=progress(markets*15,NOW,NOW+501*900)
        self.assertTrue(status['training_due'])
        self.assertEqual(status['new_settled_markets'],500)
        record_training(self.temp/'progress.json',status,{'model_id':'candidate','latest_data_end':NOW+499*900},NOW+501*900)
        again=progress(markets,NOW,NOW+501*900,previous=read_progress(self.temp/'progress.json'))
        self.assertEqual(again['new_settled_markets'],0)

    def test_retraining_excludes_future_provisional_and_unresolved_labels(self):
        a=reference_market(NOW+900)
        values=[a,{**reference_market(NOW+1800),'is_provisional':True},
                {**reference_market(NOW+2700),'result':''},reference_market(NOW+4500)]
        self.assertEqual(progress(values,NOW,NOW+3600)['new_settled_markets'],1)

    def test_fixed_window_review_is_once_only_and_excludes_future_cohorts(self):
        store=TrialStore(self.temp/'trial.sqlite3');self.addCleanup(store.db.close)
        reg={'trial_id':'t','primary_policy':'baseline_5','evaluation_end':NOW+600}
        self.assertEqual(store.fixed_review(reg,NOW)['state'],'collecting_fixed_window')
        first=store.fixed_review(reg,NOW+601)
        self.assertFalse(first['eligible_for_manual_review'])
        store.db.execute("INSERT INTO trial_entries(trial,policy,ticker,close_time,state,quantity,cost,pnl) VALUES('t','baseline_5','future',?,'settled',10,7,3)",(NOW+900,));store.db.commit()
        self.assertEqual(store.fixed_review(reg,NOW+1000),first)
        self.assertEqual(store.summary('t','baseline_5',NOW+600),{})

    def test_frozen_research_can_continue_past_model_age_without_weakening_trade_guard(self):
        ledger,model,market,clock,client=test_stream.MinuteUpdateTests.fixtures(self)
        model['latest_data_end']=NOW-8*86400
        for entry,alerts in ((True,True),(False,True),(True,False)):
            cfg=Settings(forecast_schedule='every_minute',paper_entries_enabled=entry,trade_alerts_enabled=alerts)
            with patch('btc15.stream.time.time',return_value=NOW),self.assertRaisesRegex(ValueError,'stale'):
                watch_cycle(model,cfg,ledger,client)
        cfg=Settings(forecast_schedule='every_minute',paper_entries_enabled=False,trade_alerts_enabled=False)
        callback=Mock()
        with patch('btc15.stream.time.time',return_value=NOW),patch('btc15.stream.predict',return_value=.95):
            watch_cycle(model,cfg,ledger,client,on_decision=callback)
        self.assertTrue(callback.call_args.args[0]['model_stale_research_only'])
        self.assertEqual(ledger.status(NOW)['open_positions'],0)
        client.book.assert_not_called()

    def test_review_waits_for_labels_even_when_no_trade_was_entered(self):
        store=TrialStore(self.temp/'trial.sqlite3');self.addCleanup(store.db.close)
        reg={'trial_id':'t','primary_policy':'baseline_5','evaluation_end':NOW+600}
        store.db.execute("INSERT INTO trial_forecasts(trial,model,ticker,slot,close_time,p_yes) VALUES('t','baseline','missed',1,?,.7)",(NOW+600,))
        store.db.commit()
        waiting=store.fixed_review(reg,NOW+601)
        self.assertEqual(waiting['state'],'waiting_for_official_outcomes')
        self.assertEqual(waiting['unlabeled_forecast_markets'],1)
        store.db.execute("INSERT INTO trial_outcomes VALUES('missed',?,1,?)",(NOW+600,NOW+602));store.db.commit()
        self.assertEqual(store.fixed_review(reg,NOW+603)['state'],'review_frozen')
