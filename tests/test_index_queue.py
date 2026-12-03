from dataclasses import replace
import json
import math
import numpy as np

from btc15.cadence import aligned_ten_second
from btc15.features import FEATURE_NAMES
from btc15.index_queue import IndexQueueReader, NAMES, SCHEMA, SIGMA_INDEX, predict, score
from btc15.index_queue_lab import TimingTrialStore, TrialSettings, latest_index_queue
from btc15.paper import Settings
from btc15.research_store import ResearchStore
from tests.test_profitability import quote
from tests.test_review import WorkspaceFiles, NOW


def forecast(at=NOW,**changes):
    vector=[0.]*len(FEATURE_NAMES);vector[SIGMA_INDEX]=10.
    return {'ticker':'x','forecast_cutoff':at,'forecast_created_at':at,'close_time':NOW+300,
        'target':100.,'p_yes':.9,'model_id':'baseline','feature_snapshot':vector,**changes}


def micro():
    payload={'mid':100.,'spread_bps':1.,'book_imbalance_10':0.,'microprice_offset_bps':0.,
        'bbo_ofi_schema':1,'best_bid_size_btc':1.,'best_ask_size_btc':2.}
    for n in (10,30,60):payload.update({f'coverage_{n}s':1.,f'flow_imbalance_{n}s':.1,
        f'return_{n}s_bps':1.,f'bbo_ofi_coverage_{n}s':1.,f'bbo_ofi_{n}s_depth_units':2.})
    return payload


def model():
    return {'schema':SCHEMA,'feature_names':list(NAMES),'coefficients':[0.]*len(NAMES),
            'pretrained_coefficients':[0.]*len(NAMES),'temperature':1.}


class IndexQueueTests(WorkspaceFiles):
    def setUp(self):
        super().setUp()
        self.path=self.temp/'research.sqlite3';self.store=ResearchStore(self.path)
        self.addCleanup(self.store.close)

    def sample(self,source,at,payload,available=None,key=None):
        with self.store.db:self.store.sample(source,key or str(at),at,at if available is None else available,payload)

    def reader(self):
        reader=IndexQueueReader(self.path);self.addCleanup(reader.close);return reader

    def test_snapshot_uses_actual_index_and_queue_and_excludes_future_available_samples(self):
        self.sample('brti',NOW-1,{'value':100.})
        self.sample('brti',NOW,{'value':150.},available=NOW+1)
        self.sample('coinbase_micro',NOW,micro())
        snapshot=self.reader().snapshot(forecast(),NOW)
        self.assertEqual(snapshot['index_at'],NOW-1)
        self.assertTrue(snapshot['queue_available'])
        self.assertAlmostEqual(snapshot['offset'],0.)
        self.assertNotEqual(snapshot['features'][-1],0.)
        self.assertTrue(all(math.isfinite(v) for v in snapshot['features']))

    def test_new_probability_is_not_copied_from_incumbent(self):
        self.sample('brti',NOW,{'value':99.9});self.sample('coinbase_micro',NOW,micro())
        reader=self.reader()
        first=reader.snapshot(forecast(p_yes=.99),NOW)
        second=reader.snapshot(forecast(p_yes=.01),NOW)
        self.assertEqual(first,second)
        self.assertLess(predict(model(),first),.5)

    def test_partial_settlement_integral_is_causal_fixed_window_and_rejects_gaps(self):
        for t in range(NOW-6,NOW+1):self.sample('brti',t,{'value':100.})
        self.sample('brti',NOW-2,{'value':500.},available=NOW+1,key='late-correction')
        reader=self.reader()
        self.assertEqual(reader.integral(NOW-5,NOW),500.)
        with self.store.db:self.store.db.execute("DELETE FROM samples WHERE source='brti' AND event_at IN (?,?)",(NOW-3,NOW-2))
        with self.assertRaisesRegex(ValueError,'Gap'):reader.integral(NOW-5,NOW)

    def test_missing_queue_uses_named_pretrained_fallback_and_temperature_can_lower_confidence(self):
        m=model();m['coefficients'][-1]=2.
        s={'schema':SCHEMA,'features':[0.]*(len(NAMES)-1)+[1.],'offset':0.,'queue_available':True}
        self.assertGreater(predict(m,s),.8)
        self.assertEqual(predict(m,{**s,'queue_available':False}),.5)
        self.assertLess(predict({**m,'temperature':2.},s),.8)

    def test_incomplete_trade_coverage_and_stale_index_do_not_produce_a_forecast(self):
        self.sample('brti',NOW-6,{'value':100.});self.sample('coinbase_micro',NOW,micro())
        with self.assertRaisesRegex(ValueError,'fresh brti'):self.reader().snapshot(forecast(),NOW)
        self.sample('brti',NOW,{'value':100.})
        self.sample('coinbase_micro',NOW,{**micro(),'coverage_60s':0},key='missing-coverage')
        # Give the incomplete sample a distinct later timestamp, still causal.
        self.sample('coinbase_micro',NOW+.1,{**micro(),'coverage_60s':0})
        with self.assertRaisesRegex(ValueError,'trade-flow coverage'):self.reader().snapshot(forecast(),NOW+.1)

    def test_scores_weight_contracts_equally(self):
        a={'ticker':'a','actual_yes':1};b={'ticker':'b','actual_yes':0}
        first=score([a,b],[.8,.8]);repeated=score([a]*15+[b],[.8]*16)
        self.assertAlmostEqual(first['equal_market_brier'],repeated['equal_market_brier'])
        self.assertEqual(repeated['first_80_markets'],2)


class CorrectedTimingTests(WorkspaceFiles):
    def setUp(self):
        super().setUp();self.store=TimingTrialStore(self.temp/'trial.sqlite3');self.addCleanup(self.store.db.close)
        self.cfg=TrialSettings(entry_grace_seconds=60,max_entry_ask=.9)

    def test_full_minute_window_is_research_only_and_other_guards_still_validate(self):
        with self.assertRaises(ValueError):Settings(entry_grace_seconds=60)
        with self.assertRaises(ValueError):TrialSettings(entry_grace_seconds=61)
        with self.assertRaises(ValueError):TrialSettings(entry_grace_seconds=60,max_entry_ask=1.1)

    def emitted(self,at=NOW):
        f=forecast(at)
        self.store.emit('v2','index_queue','candidate',f,{'as_of':at},.9,at)
        return dict(self.store.db.execute('SELECT * FROM emitted ORDER BY created_at DESC LIMIT 1').fetchone())

    def current(self,at,cutoff=NOW,p=.9):
        return {('index_queue','x'):{'created_at':at,'cutoff':cutoff,'p_yes':p,'model_id':'candidate'}}

    def test_impossible_late_attempt_does_not_block_next_minute_or_consume_position(self):
        raw=self.emitted(NOW);self.store.attempt('v2','index_queue_5',raw,quote(NOW+57),NOW+57,self.cfg)
        # The first signal is too old, so use an actually issued late signal.
        f=forecast(forecast_created_at=NOW+56)
        self.store.emit('v2','index_queue','candidate',f,{'as_of':NOW+56},.9,NOW+56)
        raw=dict(self.store.db.execute('SELECT * FROM emitted ORDER BY created_at DESC LIMIT 1').fetchone())
        self.assertFalse(self.store.attempt('v2','index_queue_5',raw,quote(NOW+57),NOW+57,self.cfg))
        self.assertEqual(self.store.db.execute('SELECT state FROM attempts').fetchone()[0],'too_late')
        raw=self.emitted(NOW+60)
        self.assertTrue(self.store.attempt('v2','index_queue_5',raw,quote(NOW+62),NOW+62,self.cfg))
        self.store.process('v2',{'x':[quote(NOW+68)]},self.current(NOW+68,NOW+60),NOW+68,self.cfg)
        entry=self.store.db.execute('SELECT * FROM trial_entries').fetchone()
        self.assertEqual(entry['state'],'open');self.assertLessEqual(entry['cost'],10)
        self.assertEqual(entry['entry_at'],NOW+68)
        self.assertFalse(self.store.attempt('v2','index_queue_5',raw,quote(NOW+69),NOW+69,self.cfg))

    def test_invalidated_attempt_can_retry_later_but_never_double_fill(self):
        raw=self.emitted()
        self.assertTrue(self.store.attempt('v2','index_queue_5',raw,quote(NOW+1),NOW+1,self.cfg))
        self.store.process('v2',{'x':[quote(NOW+7)]},self.current(NOW+7,p=.7),NOW+7,self.cfg)
        self.assertEqual(self.store.db.execute('SELECT state FROM attempts').fetchone()[0],'invalidated')
        f=forecast(forecast_created_at=NOW+10)
        self.store.emit('v2','index_queue','candidate',f,{'as_of':NOW+10},.9,NOW+10)
        raw=dict(self.store.db.execute('SELECT * FROM emitted ORDER BY created_at DESC LIMIT 1').fetchone())
        self.assertTrue(self.store.attempt('v2','index_queue_5',raw,quote(NOW+11),NOW+11,self.cfg))
        self.store.process('v2',{'x':[quote(NOW+17)]},self.current(NOW+17),NOW+17,self.cfg)
        self.store.process('v2',{'x':[quote(NOW+18)]},self.current(NOW+18),NOW+18,self.cfg)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM trial_entries').fetchone()[0],1)

    def test_later_source_quote_and_current_model_are_required_without_backfilling(self):
        raw=self.emitted();self.store.attempt('v2','index_queue_5',raw,quote(NOW+1),NOW+1,self.cfg)
        self.store.process('v2',{'x':[quote(NOW+5)]},self.current(NOW+5),NOW+5,self.cfg)
        self.store.process('v2',{'x':[{**quote(NOW+7),'quote_at':NOW+3}]},self.current(NOW+7),NOW+7,self.cfg)
        self.store.process('v2',{'x':[quote(NOW+8)]},self.current(NOW+9),NOW+8,self.cfg)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM trial_entries').fetchone()[0],0)
        self.store.process('v2',{'x':[quote(NOW+8)]},self.current(NOW+61),NOW+61,self.cfg)
        self.assertEqual(self.store.db.execute('SELECT state FROM attempts').fetchone()[0],'expired')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM trial_entries').fetchone()[0],0)

    def test_wrong_market_quote_and_changed_direction_cannot_fill(self):
        raw=self.emitted()
        self.assertFalse(self.store.attempt('v2','index_queue_5',raw,{**quote(NOW+1),'ticker':'other'},NOW+1,self.cfg))
        self.assertTrue(self.store.attempt('v2','index_queue_5',raw,quote(NOW+1),NOW+1,self.cfg))
        self.store.process('v2',{'x':[quote(NOW+7)]},self.current(NOW+7,p=.1),NOW+7,self.cfg)
        self.assertEqual(self.store.db.execute('SELECT state FROM attempts').fetchone()[0],'invalidated')

    def test_emissions_are_immutable_and_display_requires_matching_fresh_baseline(self):
        raw=self.emitted()
        self.assertFalse(self.store.emit('v2','index_queue','changed',forecast(),{'as_of':NOW},.1,NOW))
        self.assertEqual(self.store.db.execute('SELECT p_yes FROM emitted').fetchone()[0],.9)
        path=self.temp/'status.json';path.write_text(json.dumps({'latest':{'index_queue':raw}}))
        sample=latest_index_queue(path,NOW+1)
        self.assertEqual(aligned_ten_second(forecast(),sample,NOW+1),.9)
        self.assertIsNone(latest_index_queue(path,NOW+16))
        self.assertIsNone(aligned_ten_second(forecast(model_id='different'),sample,NOW+1))

    def test_final_review_waits_for_even_unpaired_forecast_labels(self):
        self.emitted();registry={'trial_id':'v2','primary_policy':'index_queue_5','evaluation_end':NOW+300}
        self.assertEqual(self.store.fixed_review(registry,NOW+301)['state'],'waiting_for_official_outcomes')
        self.store.settle([{'ticker':'x','close_time':NOW+300,'actual_yes':1,'confirmed_at':NOW+302}],{},NOW+302,self.cfg)
        result=self.store.fixed_review(registry,NOW+303)
        self.assertEqual(result['state'],'review_frozen')
        self.assertEqual(result['issued_validation']['index_queue']['markets'],1)
        self.assertFalse(result['eligible_for_manual_review'])
