import json
import math
import threading
import sqlite3
from unittest.mock import Mock, patch

import numpy as np

from btc15.lead_features import LEAD_NAMES, lead_features
from btc15.lead_learning import (LeadLearner, LeadPredictor, fast_probabilities, fit_fast, policy_probability,
                                prospective_lead_gate, refreshed_offset)
from btc15.lead_store import LeadStore
from btc15.learning_runtime import LearningRuntime
from btc15.model import model_hash, write_json
from btc15.paper import Settings
from tests.test_lead_learning import context, forecast, quote
from tests.test_review import NOW, WorkspaceFiles


def refresh_model():
    n=len(LEAD_NAMES)-1
    return {'kind':'price_refresh_residual_logistic','mean':[0.]*n,'scale':[1.]*n,
            'coefficients':[0.]*n,'intercept':0.,'strength':1.}


class PriceRefreshTests(WorkspaceFiles):
    def test_current_price_can_reduce_high_confidence_in_both_directions(self):
        x=np.zeros((2,len(LEAD_NAMES)))
        x[:,0]=[math.log(.9/.1),math.log(.1/.9)]
        x[:,LEAD_NAMES.index('minutes_remaining')]=4
        x[:,LEAD_NAMES.index('change_since_candle_vol')]=[-1.5,1.5]
        p=fast_probabilities(refresh_model(),x)
        self.assertLess(p[0],.8);self.assertGreater(p[1],.2)
        self.assertAlmostEqual(p[0],1-p[1])
        self.assertEqual(policy_probability(refresh_model(),.9,float(p[0])),p[0])
        self.assertEqual(policy_probability({'kind':'bounded_residual_logistic'},.9,float(p[0])),.9)

    def test_zero_selected_strength_exactly_retains_baseline_and_no_forced_threshold(self):
        x=np.zeros((1,len(LEAD_NAMES)));x[0,0]=math.log(.6/.4)
        x[0,LEAD_NAMES.index('minutes_remaining')]=8
        model=refresh_model();p=fast_probabilities(model,x)[0]
        self.assertAlmostEqual(p,.6)
        x[0,LEAD_NAMES.index('change_since_candle_vol')]=40
        model['strength']=0
        self.assertAlmostEqual(fast_probabilities(model,x)[0],.6)

    def test_price_offset_is_monotone_bounded_and_finite_near_expiry(self):
        x=np.zeros((101,len(LEAD_NAMES)));x[:,0]=2
        x[:,LEAD_NAMES.index('minutes_remaining')]=.001
        x[:,LEAD_NAMES.index('minute_age')]=.99
        x[:,LEAD_NAMES.index('change_since_candle_vol')]=np.linspace(-40,40,101)
        offset=refreshed_offset(x)
        self.assertTrue(np.isfinite(offset).all())
        self.assertTrue(np.all(np.diff(offset)>=0))
        self.assertTrue(np.all(np.abs(offset-x[:,0])<=2.00000001))

    def test_seeding_copies_inputs_without_forging_prospective_predictions_or_quotes(self):
        source=LeadStore(self.temp/'original.sqlite3');destination=LeadStore(self.temp/'refresh.sqlite3')
        self.addCleanup(source.db.close);self.addCleanup(destination.db.close)
        f=forecast();x,mode=lead_features(f,context(),NOW+10)
        source.add_prediction(f,x,mode,NOW+10,'old-trial',.85)
        source.observe_quote(quote(),Settings(),NOW+11.1)
        outcome={'ticker':'test','close_time':NOW+900,'actual_yes':1,'confirmed_at':NOW+930}
        source.import_outcomes([outcome],NOW+930)
        self.assertEqual(destination.seed_inputs(source.db),1)
        destination.import_outcomes([outcome],NOW+930)
        row=destination.examples(NOW+930)[0]
        self.assertEqual(row['origin'],'reconstructed')
        self.assertIsNone(row['shadow_id']);self.assertIsNone(row['shadow_p']);self.assertIsNone(row['quote_at'])
        self.assertEqual(source.examples(NOW+930)[0]['origin'],'live')
        with self.assertRaises(ValueError):destination.seed_inputs(source.db)
        self.assertEqual(prospective_lead_gate([row],{'model_id':'new','created_at':NOW})['prospective_contracts'],0)

    def test_refresh_fit_remains_exploratory_and_uses_later_calibration(self):
        rng=np.random.default_rng(77);rows=[]
        for i in range(100):
            for offset in (5,10,15):
                x=rng.normal(size=len(LEAD_NAMES));x[0]=math.log(.6/.4)
                x[LEAD_NAMES.index('minutes_remaining')]=8
                x[LEAD_NAMES.index('minute_age')]=offset/60
                x[LEAD_NAMES.index('change_since_candle_vol')]=(-2 if i%2 else 2)
                rows.append({'ticker':str(i),'close_time':NOW+i*900,'confirmed_at':NOW+i*900+20,
                    'schema':'btc15-fast-lead-v1','features':json.dumps(x.tolist()),
                    'actual_yes':int(i%2==0),'baseline_p':.6,'feed_mode':'001'})
        model,report=fit_fast(rows,NOW+100*900,minimum_contracts=20,purge_seconds=900,price_refresh=True)
        self.assertIsNotNone(model,report);self.assertFalse(report['release_eligible'])
        self.assertEqual(model['kind'],'price_refresh_residual_logistic')
        self.assertLess(model['latest_fitting_settlement'],model['latest_calibration_settlement'])
        self.assertIn(model['strength'],[0,.25,.5,1])

    def test_separate_experiment_cannot_change_trading_even_if_file_is_named_active(self):
        runtime=LearningRuntime(self.temp,threading.Event());self.addCleanup(runtime.context.close)
        f=forecast(p=.9)
        model={**refresh_model(),'schema':'btc15-fast-lead-v1','feature_names':list(LEAD_NAMES),
               'created_at':NOW-60,'latest_label_confirmation':NOW-70,'supported_feed_modes':['001:000']}
        model['model_id']=model_hash(model)
        for name in ('challenger','active'):
            write_json(self.temp/f'artifacts/lead_refresh/{name}.json',model)
        self.assertIs(runtime.fast_forecast(f,NOW+10,60000),f)

    def test_timed_out_refresh_trial_cannot_publish_even_with_all_checks_passing(self):
        feedback=self.temp/'data/feedback.sqlite3';feedback.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(feedback)
        try:
            db.execute('CREATE TABLE outcomes(ticker,close_time,actual_yes,confirmed_at)')
        finally:
            db.close()
        model={'model_id':'old-trial','created_at':NOW-15*86400,'report':{'release_eligible':True}}
        directory=self.temp/'artifacts/lead_refresh'
        write_json(directory/'challenger.json',model)
        gate={'promote':True,'paired_first_signal_contracts':100,'complete_market_days':7,
              'early_cheap_contracts':100,'early_cheap_days':7}
        stop=Mock();stop.is_set.side_effect=[False,True]
        with patch('btc15.lead_learning.time.time',return_value=NOW), \
             patch.object(LeadPredictor,'load',side_effect=lambda name,now:model if name=='challenger' else None), \
             patch('btc15.lead_learning.prospective_lead_gate',return_value=gate):
            LeadLearner(self.temp,stop,price_refresh=True).run()
        self.assertFalse((directory/'active.json').exists())
        self.assertTrue((directory/'rejected-old-trial.json').exists())
