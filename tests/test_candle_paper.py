import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from btcdesk.bucko_tracker import Tracker
from btcdesk.candle_backtest import admission, replay
from btcdesk.candle_paper import CandleStudy, load_bundle
from btcdesk.paper_stop import stop_and_export
from btcdesk.paths import Paths
from btcdesk.settlement_features import BASE, CANDLES, SCHEMA, completed_minutes, features
from test_bucko_tracker import snapshot
from test_combo_paper import quote


def bars(seconds=10, cutoff=960):
    return [dict(ts=t, close_ts=t+seconds, open=100+t*.0001, high=101+t*.0001,
                 low=99+t*.0001, close=100+(t+seconds)*.0001)
            for t in range(cutoff-21*60, cutoff, seconds)]


def bundle():
    models = {}
    for arm, names in [('settlement',BASE),('candles',BASE+CANDLES)]:
        models[arm] = dict(names=names, mean=[0.]*len(names), scale=[1.]*len(names),
                           coef=[0.]*len(names), intercept=2., calibration=[1.,0.])
    result = dict(schema=SCHEMA, models=models)
    result['id'] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:16]
    return result


class CandleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root/'state'
        self.tracker = Tracker(self.state, self.root/'tracker')
        self.study = CandleStudy(self.state, self.root/'output', bundle(), now=999)

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, created=1000., side='UP'):
        s = snapshot(side=side)
        s['strike_minute'].update(created_at=created, due_at=created+60, model_id='6dbc33ae9f3a6f53')
        s['market']['close_time'] = 1800.
        s['oracle']['bar_close_ts'] = created
        self.assertTrue(self.tracker.record(s, created+5)[0])

    def tick(self, at, **kwargs):
        self.study.tick(quote(at), at, snapshot=dict(tf_seconds=10, bars=bars(cutoff=int(at)//60*60)), **kwargs)

    def test_same_closed_features_from_five_and_ten_second_bars(self):
        # Build two streams from identical flat-within-minute OHLC observations.
        small = bars(5)
        large = []
        for i in range(0,len(small),2):
            a,b = small[i:i+2]
            large.append(dict(ts=a['ts'],close_ts=b['close_ts'],open=a['open'],
                              high=b['high'],low=a['low'],close=b['close']))
        a = features(completed_minutes(small,1000,5),1000,100,100,1800)
        b = features(completed_minutes(large,1000,10),1000,100,100,1800)
        np.testing.assert_allclose(a['values'],b['values'])
        modified = small+[dict(ts=960,close_ts=965,open=100,high=10000,low=1,close=5000)]
        self.assertEqual(a,features(completed_minutes(modified,1000,5),1000,100,100,1800))
        with self.assertRaises(ValueError):
            features(completed_minutes(small[1:],1000,5),1000,100,100,1800)

    def test_fee_gate_and_no_side_probability(self):
        self.assertFalse(admission(5000,'UP',.52))
        self.assertTrue(admission(5000,'DOWN',.1))
        self.assertFalse(admission(5000,'DOWN',.9))
        self.assertFalse(admission(8500,'UP',.999))

    def test_one_entry_both_directions_restart_and_isolated_balances(self):
        self.record()
        self.tick(1005)
        self.tick(1006)
        self.record(1062, side='DOWN')
        self.tick(1067)
        self.tick(1068)
        for engine in self.study.engines.values():
            r = engine.summary(1068)['results']
            self.assertEqual(r['entries'],1)
            self.assertEqual(r['skip_reasons'],{'market_entry_limit':1})
        resumed = CandleStudy(self.state,self.root/'output')
        self.assertEqual(resumed.metadata['registered_at'],999)
        self.assertEqual(resumed.summary()['arms']['candles']['entries'],1)
        self.assertFalse((self.state/'combo-settlement.sqlite3').exists())

    def test_inputs_frozen_and_saved_for_all_arms(self):
        self.record()
        self.tick(1005)
        changed = bars()
        changed[-1]['high'] = 99999
        self.study.tick(quote(1006),1006,snapshot=dict(tf_seconds=10,bars=changed))
        inputs = []
        for engine in self.study.engines.values():
            with engine.connect() as db:
                inputs.append(json.loads(db.execute('SELECT snapshot_json FROM signals WHERE run_id=?',(engine.run_id,)).fetchone()[0])['candle_study'])
        self.assertEqual(inputs[0],inputs[1])
        self.assertEqual(inputs[0],inputs[2])
        self.assertLess(inputs[0]['inputs']['candle']['high'],200)

    def test_stop_discovers_study_and_preserves_official_settlements(self):
        self.record()
        self.tick(1005)
        self.tick(1006)
        paths = Paths(self.root,self.root/'source',self.state)
        official = dict(ticker='BTC',floor_strike=100.,close_time=1800.,status='finalized',result='yes')
        with patch('btcdesk.paper_stop.time.time',return_value=1801),patch('btcdesk.paper_stop.public_market',return_value=official):
            result = stop_and_export(paths,wait_seconds=0)
        self.assertFalse(result['unresolved_positions'])
        self.assertEqual(len(result['paper_tests']),1)
        for r in self.study.summary(1801)['arms'].values():
            self.assertEqual(r['settled'],1)
            self.assertEqual(r['wins'],1)
        self.assertTrue((self.root/'source/data/reports/settlement-candles/summary.json').is_file())

    def test_replay_matches_paper_entry_and_fee(self):
        self.record()
        self.tick(1005)
        self.tick(1006)
        row = dict(ticker='BTC',at=1000.,close_time=1800.,side='UP',actual_yes=1,
                   inputs=features(completed_minutes(bars(),1000,10),1000,100,100,1800),
                   quote=quote(1006),intent_at=1005,attempted_at=1006,strike=100.,settlement_at=1801)
        result,_ = replay([row],bundle()['models'])
        self.study.tick({},1801,{'BTC':dict(ticker='BTC',floor_strike=100.,close_time=1800.,status='finalized',result='yes')})
        for arm,r in self.study.summary(1801)['arms'].items():
            self.assertAlmostEqual(r['realized_pnl'],result['arms'][arm]['net'])

    def test_model_cannot_be_replaced_after_registration(self):
        altered = copy.deepcopy(bundle())
        altered['id'] = 'other'
        with self.assertRaises(ValueError):
            CandleStudy(self.state,self.root/'output',altered)
        path = self.state/'candle-paper-model.json'
        changed = json.loads(path.read_text())
        changed['models']['candles']['intercept'] = -20
        path.write_text(json.dumps(changed))
        with self.assertRaises(ValueError):
            load_bundle(path)


if __name__ == '__main__':
    unittest.main()
