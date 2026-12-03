import json
import threading
from unittest.mock import Mock
from unittest.mock import patch

import numpy as np

from btc15.context import AUX_NAMES,AUX_SCHEMA
from btc15.features import FEATURE_NAMES,SCHEMA
from btc15.lead_features import LEAD_NAMES,early_policy,lead_features
from btc15.lead_learning import LeadPredictor,contract_weights,fast_probabilities,fit_fast,prospective_lead_gate
from btc15.lead_store import LeadStore
from btc15.model import model_hash,write_json
from btc15.paper import Settings
from btc15.learning_runtime import LearningRuntime
from tests.test_review import WorkspaceFiles,NOW


def forecast(now=NOW,p=.6):
    x=np.zeros(len(FEATURE_NAMES));x[FEATURE_NAMES.index('volatility_59_bps')]=10
    return {'ticker':'test','model_id':'base','forecast_cutoff':now,'forecast_created_at':now+1,
            'close_time':now+900,'p_yes':p,'feature_schema':SCHEMA,'feature_snapshot':x.tolist()}


def context(now=NOW+10):
    a=dict.fromkeys(AUX_NAMES,0.);a.update(micro_available=1.,micro_distance_bps=5.,coverage_60s=1.,fresh_venue_count=3.)
    return {'schema':AUX_SCHEMA,'as_of':now,'micro_observed_at':now-.1,'micro_available_at':now-.05,
            'values':[a[k] for k in AUX_NAMES]}


def quote(at=NOW+11,**changes):
    return {'ticker':'test','quote_at':at,'received_at':at+.1,'yes_bid':.64,'yes_ask':.65,
            'no_bid':.34,'no_ask':.36,'source':'Robinhood public quote feed',**changes}


class FastFeatureTests(WorkspaceFiles):
    def test_features_use_no_contract_quote_and_change_with_current_price(self):
        f,c=forecast(),context();x,mode=lead_features(f,c,NOW+10)
        self.assertEqual(len(x),len(LEAD_NAMES));self.assertEqual(mode,'001:000')
        c['robinhood_ask']=.99
        np.testing.assert_array_equal(x,lead_features(f,c,NOW+10)[0])
        c['values'][AUX_NAMES.index('micro_distance_bps')]=10.
        self.assertNotEqual(x[3],lead_features(f,c,NOW+10)[0][3])

    def test_late_future_or_incomplete_inputs_cannot_make_a_fast_prediction(self):
        f=forecast()
        for c,now in ((context(NOW+11),NOW+10),(context(NOW+10),NOW+60)):
            with self.assertRaises(ValueError): lead_features(f,c,now)
        c=context();c['micro_available_at']=NOW+11
        with self.assertRaises(ValueError):lead_features(f,c,NOW+10)
        c=context();c['values'][AUX_NAMES.index('coverage_60s')]=0
        with self.assertRaises(ValueError):lead_features(f,c,NOW+10)

    def test_policy_keeps_incumbent_high_confidence_and_never_forces_80_percent(self):
        self.assertEqual(early_policy(.85,.4),.85)
        self.assertEqual(early_policy(.15,.9),.15)
        self.assertEqual(early_policy(.6,.73),.73)
        self.assertEqual(early_policy(.6,None),.6)


class FastStoreTests(WorkspaceFiles):
    def store(self):
        store=LeadStore(self.temp/'lead.sqlite3');self.addCleanup(store.db.close);return store

    def test_same_five_second_slot_deduplicates_and_outcomes_are_verified(self):
        s=self.store();f=forecast();x,mode=lead_features(f,context(),NOW+10)
        s.add_prediction(f,x,mode,NOW+10,'candidate',.85)
        s.add_prediction(f,x,mode,NOW+11,'candidate',.9)
        self.assertEqual(s.counts()['snapshots'],1)
        s.import_outcomes([{'ticker':'test','close_time':NOW+900,'actual_yes':1,'confirmed_at':NOW+930}],NOW+930)
        self.assertEqual(len(s.examples(NOW+930)),1)
        with self.assertRaises(ValueError):
            s.import_outcomes([{'ticker':'test','close_time':NOW+900,'actual_yes':0,'confirmed_at':NOW+931}],NOW+931)

    def test_old_cached_pre_prediction_and_wrong_market_quotes_cannot_manufacture_a_lead(self):
        s=self.store();f=forecast();x,mode=lead_features(f,context(),NOW+10)
        s.add_prediction(f,x,mode,NOW+10,'candidate',.85)
        for q,now in ((quote(NOW+9),NOW+10),(quote(NOW+11,ticker='other'),NOW+11.1),
                      (quote(NOW+11,source='Robinhood last known snapshot'),NOW+11.1),
                      (quote(NOW+11),NOW+21),(quote(NOW+12),NOW+11)):
            s.observe_quote(q,Settings(),now)
        self.assertEqual(s.db.execute('SELECT count(*) FROM quote_pairs').fetchone()[0],0)
        s.observe_quote(quote(),Settings(),NOW+11.1)
        self.assertEqual(s.db.execute('SELECT count(*) FROM quote_pairs').fetchone()[0],1)
        s.observe_quote(quote(NOW+12,yes_ask=.70),Settings(),NOW+12.1)
        self.assertEqual(s.db.execute('SELECT yes_ask FROM quote_pairs').fetchone()[0],.65)

    def test_unobserved_80_percent_crossing_stays_missing_then_records_real_crossing(self):
        s=self.store();f=forecast();x,mode=lead_features(f,context(),NOW+10)
        s.add_prediction(f,x,mode,NOW+10,'candidate',.85)
        s.observe_quote(quote(),Settings(),NOW+11.1)
        self.assertIsNone(s.crossing_report()['mean_observed_seconds_ahead'])
        s.observe_quote(quote(NOW+40,yes_bid=.79,yes_ask=.80),Settings(),NOW+40.1)
        self.assertEqual(s.crossing_report()['mean_observed_seconds_ahead'],30)


def gate_rows(count=100):
    rows=[]
    for contract in range(count):
        start=NOW+(contract%7)*86400+(contract//7)*900
        actual=int(contract%10!=0)
        for offset in range(5,900,5):
            created=start+offset;baseline=.85 if offset>=780 else .6
            candidate=.85 if offset>=720 else .6
            ask=.65 if offset<780 else .85
            rows.append({'ticker':str(contract),'created_at':created,'baseline_created_at':int(created)//60*60+1,
                'close_time':start+900,'confirmed_at':start+930,'actual_yes':actual,'baseline_p':baseline,'shadow_p':candidate,
                'shadow_id':'candidate','origin':'live','quote_at':created+.1,'received_at':created+.2,
                'yes_ask':ask,'no_ask':1-ask+.01,'fee':.02,'slippage':.01})
    return rows


class FastGateTests(WorkspaceFiles):
    def model(self): return {'model_id':'candidate','created_at':NOW-60,'report':{'eligible_contracts':500,'release_eligible':True}}

    def test_promote_requires_all_accuracy_calibration_timing_and_price_checks(self):
        gate=prospective_lead_gate(gate_rows(),self.model())
        self.assertTrue(gate['promote'],gate)
        self.assertEqual(gate['early_cheap_contracts'],100)
        self.assertEqual(gate['paired_first_signal_contracts'],100)
        self.assertGreater(gate['mean_seconds_earlier'],15)

    def test_better_prices_cannot_compensate_for_lost_accuracy(self):
        rows=gate_rows()
        for r in rows:
            if 0< int(r['ticker'])<10 and r['created_at']<r['close_time']-120 and r['shadow_p']>=.8:
                r['shadow_p']=.15
        gate=prospective_lead_gate(rows,self.model())
        self.assertFalse(gate['promote'])
        self.assertFalse(gate['checks']['no_measured_accuracy_sacrifice'])

    def test_extra_bad_entries_cannot_hide_behind_unchanged_paired_accuracy(self):
        rows=gate_rows(count=101)
        for r in rows:
            if r['ticker']=='100':r['baseline_p']=.6
        gate=prospective_lead_gate(rows,self.model())
        self.assertFalse(gate['promote'])
        self.assertFalse(gate['checks']['selected_signal_accuracy_preserved'])

    def test_lower_confidence_direction_errors_are_also_checked(self):
        rows=gate_rows()
        for r in rows:
            if r['ticker']=='1' and r['created_at']<r['close_time']-300:r['shadow_p']=.4
        gate=prospective_lead_gate(rows,self.model())
        self.assertTrue(gate['checks']['no_measured_accuracy_sacrifice'])
        self.assertFalse(gate['checks']['all_forecast_accuracy_preserved'])

    def test_reconstructed_data_and_small_training_sets_can_never_release(self):
        rows=gate_rows()
        for r in rows:r['origin']='reconstructed'
        gate=prospective_lead_gate(rows,self.model());self.assertFalse(gate['promote'])
        self.assertEqual(gate['prospective_contracts'],0)
        small={**self.model(),'report':{'eligible_contracts':24}}
        self.assertFalse(prospective_lead_gate(gate_rows(),small)['promote'])

    def test_incomplete_market_cannot_cherry_pick_away_losing_signals(self):
        rows=[r for r in gate_rows() if not (r['ticker']=='0' and r['close_time']-300<r['created_at']<r['close_time']-180)]
        gate=prospective_lead_gate(rows,self.model())
        self.assertFalse(gate['promote']);self.assertEqual(gate['incomplete_markets_excluded'],1)

    def test_hundreds_of_repeated_rows_do_not_become_hundreds_of_markets(self):
        rows=gate_rows(count=1)
        self.assertEqual(prospective_lead_gate(rows,self.model())['prospective_contracts'],1)
        self.assertFalse(prospective_lead_gate(rows,self.model())['promote'])

    def test_exploratory_file_with_promotion_boolean_cannot_become_active(self):
        model={'schema':'btc15-fast-lead-v1','feature_names':list(LEAD_NAMES),'created_at':NOW-20,
               'latest_label_confirmation':NOW-30,'report':{'eligible_contracts':24},
               'prospective_validation':{'promote':True}}
        model['model_id']=model_hash(model);write_json(self.temp/'active.json',model)
        self.assertIsNone(LeadPredictor(self.temp).load('active',NOW))

    def test_training_minimum_and_equal_contract_weights(self):
        _,report=fit_fast([],NOW)
        self.assertEqual(report['state'],'collecting')
        rows=[{'ticker':'A'},{'ticker':'A'},{'ticker':'B'}]
        weights=contract_weights(rows,np.arange(3))
        self.assertAlmostEqual(weights[:2].sum(),weights[2])

    def test_residual_is_bounded_and_zero_strength_preserves_baseline(self):
        model={'kind':'bounded_residual_logistic','mean':[0.]*(len(LEAD_NAMES)-1),
               'scale':[1.]*(len(LEAD_NAMES)-1),'coefficients':[100.]*(len(LEAD_NAMES)-1),'intercept':0.,'strength':1.}
        x=np.ones((1,len(LEAD_NAMES)));x[0,0]=np.log(.6/.4)
        p=fast_probabilities(model,x)[0]
        self.assertAlmostEqual(p,1/(1+np.exp(-(x[0,0]+.75))))
        model['strength']=0
        self.assertAlmostEqual(fast_probabilities(model,x)[0],.6)

    def test_fit_export_and_calibration_use_separate_chronological_contracts(self):
        rows=[];rng=np.random.default_rng(121)
        for contract in range(100):
            for offset in (5,10,15):
                features=rng.normal(size=len(LEAD_NAMES));features[0]=np.log(.55/.45)
                features[3]=(-1 if contract%2 else 1)+rng.normal(scale=.3)
                features[4]=1e8  # A constant feature must not cause negative-variance NaNs.
                rows.append({'ticker':str(contract),'close_time':NOW+contract*900,'confirmed_at':NOW+contract*900+20,
                    'schema':'btc15-fast-lead-v1','features':json.dumps(features.tolist()),
                    'actual_yes':int(contract%2==0),'baseline_p':.55,'feed_mode':'001'})
        model,report=fit_fast(rows,NOW+100*900,minimum_contracts=20,purge_seconds=900)
        self.assertIsNotNone(model,report)
        self.assertFalse(report['release_eligible'])
        self.assertLess(model['latest_fitting_settlement'],model['latest_calibration_settlement'])
        self.assertTrue(np.isfinite(model['scale']).all())
        x=np.array([json.loads(r['features']) for r in rows[-30:]])
        np.testing.assert_array_equal(fast_probabilities(model,x),fast_probabilities(json.loads(json.dumps(model)),x))

    def test_only_fully_qualified_active_model_can_change_live_probability(self):
        runtime=LearningRuntime(self.temp,threading.Event());self.addCleanup(runtime.context.close)
        f=forecast(p=.7);c=context()
        self.assertIs(runtime.fast_forecast(f,NOW+10,60000),f)
        gate=prospective_lead_gate(gate_rows(),self.model());self.assertTrue(gate['promote'])
        model={'schema':'btc15-fast-lead-v1','feature_names':list(LEAD_NAMES),'kind':'bounded_residual_logistic',
               'created_at':NOW-8*86400,'latest_label_confirmation':NOW-9*86400,
               'report':{'eligible_contracts':500,'release_eligible':True},
               'mean':[0.]*(len(LEAD_NAMES)-1),'scale':[1.]*(len(LEAD_NAMES)-1),
               'coefficients':[0.]*(len(LEAD_NAMES)-1),'intercept':.75,'strength':1.,
               'supported_feed_modes':[lead_features(f,c,NOW+10)[1]],
               'prospective_validation':{**gate,'validated_at':NOW}}
        model['model_id']=model_hash(model)
        write_json(self.temp/'artifacts/lead/challenger.json',model)
        self.assertIs(runtime.fast_forecast(f,NOW+10,60000),f)
        write_json(self.temp/'artifacts/lead/active.json',model)
        runtime.context.snapshot=Mock(return_value=c)
        fast=runtime.fast_forecast(f,NOW+10,60000)
        self.assertGreater(fast['p_yes'],.8)
        self.assertEqual(fast['incumbent_p_yes'],.7)
        self.assertEqual(fast['lead_model_id'],model['model_id'])
        self.assertEqual(fast['forecast_created_at'],NOW+10)
