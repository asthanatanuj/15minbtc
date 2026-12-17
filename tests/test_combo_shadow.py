import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from btcdesk.bucko_tracker import Tracker
from btcdesk.combo_shadow import ShadowStudy, metrics
from btcdesk.paper_stop import stop_and_export
from btcdesk.paths import Paths
from test_bucko_tracker import snapshot
from test_combo_paper import quote


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.state=self.root/'state'
        self.output=self.root/'source/data/reports/combo-shadow'
        self.tracker=Tracker(self.state,self.root/'tracker')
        self.study=ShadowStudy(self.state,self.output,'model',now=999)

    def tearDown(self):
        self.tmp.cleanup()

    def record(self,created=1000.,*,side='UP',lean=True,ticker='BTC'):
        s=snapshot(side=side)
        s['strike_minute'].update(created_at=created,due_at=created+60,ticker=ticker)
        s['market'].update(ticker=ticker,close_time=1800.)
        s['oracle']['bar_close_ts']=created
        if not lean:
            s['oracle']['lean']='MIXED / WAIT'
        self.assertTrue(self.tracker.record(s,created+5)[0])
        return s

    def enter(self,created=1000.,*,side='UP',lean=True,ticker='BTC',ask=.5):
        self.record(created,side=side,lean=lean,ticker=ticker)
        q=quote(created+5,side=side,ask=ask,bid=ask-.01)
        q['ticker']=ticker
        self.study.tick(q,created+5)
        q['updated_at']=created+6
        self.study.tick(q,created+6)

    def results(self,now=1200):
        return {k:e.summary(now)['results'] for k,e in self.study.engines.items()}

    def official(self,result='yes'):
        return {'BTC':dict(ticker='BTC',floor_strike=100.,close_time=1800.,status='finalized',result=result)}

    def test_shared_start_independent_accounts_and_original_ledger_untouched(self):
        self.assertEqual({e.started for e in self.study.engines.values()},{999})
        self.enter()
        self.assertEqual({r['entries'] for r in self.results().values()},{1})
        self.assertEqual({r['cash'] for r in self.results().values()},{290.1675})
        self.assertFalse((self.state/'combo-settlement.sqlite3').exists())
        self.assertFalse((self.state/'paper.sqlite3').exists())
        self.assertEqual(len({e.run_id for e in self.study.engines.values()}),3)

    def test_cap_counts_filled_entries_per_market_across_both_directions(self):
        self.enter()
        self.enter(1062,side='DOWN')
        self.enter(1124)
        r=self.results()
        self.assertEqual(r['control']['entries'],3)
        self.assertEqual(r['max_two']['entries'],2)
        self.assertEqual(r['max_two']['skip_reasons'],{'market_entry_limit':1})
        self.assertEqual(r['lean_agreement']['entries'],3)
        self.enter(1186,ticker='OTHER')
        self.assertEqual(self.results(1192)['max_two']['entries'],3)

    def test_rejected_expensive_orders_do_not_use_the_two_entry_allowance(self):
        self.enter(ask=.90)
        self.enter(1062)
        self.enter(1124)
        self.enter(1186)
        r=self.results(1192)['max_two']
        self.assertEqual(r['entries'],2)
        self.assertEqual(r['skip_reasons'],{'entry_above_85c':1,'market_entry_limit':1})

    def test_lean_is_frozen_at_first_observation_and_only_lean_arm_filters_it(self):
        s=self.record(lean=False)
        self.study.tick(quote(1005),1005)
        s['oracle']['lean']='BULLISH'
        self.assertFalse(self.tracker.record(s,1006)[0])
        self.study.tick(quote(1006),1006)
        r=self.results()
        self.assertEqual(r['control']['entries'],1)
        self.assertEqual(r['max_two']['entries'],1)
        self.assertEqual(r['lean_agreement']['entries'],0)
        self.assertEqual(r['lean_agreement']['skip_reasons'],{'chart_lean_disagrees':1})

    def test_down_calls_require_bearish_lean_and_buy_the_no_quote(self):
        self.enter(side='DOWN')
        self.enter(1062,side='DOWN',lean=False)
        r=self.results()
        self.assertEqual(r['control']['entries'],2)
        self.assertEqual(r['lean_agreement']['entries'],1)
        self.assertEqual(r['lean_agreement']['skip_reasons'],{'chart_lean_disagrees':1})

    def test_source_snapshots_are_not_seen_before_their_observation_time(self):
        self.record()
        self.study.tick(quote(1004),1004)
        self.assertEqual({r['captured_model_calls'] for r in self.results().values()},{0})
        self.study.tick(quote(1005),1005)
        self.study.tick(quote(1006),1006)
        self.assertEqual({r['entries'] for r in self.results().values()},{1})

    def test_one_frozen_source_batch_prevents_between_arm_input_races(self):
        self.record()
        original=self.study.engines['control'].tick
        def first(*args,**kwargs):
            original(*args,**kwargs)
            self.record(1000.1)
        with patch.object(self.study.engines['control'],'tick',side_effect=first):
            self.study.tick(quote(1005.2),1005.2)
        self.assertEqual({r['captured_model_calls'] for r in self.results().values()},{1})
        self.study.tick(quote(1006.2),1006.2)
        self.assertEqual({r['captured_model_calls'] for r in self.results().values()},{2})

    def test_pre_registration_history_excluded_and_restart_keeps_common_clock(self):
        self.record()
        with tempfile.TemporaryDirectory() as folder:
            fresh_state=Path(folder)/'state'
            tracker=Tracker(fresh_state,Path(folder)/'tracker')
            historical=snapshot()
            historical['market']['close_time']=1800.
            self.assertTrue(tracker.record(historical,1005)[0])
            later=ShadowStudy(fresh_state,Path(folder)/'study','model',now=1006)
            later.tick(quote(1007),1007)
            self.assertEqual({e.summary(1007)['results']['captured_model_calls'] for e in later.engines.values()},{0})
        self.study.tick(quote(1005),1005)
        self.study.tick(quote(1006),1006)
        cash={k:v['cash'] for k,v in self.results().items()}
        resumed=ShadowStudy(self.state,self.output,'model',now=1300)
        resumed.tick(quote(1300),1300)
        self.assertEqual(resumed.metadata['registered_at'],999)
        self.assertEqual({k:e.summary(1300)['results']['cash'] for k,e in resumed.engines.items()},cash)
        self.assertEqual({e.summary(1300)['results']['entries'] for e in resumed.engines.values()},{1})

    def test_each_account_enforces_its_own_cash_without_affecting_other_accounts(self):
        control=self.study.engines['control']
        with control.connect() as db:
            db.execute('UPDATE runs SET cash_units=0 WHERE id=?',(control.run_id,))
        self.enter()
        r=self.results()
        self.assertEqual(r['control']['skip_reasons'],{'insufficient_virtual_cash':1})
        self.assertEqual(r['max_two']['entries'],1)
        self.assertEqual(r['lean_agreement']['entries'],1)

    def test_winners_skipped_are_compared_only_after_official_settlement(self):
        self.enter(lean=False)
        self.enter(1062)
        self.enter(1124)
        before=self.study.export(1130)
        self.assertEqual(before['arms']['max_two']['matched_rule_skips_with_settlement'],0)
        self.study.tick({},1801,self.official())
        result=self.study.export(1801)
        for name in ('max_two','lean_agreement'):
            self.assertEqual(result['arms'][name]['baseline_winners_skipped'],1)
            self.assertEqual(result['arms'][name]['baseline_losers_avoided'],0)
        self.assertTrue((self.output/'comparison.csv').is_file())
        self.assertTrue((self.output/'max-two/trades.csv').is_file())

    def test_losers_avoided_and_drawdown_remain_visible(self):
        self.enter(lean=False)
        self.enter(1062)
        self.enter(1124)
        self.study.tick({},1801,self.official('no'))
        result=self.study.export(1801)
        self.assertAlmostEqual(result['arms']['control']['realized_pnl'],-29.4975)
        for name in ('max_two','lean_agreement'):
            self.assertEqual(result['arms'][name]['baseline_losers_avoided'],1)
            self.assertAlmostEqual(result['arms'][name]['realized_pnl'],-19.665)
            self.assertAlmostEqual(result['arms'][name]['max_settled_pnl_drawdown'],19.665)

    def test_drawdown_groups_same_market_settlements_and_tracks_open_exposure(self):
        rows=[]
        for i,(ticker,pnl,settled) in enumerate((('A',100000,100),('A',50000,100),('B',-100000,200),('B',10000,200)),1):
            rows.append(dict(id=i,ticker=ticker,entry_at=i,total_cost_units=10000,state='settled',settlement_at=settled,pnl_units=pnl))
        r=metrics(rows)
        self.assertEqual(r['max_settled_pnl_drawdown'],9)
        self.assertEqual(r['worst_settled_market_net'],-9)
        self.assertEqual(r['peak_open_entry_cost'],4)

    def test_scheduled_stop_includes_all_shadow_ledgers_and_comparison(self):
        self.enter()
        paths=Paths(self.root,self.root/'source',self.state)
        with patch('btcdesk.paper_stop.public_market',return_value=self.official('no')['BTC']):
            result=stop_and_export(paths,wait_seconds=0)
        self.assertFalse(result['unresolved_positions'])
        self.assertEqual(len(result['paper_tests']),4)
        final=json.loads((self.output/'summary.json').read_text())
        self.assertEqual(final['health']['state'],'Stopped')
        self.assertEqual({r['losses'] for r in final['arms'].values()},{1})
        self.assertEqual({r['open'] for r in final['arms'].values()},{0})


if __name__=='__main__':
    unittest.main()
