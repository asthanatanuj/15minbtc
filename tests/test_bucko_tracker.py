from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from btc15.strike_minute import CallFeedback
from btcdesk.bucko_tracker import Tracker, evaluate, RULE_ID, WorkspaceClient


def snapshot(now=1005,side='UP'):
    sign=1 if side=='UP' else -1
    return {
        'tf_seconds':10,
        'strike_minute':{'state':'ready','ticker':'BTC','model_id':'model','created_at':1000.,'due_at':1060.,
            'close_time':1800.,'strike':100.,'spot':101. if sign==1 else 99.,'p_up':.8 if sign==1 else .2,'side':side},
        'market':{'ticker':'BTC','strike':100.},
        'oracle':{'bar_close_ts':1000.,'price':101. if sign==1 else 99.,'lean':'BULLISH' if sign==1 else 'BEARISH',
            'tf':{t:{'dir':sign} for t in ('15s','1m','3m','15m')},
            'flow':{f'{field}_{n}s':value for n in (15,30,60) for field,value in
                    [('buy',60000 if sign==1 else 10000),('sell',10000 if sign==1 else 60000)]},
            'chop':{'range_60s':30.,'efficiency_3m':.4},'room_up':30.,'room_down':30.,'into_fresh_zone':False},
        'signals':[{'close_ts':1000.,'side':'YES' if sign==1 else 'NO','grade':'A','score':10,
                    'setup':'reject_demand' if sign==1 else 'reject_supply','continuation':True,'fresh_zone_blocked':False}],
        'supply_zones':[],'demand_zones':[],'fvgs':[{'kind':'bull_fvg','low':95,'high':102}],
        'feed_health':{'bars_stale':False},'analytics':{},'session':{'session':'NY'},
    }


class BuckoRuleTests(unittest.TestCase):
    def test_matching_up_and_down_calls_qualify_symmetrically(self):
        for side in ('UP','DOWN'):
            with self.subTest(side=side):
                case,reason=evaluate(snapshot(side=side),1005)
                self.assertIsNone(reason)
                self.assertEqual(case['bucko_ok'],1)
                self.assertTrue(all(case['flags'].values()))

    def test_future_continuation_bar_never_qualifies(self):
        state=snapshot()
        state['signals'][0]['close_ts']=1010
        case,_=evaluate(state,1005)
        self.assertEqual(case['context_ok'],1)
        self.assertEqual(case['bucko_ok'],0)

    def test_fresh_opposing_zone_blocks_otherwise_matching_call(self):
        state=snapshot()
        state['supply_zones']=[{'level':105.,'weakened':False}]
        case,_=evaluate(state,1005)
        self.assertEqual(case['bucko_ok'],0)
        self.assertIn('fresh_zone_clear',case['failed'])

    def test_chop_bad_flow_and_reversed_bias_are_explicit_failures(self):
        state=snapshot()
        state['oracle']['chop']['range_60s']=10
        state['oracle']['flow']['buy_30s']=500
        state['oracle']['tf']['15m']['dir']=-1
        case,_=evaluate(state,1005)
        self.assertFalse(case['context_ok'])
        for key in ('range_60s','flow_30s','bias_15m'):
            self.assertIn(key,case['failed'])

    def test_late_stale_or_wrong_contract_cannot_be_backfilled(self):
        self.assertIsNone(evaluate(snapshot(),1040)[0])
        bad=snapshot();bad['market']['ticker']='OTHER'
        self.assertIsNone(evaluate(bad,1005)[0])
        stale=snapshot();stale['oracle']['bar_close_ts']=900
        case,_=evaluate(stale,1005)
        self.assertFalse(case['bucko_ok'])

    def test_local_credentials_cannot_be_sent_to_external_host(self):
        for url in ('https://example.com','http://example.com:8787','http://admin:password@127.0.0.1:8787'):
            with self.assertRaises(ValueError):
                WorkspaceClient(url,Path('.'))


class BuckoRecordingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.base=Path(self.tmp.name)
        self.tracker=Tracker(self.base/'state',self.base/'report')
        self.feedback=CallFeedback(self.base/'state/strike-minute-feedback.sqlite3')

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_cannot_upgrade_previously_frozen_failed_conditions(self):
        first=snapshot();first['oracle']['chop']['range_60s']=10
        self.assertTrue(self.tracker.record(first,1005)[0])
        self.assertFalse(self.tracker.record(snapshot(),1006)[0])
        summary=self.tracker.summary()
        self.assertEqual(summary['cohorts']['model_only']['calls'],1)
        self.assertEqual(summary['cohorts']['model_plus_bucko']['calls'],0)

    def test_original_endpoint_scores_once_after_restart_for_every_qualified_group(self):
        import numpy as np
        self.feedback.issue('BTC','model',1000,100,101,.8,np.array([1.]))
        self.tracker.record(snapshot(),1005)
        self.feedback.observe(1059,102,1058)
        self.feedback.observe(1061,95,1060)
        restarted=Tracker(self.base/'state',self.base/'report')
        self.assertEqual(restarted.resolve(1062),1)
        self.assertEqual(restarted.resolve(1070),0)
        summary=restarted.export()
        for group in summary['cohorts'].values():
            self.assertEqual(group['correct'],1)
            self.assertEqual(group['scored'],1)
        self.assertTrue((self.base/'report/live.html').is_file())
        embedded=(self.base/'report/report.html').read_text(encoding='utf-8')
        self.assertIn('Indicator combination study',embedded)
        self.assertNotIn('href="combinations.csv"',embedded)
        self.assertNotIn('href="calls.csv"',embedded)
        self.assertTrue((self.base/'report/combinations.csv').is_file())
        self.assertTrue((self.base/'report/calls.csv').read_text().count('BTC')==1)

    def test_missing_endpoint_remains_unobserved_without_invented_loss(self):
        self.tracker.record(snapshot(),1005)
        self.tracker.resolve(1095)
        group=self.tracker.summary()['cohorts']['model_plus_bucko']
        self.assertEqual(group['unobserved'],1)
        self.assertEqual(group['scored'],0)
        self.assertIsNone(group['success_rate'])

    def test_source_outcome_from_different_strike_cannot_be_used(self):
        import numpy as np
        self.feedback.issue('BTC','model',1000,110,111,.8,np.array([1.]))
        self.tracker.record(snapshot(),1005)
        self.feedback.observe(1059,112,1058)
        self.feedback.observe(1061,112,1060)
        self.tracker.resolve(1062)
        self.assertEqual(self.tracker.summary()['cohorts']['model_plus_bucko']['unobserved'],1)


if __name__=='__main__':
    unittest.main()
