import copy
import json
import math
from pathlib import Path
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

from btcdesk.bucko_tracker import Tracker
from btcdesk.candle_backtest import admission
from btcdesk.paper_stop import stop_and_export
from btcdesk.paths import Paths
from btcdesk.trend_backtest import simulate
from btcdesk.trend_model import NAMES, RULES, SCHEMA, bundle_id, entry_reason, fit, inputs, load_bundle, probabilities
from btcdesk.trend_paper import TrendStudy
from test_bucko_tracker import snapshot
from test_candle_paper import bundle as old_bundle
from test_combo_paper import quote


def minutes(cutoff=960):
    return [dict(ts=t,close_ts=t+60,open=100+i*.1,high=100+i*.1+.2,
                 low=100+i*.1-.2,close=100+i*.1+.15)
            for i,t in enumerate(range(cutoff-61*60,cutoff,60))]


def bundle():
    model = dict(names=NAMES,scale=[1.]*len(NAMES),coef=[0.,0.,0.,0.,0.,8.,0.,0.],
                 temperature_slope=3.,rules=RULES)
    result = dict(schema=SCHEMA,rules=RULES,model=model,control=old_bundle()['models']['settlement'])
    result['id'] = bundle_id(result)
    return result


class TrendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root/'state'
        self.tracker = Tracker(self.state,self.root/'tracker')
        self.study = TrendStudy(self.state,self.root/'output',bundle(),now=999)
        self.study.remember(minutes(),998,'test closed candles')

    def tearDown(self):
        self.tmp.cleanup()

    def record(self,created=1000.,side='UP'):
        s = snapshot(side=side)
        s['strike_minute'].update(created_at=created,due_at=created+60,model_id='6dbc33ae9f3a6f53')
        s['market']['close_time'] = 1800.
        s['oracle']['bar_close_ts'] = created
        self.assertTrue(self.tracker.record(s,created+5)[0])

    def tick(self,at):
        self.study.tick(quote(at),at,snapshot=dict(tf_seconds=10,bars=[]))

    def enter(self):
        self.record()
        self.tick(1005)
        self.tick(1006)

    def test_neutral_and_mirrored_features_cannot_have_directional_intercept(self):
        model = bundle()['model']
        neutral = probabilities(model,[0.]*len(NAMES))
        self.assertEqual(neutral,{'raw_yes':.5,'calibrated_yes':.5})
        vector = [.2,.3,-.1,.4,-.7,.1,.2,-.3]
        original = probabilities(model,vector)
        mirrored = probabilities(model,[-v for v in vector])
        for key in original:
            self.assertAlmostEqual(original[key]+mirrored[key],1.)
            self.assertLessEqual(abs(original['calibrated_yes']-original['raw_yes']),.020000000001)

    def test_calibration_alone_cannot_create_a_funded_edge(self):
        v = [0.]*len(NAMES)
        v[5] = math.log(.52/.48)/8
        frozen = dict(schema=SCHEMA,values=v)
        p = probabilities(bundle()['model'],v)
        self.assertFalse(admission(5000,'UP',p['raw_yes']))
        self.assertTrue(admission(5000,'UP',p['calibrated_yes']))
        self.assertEqual(entry_reason(bundle(),'trend',frozen,'UP',5000),'raw_probability_insufficient')
        frozen['values'] = [-x for x in v]
        self.assertEqual(entry_reason(bundle(),'trend',frozen,'DOWN',5000),'raw_probability_insufficient')

    def test_61_minutes_and_known_horizon_returns_are_required(self):
        bars = minutes()
        f = inputs(bars,1000,100,100,1800)
        for h,label in ((3,'3m'),(15,'15m'),(60,'60m')):
            expected = math.log(bars[-1]['close']/bars[-1-h]['close'])*10000
            self.assertAlmostEqual(f['returns_bps'][label],expected)
        with self.assertRaises(ValueError):
            inputs(bars[1:],1000,100,100,1800)
        changed = bars+[dict(ts=960,close_ts=1020,open=1,low=1,high=9999,close=9999)]
        self.assertEqual(f,inputs(changed,1000,100,100,1800))
        changed = copy.deepcopy(bars)
        changed[-1]['low'] = changed[-1]['high']+1
        with self.assertRaises(ValueError):
            inputs(changed,1000,100,100,1800)

    def test_minute_cache_keeps_first_observation_and_respects_receipt_time(self):
        changed = copy.deepcopy(minutes())
        changed[-1]['high'] = 9999
        self.study.remember(changed,1001,'later revision')
        self.assertLess(self.study.history(1000,1001)[-1]['high'],200)
        with self.study.connect() as db:
            db.execute('UPDATE minute_candles SET first_seen=1007 WHERE ts=?',(minutes()[0]['ts'],))
        self.assertEqual(len(self.study.history(1000,1006)),60)
        self.enter()
        for r in self.study.summary(1006)['arms'].values():
            self.assertEqual(r['entries'],0)
            self.assertEqual(r['skip_reasons'],{'incomplete_61_minute_history':1})

    def test_matched_inputs_remain_frozen_after_partial_account_failure(self):
        self.record()
        with patch.object(self.study.engines['trend'],'tick',side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                self.tick(1005)
        with self.study.connect() as db:
            db.execute('UPDATE minute_candles SET bar_json=? WHERE ts=?',
                       (json.dumps(dict(minutes()[-1],high=9999)),minutes()[-1]['ts']))
        self.tick(1005.5)
        self.tick(1007)
        frozen = []
        for engine in self.study.engines.values():
            with engine.connect() as db:
                frozen.append(json.loads(db.execute('SELECT snapshot_json FROM signals WHERE run_id=?',(engine.run_id,)).fetchone()[0])['trend_study'])
        self.assertEqual(frozen[0],frozen[1])
        self.assertLess(frozen[0]['inputs']['candle']['high'],200)

    def test_one_funded_entry_per_ticker_across_directions_and_restart(self):
        self.enter()
        self.record(1001.,side='DOWN')
        self.tick(1006.1)
        self.tick(1008)
        resumed = TrendStudy(self.state,self.root/'output')
        for arm,r in resumed.summary(1008)['arms'].items():
            self.assertEqual(r['entries'],1)
            self.assertEqual(r['skip_reasons'],{'market_entry_limit':1})
        self.assertEqual(resumed.metadata['registered_at'],999)
        self.assertFalse((self.state/'candle-paper.sqlite3').exists())
        self.assertFalse((self.state/'combo-settlement.sqlite3').exists())

    def test_simultaneous_entry_attempts_cannot_double_fund(self):
        self.record()
        self.record(1000.1)
        self.tick(1005.2)
        engine = self.study.engines['trend']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(engine.tick,quote(1006.3),1006.3,source_rows=[]) for _ in range(2)]
            for result in results:
                result.result()
        self.assertEqual(engine.summary(1007)['results']['entries'],1)
        self.assertAlmostEqual(engine.summary(1007)['results']['cash'],290.1675)

    def test_missing_quote_never_fills(self):
        self.record()
        self.tick(1005)
        self.study.tick({},1006,snapshot=dict(tf_seconds=10,bars=[]))
        for r in self.study.summary(1006)['arms'].values():
            self.assertEqual(r['entries'],0)
            self.assertEqual(r['skip_reasons'],{'contract_mismatch':1})

    def test_delayed_processing_rejects_a_quote_that_was_fresh_before_network_wait(self):
        self.record()
        self.tick(1005)
        self.study.tick(quote(1006),1009,snapshot=dict(tf_seconds=10,bars=[]))
        for r in self.study.summary(1009)['arms'].values():
            self.assertEqual(r['entries'],0)
            self.assertEqual(r['skip_reasons'],{'stale_or_predecision_quote':1})

    def test_replay_and_paper_have_identical_fills_and_fees(self):
        self.enter()
        row = dict(ticker='BTC',source_id=1,at=1000.,close_time=1800.,strike=100.,side='UP',actual_yes=1,
                   trend_inputs=inputs(minutes(),1000,100,100,1800),quote=quote(1006),intent_at=1005,
                   attempted_at=1006,settlement_at=1801)
        replay,_ = simulate([row],bundle())
        official = dict(ticker='BTC',floor_strike=100.,close_time=1800.,status='finalized',result='yes')
        self.study.tick({},1801,{'BTC':official})
        for arm,r in self.study.summary(1801)['arms'].items():
            self.assertAlmostEqual(r['realized_pnl'],replay['arms'][arm]['net'])

    def test_invalid_official_result_is_not_scored_and_skipped_calls_are_scored(self):
        self.record()
        self.tick(1005)
        expensive = quote(1006,ask=.9,bid=.89)
        self.study.tick(expensive,1006,snapshot=dict(tf_seconds=10,bars=[]))
        bad = dict(ticker='BTC',floor_strike=999.,close_time=1800.,status='finalized',result='yes')
        self.study.tick({},1801,{'BTC':bad})
        self.assertEqual(self.study.summary(1801)['forecast_quality']['markets'],0)
        good = dict(bad,floor_strike=100.)
        self.study.tick({},1802,{'BTC':good})
        summary = self.study.summary(1802)
        self.assertEqual(summary['forecast_quality']['markets'],1)
        self.assertEqual(summary['arms']['trend']['entries'],0)
        self.assertEqual(self.study.expired_tickers(1802),[])

    def test_shared_cutoff_and_final_report_include_new_study(self):
        self.enter()
        paths = Paths(self.root,self.root/'source',self.state)
        official = dict(ticker='BTC',floor_strike=100.,close_time=1800.,status='finalized',result='no')
        with patch('btcdesk.paper_stop.time.time',return_value=1801),patch('btcdesk.paper_stop.public_market',return_value=official):
            final = stop_and_export(paths,wait_seconds=0)
        self.assertFalse(final['unresolved_positions'])
        result = next(iter(final['paper_tests'].values()))
        self.assertEqual(result['arms']['trend']['losses'],1)
        self.assertAlmostEqual(result['arms']['trend']['realized_pnl'],-9.8325)
        self.assertTrue((self.root/'source/data/reports/trend-settlement/summary.json').exists())

    def test_foreign_model_or_modified_rules_are_rejected(self):
        changed = copy.deepcopy(bundle())
        changed['model']['coef'][0] = 1
        changed['id'] = bundle_id(changed)
        with self.assertRaises(ValueError):
            TrendStudy(self.state,self.root/'output',changed)
        path = self.state/'trend-paper-model.json'
        path.write_text(json.dumps(changed))
        changed['id'] = 'incorrect'
        path.write_text(json.dumps(changed))
        with self.assertRaises(ValueError):
            load_bundle(path)

    def test_training_labels_must_precede_calibration_decisions(self):
        row = dict(ticker='T',at=1000.,close_time=1800.,actual_yes=1,trend_inputs={'values':[0.]*len(NAMES)})
        train = [dict(row,ticker=str(i)) for i in range(50)]
        calibration = [dict(row,ticker='C'+str(i)) for i in range(20)]
        with self.assertRaisesRegex(ValueError,'overlap'):
            fit(train,calibration)


if __name__ == '__main__':
    unittest.main()
