import json
from unittest.mock import Mock, patch

import numpy as np

from btc15.context import AUX_NAMES, AUX_SCHEMA
from btc15.entry_guard import price_guard
from btc15.estimators import fit_calibrated
from btc15.features import Dataset, FEATURE_NAMES
from btc15.learning_runtime import LearningRuntime
from btc15.loss_patterns import emphasis_weights, make_focus, pattern_values
from btc15.paper import Book, PaperLedger, Settings
from btc15.cli import watch_cycle
from tests import test_stream
from tests.test_review import WorkspaceFiles, NOW


def context(at, distance, observed=None):
    values = dict.fromkeys(AUX_NAMES, 0.)
    values.update(micro_available=1., micro_distance_bps=distance)
    return {"schema": AUX_SCHEMA, "as_of": at,
            "micro_observed_at": at if observed is None else observed,
            "values": [values[k] for k in AUX_NAMES]}


class PriceRecheckTests(WorkspaceFiles):
    def forecast(self, yes=True):
        return {"forecast_cutoff": NOW, "p_yes": .85 if yes else .15,
                "additional_inputs": context(NOW + 2, 20 if yes else -20)}

    def test_cushion_collapse_vetoes_either_direction_and_fresh_support_can_pass(self):
        for yes, sign in ((True, 1), (False, -1)):
            f = self.forecast(yes)
            block = price_guard(f, context(NOW + 20, sign * 8), NOW + 20)
            self.assertFalse(block["allowed"])
            self.assertTrue(block["block_market"])
            self.assertTrue(price_guard(f, context(NOW + 20, sign * 12), NOW + 20)["allowed"])

    def test_wrong_side_blocks_market_while_missing_stale_and_future_are_transient(self):
        f = self.forecast()
        self.assertTrue(price_guard(f, context(NOW + 20, -1), NOW + 20)["block_market"])
        for c in (None, context(NOW + 20, 20, NOW + 10), context(NOW + 21, 20)):
            result = price_guard(f, c, NOW + 20)
            self.assertFalse(result["allowed"])
            self.assertFalse(result["block_market"])

    def test_adverse_veto_persists_after_restart_and_new_forecast_cannot_reenter(self):
        path = self.temp / "paper.sqlite3"
        cfg = Settings(forecast_schedule="every_minute", paper_entry_policy="value", entry_grace_seconds=30)
        ledger = PaperLedger(path, cfg)
        guard = price_guard(self.forecast(), context(NOW+20, 8), NOW+20)
        book = Book(.69,.70,.30,.31,100,100,NOW+20)
        self.assertEqual(ledger.consider('test',NOW+900,.9,book,'model',NOW+20,
            forecast_seconds=900,entry_guard=guard)['action'],'SKIP')
        ledger.db.close()
        reopened=PaperLedger(path,cfg); self.addCleanup(reopened.db.close)
        good = price_guard({**self.forecast(),'forecast_cutoff':NOW+60,
                            'additional_inputs':context(NOW+60,20)},context(NOW+61,30),NOW+61)
        result=reopened.consider('test',NOW+900,.95,Book(.69,.70,.30,.31,100,100,NOW+61),
            'new-model',NOW+61,forecast_seconds=840,entry_guard=good)
        self.assertEqual(result['action'],'SKIP')
        self.assertEqual(reopened.status(NOW+61)['cash'],1000)

    def test_wait_for_ledger_cannot_use_expired_recheck(self):
        ledger=PaperLedger(self.temp/'expiry.sqlite3',Settings(forecast_schedule='every_minute',paper_entry_policy='value',entry_grace_seconds=30))
        self.addCleanup(ledger.db.close)
        guard=price_guard(self.forecast(),context(NOW+20,20),NOW+20)
        with patch('btc15.paper.time.monotonic',side_effect=[0.,6.]):
            result=ledger.consider('test',NOW+900,.9,Book(.69,.70,.30,.31,100,100,NOW+24),
                'model',NOW+22,forecast_seconds=900,entry_guard=guard)
        self.assertEqual(result['action'],'SKIP')
        self.assertIn('expired',result['reason'])
        self.assertIsNone(ledger.entry_veto('test'))


class FocusTrainingTests(WorkspaceFiles):
    def matrix(self):
        X=np.zeros((100,len(FEATURE_NAMES)))
        X[:,0]=np.linspace(1,100,100)
        X[:,1]=np.linspace(.1,8,100)
        X[:,FEATURE_NAMES.index('volatility_59_bps')]=10
        X[:,-1]=5
        return X

    def test_emphasis_is_bounded_and_local_and_does_not_read_outcomes(self):
        X=self.matrix();focus=make_focus(X,X[:1],{})
        weights=emphasis_weights(focus,X)
        self.assertTrue(np.all((weights>=1)&(weights<=3)))
        self.assertAlmostEqual(weights[0],3.)
        self.assertGreater(weights[0],weights[-1])
        np.testing.assert_array_equal(weights,emphasis_weights(json.loads(json.dumps(focus)),X))

    def test_up_and_down_price_patterns_have_the_same_representation(self):
        X=self.matrix()[:1];X[0,2:8]=[3,4,5,6,7,8]
        mirror=X.copy()
        for name in ('distance_to_target_bps','distance_in_vol_units','distance_in_vol_60','return_1_bps',
                     'return_5_bps','rolling_60m_return_bps','rolling_180m_return_bps'):
            mirror[:,FEATURE_NAMES.index(name)] *= -1
        np.testing.assert_allclose(pattern_values(X),pattern_values(mirror))

    def test_only_classifier_fit_receives_emphasis_calibration_is_unweighted(self):
        X=self.matrix();y=np.arange(100)%2
        ds=Dataset(X,y,np.arange(100),np.arange(100)+300,[str(i) for i in range(100)],0,0)
        focus=make_focus(X[:60],X[:1],{})
        linear={'kind':'linear','indices':[0],'mean':[0.],'scale':[1.],'coef':[.01],'intercept':0.}
        with patch('btc15.estimators.fit_component',return_value=linear) as fitted:
            result=fit_calibrated({'kind':'linear','C':.1,'loss_pattern_focus':focus},ds,np.arange(60),np.arange(60,100))
        weights=fitted.call_args.args[3]
        self.assertEqual(len(weights),60)
        self.assertGreater(weights[0],weights[-1])
        self.assertEqual(result['horizon_calibrations']['300']['count'],40)


class StreamPriceGuardTests(WorkspaceFiles):
    fixtures = test_stream.MinuteUpdateTests.fixtures
    def test_value_entry_rechecks_after_quote_and_veto_is_sticky(self):
        ledger,model,market,clock,client=self.fixtures()
        cfg=Settings(forecast_schedule='every_minute',paper_entry_policy='value')
        ledger.settings=cfg
        runtime=Mock(spec=LearningRuntime)
        runtime.snapshot.return_value=(context(NOW,20),{'p_yes':.95,'base_p_yes':.95})
        runtime.fast_forecast.side_effect=lambda forecast,*args:forecast
        runtime.context=Mock()
        runtime.context.snapshot.side_effect=lambda now,*a: context(now,8)
        client.learning_runtime=runtime
        reply=client.book.side_effect('test')
        def quoted(_):
            clock[0]=NOW+19
            return type(reply)(reply.payload,clock[0],clock[0])
        client.book.side_effect=quoted
        callback=Mock()
        with patch('btc15.stream.time.time',side_effect=lambda:clock[0]),patch('btc15.stream.predict',return_value=.95):
            watch_cycle(model,cfg,ledger,client,on_decision=callback)
            self.assertIsNotNone(ledger.entry_veto(market['ticker']))
            self.assertEqual(callback.call_args.args[0]['action'],'SKIP')
            clock[0]=NOW+60
            runtime.snapshot.return_value=(context(NOW+60,20),{'p_yes':.95,'base_p_yes':.95})
            watch_cycle(model,cfg,ledger,client,on_decision=callback)
        self.assertEqual(client.book.call_count,1)
        self.assertIsNone(ledger.position(market['ticker']))
