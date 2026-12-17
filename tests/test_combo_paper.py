import json
from pathlib import Path
import tempfile
import unittest

from btcdesk.bucko_tracker import Tracker
from btcdesk.combo_paper import PaperTest, fee, units, executable, render
from test_bucko_tracker import snapshot


def quote(at, *, side='UP', bid=.49, ask=.50, depth=100):
    up = side=='UP'
    return dict(ticker='BTC',strike=100.,close_time=1800.,source='kalshi_rest',stale=False,updated_at=at,
                yes_bid=bid if up else 1-ask,yes_ask=ask if up else 1-bid,
                no_bid=1-ask if up else bid,no_ask=1-bid if up else ask,
                yes_bid_size=depth,yes_ask_size=depth,no_bid_size=depth,no_ask_size=depth)


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.state=self.root/'state'
        self.tracker=Tracker(self.state,self.root/'tracker-report')
        self.engine=PaperTest(self.state,self.root/'paper-report','model',now=999)

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, side='UP', mutate=None):
        state=snapshot(side=side)
        state['market']['close_time']=1800.
        if mutate:mutate(state)
        self.assertTrue(self.tracker.record(state,1005)[0])

    def enter(self, side='UP'):
        self.record(side)
        self.engine.tick(quote(1005,side=side),1005)
        self.engine.tick(quote(1006,side=side),1006)

    def trades(self):
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM trades ORDER BY arm')]

    def test_current_taker_fees_use_centicent_precision(self):
        self.assertEqual(fee(5000),175)
        self.assertEqual(fee(2500),132)
        self.assertEqual(fee(2500,2),263)
        self.assertEqual(fee(0),0)
        self.assertEqual(fee(10000),0)

    def test_up_and_down_buy_ask_sell_bid_and_include_both_fees(self):
        for side in ('UP','DOWN'):
            with self.subTest(side=side):
                if side=='DOWN':
                    self.tearDown();self.setUp()
                self.enter(side)
                self.assertEqual({r['state'] for r in self.trades()},{'open'})
                self.engine.tick(quote(1060,side=side,bid=.60,ask=.61),1060)
                self.assertEqual({r['state'] for r in self.trades()},{'open'})
                self.engine.tick(quote(1061,side=side,bid=.60,ask=.61),1061)
                result=self.engine.summary(1061)
                for arm in result['arms'].values():
                    self.assertEqual(arm['completed'],1)
                    self.assertEqual(arm['timely_exits'],1)
                    self.assertAlmostEqual(arm['realized_pnl'],.0657)
                    self.assertAlmostEqual(arm['cash'],300.0657)
                    self.assertAlmostEqual(arm['stressed_realized_pnl'],.0455)

    def test_first_snapshot_not_later_chart_conditions_selects_combo(self):
        def block(state):state['supply_zones']=[dict(level=105.,weakened=False)]
        self.record(mutate=block)
        self.engine.tick(quote(1005),1005)
        self.engine.tick(quote(1006),1006)
        result=self.engine.summary(1006)
        self.assertEqual(result['arms']['combo']['signals'],0)
        self.assertEqual(result['arms']['model']['entries'],1)

    def test_only_three_filters_required_not_full_strict_strategy(self):
        def weak_context(state):
            state['signals']=[]
            state['oracle']['lean']='MIXED / WAIT'
            state['oracle']['chop']={'range_60s':1.,'efficiency_3m':.01}
            state['oracle']['flow']['buy_30s']=5
        self.record(mutate=weak_context)
        self.engine.tick(quote(1005),1005)
        self.engine.tick(quote(1006),1006)
        self.assertEqual(self.engine.summary(1006)['arms']['combo']['entries'],1)

    def test_pre_registration_calls_cannot_be_backfilled(self):
        self.record()
        later=PaperTest(self.state,self.root/'later','model',now=1001,hours=25)
        later.tick(quote(1005),1005)
        self.assertEqual(later.summary(1005)['captured_signals'],0)

    def test_repeated_ticks_and_restart_never_duplicate_or_reset_cash(self):
        self.enter()
        cash=self.engine.summary(1006)['arms']['combo']['cash']
        restarted=PaperTest(self.state,self.root/'paper-report','model',now=1010,hours=24.0)
        restarted.tick(quote(1010),1010)
        self.assertEqual(restarted.started,999)
        self.assertEqual(restarted.summary(1010)['arms']['combo']['cash'],cash)
        self.assertEqual(len(self.trades()),2)

    def test_stale_wrong_contract_missing_depth_and_crossed_books_skip_entries(self):
        cases=[{'stale':True},{'ticker':'OTHER'},{'strike':101},{'updated_at':1000},
               {'yes_ask_size':0},{'yes_bid':.60,'yes_ask':.50}]
        trade=dict(ticker='BTC',side='UP',strike=100.,close_time=1800.)
        for changed in cases:
            with self.subTest(changed=changed):
                q=quote(1006);q.update(changed)
                self.assertIsNone(executable(q,trade,1006,buy=True,after=1005)[0])
        self.record();self.engine.tick(quote(1005),1005)
        bad=quote(1006);bad['yes_ask_size']=0
        self.engine.tick(bad,1006)
        self.engine.tick(quote(1007,bid=.10,ask=.11),1007)
        combo=self.engine.summary(1007)['arms']['combo']
        self.assertEqual(combo['entries'],0)
        self.assertEqual(combo['cash'],300)
        self.assertEqual(combo['skipped'],1)

    def test_entry_latency_and_deadline_are_enforced(self):
        self.record();self.engine.tick(quote(1005),1005)
        self.assertEqual(self.engine.summary(1005)['arms']['combo']['entries'],0)
        self.engine.tick(quote(1011),1011)
        self.assertEqual(self.engine.summary(1011)['arms']['combo']['skip_reasons'],{'entry_window_expired':1})

    def test_missing_exit_remains_debited_and_zero_marked_until_real_exit(self):
        self.enter()
        self.engine.tick({},1067)
        combo=self.engine.summary(1067)['arms']['combo']
        self.assertEqual((combo['open'],combo['completed'],combo['missed_deadlines']),(1,0,1))
        self.assertAlmostEqual(combo['equity_conservative'],299.4825)
        self.assertEqual(combo['unmarked_positions'],1)
        self.engine.tick(quote(1070,bid=.40,ask=.41),1070)
        combo=self.engine.summary(1070)['arms']['combo']
        self.assertEqual(combo['late_exits'],1)
        self.assertAlmostEqual(combo['realized_pnl'],-.1343)

    def test_settlement_requires_official_result_not_underlying_strike_label(self):
        self.enter()
        self.engine.tick({},1801,{'BTC':dict(ticker='BTC',status='active',result='yes')})
        self.assertEqual(self.engine.summary(1801)['arms']['combo']['open'],1)
        self.engine.tick({},1802,{'BTC':dict(ticker='BTC',status='finalized',result='no')})
        combo=self.engine.summary(1802)['arms']['combo']
        self.assertEqual(combo['settlements'],1)
        self.assertEqual(combo['open'],0)
        self.assertAlmostEqual(combo['realized_pnl'],-.5175)

    def test_take_profit_uses_observed_bid_and_execution_latency(self):
        self.engine=PaperTest(self.state,self.root/'tp','model',now=999,exit_policy='tp10')
        self.enter()
        self.engine.tick(quote(1010,bid=.61,ask=.62),1010)
        self.assertEqual(self.engine.summary(1010)['arms']['combo']['completed'],0)
        self.engine.tick(quote(1011,bid=.59,ask=.60),1011)
        trades=[r for r in self.trades() if r['run_id']==self.engine.run_id]
        self.assertEqual({r['exit_reason'] for r in trades},{'take_profit_10c'})
        self.assertEqual({r['exit_price_units'] for r in trades},{5900})

    def test_stop_loss_can_be_selected_without_changing_default_time_policy(self):
        self.engine=PaperTest(self.state,self.root/'sl','model',now=999,exit_policy='tp10_sl10')
        self.enter()
        self.engine.tick(quote(1010,bid=.39,ask=.40),1010)
        self.engine.tick(quote(1011,bid=.38,ask=.39),1011)
        trades=[r for r in self.trades() if r['run_id']==self.engine.run_id]
        self.assertEqual({r['exit_reason'] for r in trades},{'stop_loss_10c'})

    def test_insufficient_cash_is_a_visible_skip(self):
        self.record()
        with self.engine.connect() as db:
            db.execute("UPDATE accounts SET cash_units=0 WHERE run_id=? AND arm='combo'",(self.engine.run_id,))
        self.engine.tick(quote(1005),1005);self.engine.tick(quote(1006),1006)
        self.assertEqual(self.engine.summary(1006)['arms']['combo']['skip_reasons'],{'insufficient_virtual_cash':1})

    def test_deadline_too_near_market_close_is_skipped_before_entry(self):
        def near_close(state):
            state['market']['close_time']=1064
            state['strike_minute']['close_time']=1064
        self.record(mutate=near_close)
        self.engine.tick(quote(1005),1005)
        self.assertEqual(self.engine.summary(1005)['arms']['combo']['skip_reasons'],{'deadline_too_close_to_market_close':1})

    def test_prediction_success_does_not_imply_positive_trading_pnl(self):
        self.enter()
        with self.tracker.connect() as db:
            db.execute("UPDATE cases SET state='scored',success=1 WHERE ticker='BTC'")
        self.engine.tick(quote(1061,bid=.40,ask=.41),1061)
        row=self.engine.summary(1061)['arms']['combo']
        self.assertEqual(row['prediction_rate'],1.)
        self.assertLess(row['realized_pnl'],0)

    def test_unexitable_position_prevents_a_second_entry_in_the_same_account(self):
        self.enter()
        state=snapshot()
        state['market']['close_time']=1800.
        state['strike_minute'].update(created_at=1062.,due_at=1122.)
        state['oracle']['bar_close_ts']=1060.
        self.assertTrue(self.tracker.record(state,1065)[0])
        self.engine.tick({},1065)
        q=quote(1066);q['yes_bid_size']=0
        self.engine.tick(q,1066)
        for row in self.engine.summary(1066)['arms'].values():
            self.assertEqual(row['entries'],1)
            self.assertEqual(row['open'],1)
            self.assertEqual(row['skip_reasons'],{'previous_position_still_open':1})
            self.assertAlmostEqual(row['cash'],299.4825)

    def test_report_and_csv_export_and_manual_account_is_untouched(self):
        self.enter()
        result=self.engine.export(1006)
        self.assertIn('Combo paper trading test',render(result))
        self.assertIn('Net realized P&amp;L',(self.root/'paper-report/report.html').read_text(encoding='utf-8'))
        self.assertTrue((self.root/'paper-report/trades.csv').is_file())
        self.assertFalse((self.state/'paper.sqlite3').exists())

    def test_shared_cutoff_stops_new_entries_and_preserves_open_positions(self):
        self.enter()
        (self.state/'paper-control.json').write_text(json.dumps({'stop_at':1050}),encoding='utf-8')
        self.engine.tick({},1051)
        self.assertEqual(self.engine.summary(1051)['health']['state'],'Finishing settlements')
        self.engine.tick({},1801,{'BTC':dict(ticker='BTC',status='finalized',result='yes')})
        self.assertEqual(self.engine.summary(1801)['health']['state'],'Stopped')
        for arm in self.engine.summary(1801)['arms'].values():
            self.assertEqual(arm['open'],0)
            self.assertEqual(arm['settlements'],1)


if __name__=='__main__':
    unittest.main()
