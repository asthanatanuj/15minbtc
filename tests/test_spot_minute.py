import copy
import json
import math
from unittest.mock import Mock

import numpy as np

from btc15.context import AUX_NAMES, AUX_SCHEMA
from btc15.lead_features import lead_features
from btc15.lead_store import LeadStore
from btc15.cadence import aligned_ten_second, latest_ten_second
from btc15.model import model_hash, write_json
from btc15.spot_minute import (SPOT_NAMES, SPOT_SCHEMA, SpotStore, endpoint_valid, spot_features)
from btc15.spot_research import (fit_spot, grouped_scores, load_spot, spot_probabilities, window_weights)
from tests.test_lead_learning import context as lead_context, forecast
from tests.test_review import NOW, WorkspaceFiles


def reference(start=NOW, price=60000.):
    return {'event_at':start-.1, 'available_at':start-.05, 'payload':{'mid':price}}


def spot_context(at=NOW+10, distance=1.):
    a=dict.fromkeys(AUX_NAMES,0.)
    a.update(micro_available=1.,coverage_60s=1.,micro_distance_bps=distance,fresh_venue_count=3.)
    return {'schema':AUX_SCHEMA,'as_of':at,'micro_observed_at':at-.1,'micro_available_at':at-.05,
            'values':[a[k] for k in AUX_NAMES]}


HISTORY={'sigma':10.,'sigma_5':8.,'sigma_15':9.,'returns':{1:2.,5:3.,15:8.,60:4.}}


class SpotFeatureTests(WorkspaceFiles):
    def test_features_are_causal_and_have_no_robinhood_quote_or_15minute_label(self):
        ref,c=reference(),spot_context()
        x=spot_features(NOW,ref,c,HISTORY,NOW+10)
        self.assertEqual(len(x),len(SPOT_NAMES))
        c['robinhood_ask']=.99;c['official_final_outcome']='no'
        np.testing.assert_array_equal(x,spot_features(NOW,ref,c,HISTORY,NOW+10))
        c['values'][AUX_NAMES.index('micro_distance_bps')]=2
        self.assertNotEqual(x[1],spot_features(NOW,ref,c,HISTORY,NOW+10)[1])

    def test_future_reference_late_inputs_and_missing_coverage_are_rejected(self):
        for ref,c,at in (({**reference(),'available_at':NOW+1},spot_context(),NOW+10),
                         (reference(),spot_context(NOW+11),NOW+10),
                         (reference(),spot_context(NOW+60),NOW+60)):
            with self.assertRaises(ValueError):spot_features(NOW,ref,c,HISTORY,at)
        for field,value in (('micro_available_at',NOW+11),('micro_observed_at',NOW+1)):
            c=spot_context();c[field]=value
            with self.assertRaises(ValueError):spot_features(NOW,reference(),c,HISTORY,NOW+10)
        c=spot_context();c['values'][AUX_NAMES.index('coverage_60s')]=0
        with self.assertRaises(ValueError):spot_features(NOW,reference(),c,HISTORY,NOW+10)
        self.assertFalse(endpoint_valid({**reference(),'event_at':NOW-6},NOW))


class SpotStoreTests(WorkspaceFiles):
    def store(self):
        store=SpotStore(self.temp/'spot.sqlite3');self.addCleanup(store.close);return store

    def add(self,store,start=NOW,at=None,**kw):
        at=start+10 if at is None else at;c=spot_context(at);ref=reference(start)
        x=spot_features(start,ref,c,HISTORY,at)
        store.add(start,ref,c,x,60006.,at,**kw)

    def test_ten_second_deduplication_and_one_label_for_six_updates(self):
        store=self.store()
        for second in (1,2,10,20,30,40,50):self.add(store,at=NOW+second)
        counts=store.counts();self.assertEqual(counts['windows'],1);self.assertEqual(counts['snapshots'],6)
        self.assertEqual(counts['live_windows'],1)
        source=Mock();source.boundary.return_value=reference(NOW+60,60020.)
        store.resolve(source,NOW+70)
        rows=store.examples(NOW+70)
        self.assertEqual(len(rows),6);self.assertEqual(len(set(r['actual_up'] for r in rows)),1)
        self.assertAlmostEqual(window_weights(rows,range(len(rows))).sum(),1.)
        w=store.db.execute('SELECT * FROM spot_windows').fetchone()
        self.assertEqual(w['terminal_price'],60020.);self.assertEqual(w['reference_price'],60000.)
        self.assertEqual(w['direction'],'up')

    def test_unobserved_boundary_is_not_a_loss_and_later_ticks_cannot_fill_it(self):
        store=self.store();self.add(store)
        source=Mock();source.boundary.return_value=reference(NOW+62,59900.)
        store.resolve(source,NOW+80)
        self.assertEqual(store.counts()['unobserved_windows'],1)
        self.assertEqual(store.examples(NOW+80),[])

    def test_flat_prices_are_separate_from_directional_training(self):
        store=self.store();self.add(store)
        source=Mock();source.boundary.return_value=reference(NOW+60,60000.)
        store.resolve(source,NOW+70)
        self.assertEqual(store.counts()['flat_windows'],1)
        self.assertEqual(store.examples(NOW+80),[])

    def test_endpoint_observed_before_prediction_cannot_count_as_a_future_result(self):
        store=self.store();self.add(store,at=NOW+59)
        source=Mock();source.boundary.return_value=reference(NOW+57,60020.)
        store.resolve(source,NOW+70)
        self.assertEqual(store.counts()['labeled_windows'],1)
        self.assertEqual(store.examples(NOW+70),[])

    def test_reconstruction_and_future_models_cannot_forge_predictions(self):
        store=self.store();model={'model_id':'new','created_at':NOW+20,'latest_label_confirmation':NOW+19}
        with self.assertRaises(ValueError):self.add(store,model=model,p_up=.9)
        model.update(created_at=NOW-10,latest_label_confirmation=NOW-20)
        with self.assertRaises(ValueError):self.add(store,model=model,p_up=.9,origin='reconstructed')
        self.add(store,origin='reconstructed')
        row=store.db.execute('SELECT * FROM spot_predictions').fetchone()
        self.assertIsNone(row['p_up']);self.assertIsNone(row['model_id'])

    def test_reference_conflict_cannot_change_a_saved_window(self):
        store=self.store();self.add(store)
        c=spot_context(NOW+20);ref=reference(price=60001.)
        x=spot_features(NOW,ref,c,HISTORY,NOW+20)
        with self.assertRaises(ValueError):store.add(NOW,ref,c,x,60006.,NOW+20)


class SpotTrainingTests(WorkspaceFiles):
    def rows(self,count=620):
        rng=np.random.default_rng(32);rows=[]
        for n in range(count):
            for offset in (1,10,20,30,40,50):
                x=rng.normal(size=len(SPOT_NAMES));x[0]=(60-offset)/60
                x[1]=(1 if n%2 else -1)*offset/20
                rows.append({'window_start':NOW+n*60,'created_at':NOW+n*60+offset,'close_time':NOW+n*60+60,
                             'labeled_at':NOW+n*60+65,'schema':SPOT_SCHEMA,'actual_up':n%2,
                             'features':json.dumps(x.tolist()),'diffusion_p':.5,'origin':'reconstructed',
                             'p_up':None,'model_id':None})
        return rows

    def test_fit_has_disjoint_minutes_hour_purges_and_no_publication(self):
        rows=self.rows();now=NOW+621*60
        model,report=fit_spot(rows,now)
        self.assertIsNotNone(model,report);self.assertTrue(report['research_only'])
        self.assertFalse(report['automatically_controls_trades'])
        self.assertLess(model['fitting_last_close']+3600,model['calibration_first_start'])
        self.assertLess(model['calibration_last_close']+3600,model['validation_first_start'])
        self.assertEqual(report['validation']['windows'],124)
        self.assertEqual(set(model['calibration_by_phase']),set(map(str,range(6))))
        self.assertTrue(all(c['windows']>=30 for c in model['calibration_by_phase'].values()))
        self.assertLessEqual(report['validation']['first_80']['count'],124)
        x=np.array([json.loads(r['features']) for r in rows[-30:]])
        np.testing.assert_array_equal(spot_probabilities(model,x),spot_probabilities(json.loads(json.dumps(model)),x))
        write_json(self.temp/'model.json',model)
        self.assertEqual(load_spot(self.temp/'model.json',now)['model_id'],model['model_id'])
        model['latest_label_confirmation']=now+1;model['model_id']=model_hash(model)
        write_json(self.temp/'model.json',model)
        with self.assertRaises(ValueError):load_spot(self.temp/'model.json',now)

    def test_each_phase_uses_its_own_calibrator(self):
        rows=self.rows();model,_=fit_spot(rows,NOW+621*60)
        x=np.zeros((2,len(SPOT_NAMES)));x[:,0]=[.99,.1]
        model['calibration_by_phase']['0']={'coefficient':0.,'intercept':0.}
        model['calibration_by_phase']['5']={'coefficient':0.,'intercept':math.log(.9/.1)}
        p=spot_probabilities(model,x)
        self.assertAlmostEqual(p[0],.5);self.assertAlmostEqual(p[1],.9)

    def test_duplicate_updates_do_not_inflate_opening_or_first80_accuracy(self):
        rows=self.rows(2);p=[.9]*6+[.9]*6
        result=grouped_scores(rows,p)
        self.assertEqual(result['windows'],2);self.assertEqual(result['opening']['count'],2)
        self.assertEqual(result['first_80']['count'],2);self.assertEqual(result['first_80']['accuracy'],.5)

    def test_insufficient_unique_minutes_cannot_train_even_with_many_rows(self):
        model,report=fit_spot(self.rows(499),NOW+1000*60)
        self.assertIsNone(model);self.assertEqual(report['eligible_windows'],499)


class CadenceComparisonTests(WorkspaceFiles):
    def test_comparison_is_same_minute_and_contract_and_rejects_stale_predictions(self):
        f=forecast();store=LeadStore(self.temp/'lead.sqlite3');self.addCleanup(store.db.close)
        for offset,p in ((10,.81),(15,.91),(20,.82)):
            x,mode=lead_features(f,lead_context(NOW+offset),NOW+offset)
            store.add_prediction(f,x,mode,NOW+offset,'experiment',p)
        sample=latest_ten_second(self.temp/'lead.sqlite3',NOW+16)
        self.assertEqual(sample['shadow_p'],.81)  # excludes the 15-second sample
        self.assertEqual(aligned_ten_second(f,sample,NOW+16),.81)
        self.assertIsNone(aligned_ten_second({**f,'ticker':'other'},sample,NOW+16))
        self.assertIsNone(aligned_ten_second({**f,'forecast_created_at':NOW+2},sample,NOW+16))
        self.assertIsNone(aligned_ten_second(f,sample,NOW+26))
        self.assertIsNone(latest_ten_second(self.temp/'lead.sqlite3',NOW+60))
