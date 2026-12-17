import json
from pathlib import Path
import tempfile
import unittest

from btcdesk.bucko_tracker import Tracker
from btcdesk.combo_settlement import SettlementPaper, entry_quote, quantity_for_budget
from btcdesk.paper_control import entries_paused
from test_bucko_tracker import snapshot
from test_combo_paper import quote


class SettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root/'state'
        self.tracker = Tracker(self.state,self.root/'tracker')
        self.engine = SettlementPaper(self.state,self.root/'settlement','model',now=999)

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, *, side='UP', created=1000., mutate=None):
        s = snapshot(side=side)
        s['market']['close_time'] = 1800.
        s['strike_minute'].update(created_at=created,due_at=created+60)
        s['oracle']['bar_close_ts'] = created
        if mutate:
            mutate(s)
        self.assertTrue(self.tracker.record(s,created+5)[0])

    def enter(self, *, side='UP', ask=.5, depth=100):
        self.record(side=side)
        self.engine.tick(quote(1005,side=side,ask=ask,bid=ask-.01,depth=depth),1005)
        self.engine.tick(quote(1006,side=side,ask=ask,bid=ask-.01,depth=depth),1006)

    def trades(self):
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM trades ORDER BY id')]

    def official(self, result='yes', **changes):
        m = dict(ticker='BTC',floor_strike=100.,close_time=1800.,status='finalized',result=result)
        m.update(changes)
        return {'BTC':m}

    def test_budget_includes_fees_and_maximizes_whole_contracts(self):
        self.assertEqual(quantity_for_budget(8500),11)
        self.assertEqual(quantity_for_budget(5000),19)
        self.assertEqual(quantity_for_budget(0),0)
        self.enter(ask=.85)
        row = self.trades()[0]
        self.assertEqual((row['quantity'],row['entry_fee_units'],row['total_cost_units']),(11,982,94482))
        self.assertEqual(self.engine.summary(1006)['results']['cash'],290.5518)

    def test_entry_above_85c_is_skipped_without_waiting_for_a_cheaper_price(self):
        self.enter(ask=.851)
        self.engine.tick(quote(1007,ask=.50),1007)
        result = self.engine.summary(1007)['results']
        self.assertEqual(result['entries'],0)
        self.assertEqual(result['skip_reasons'],{'entry_above_85c':1})
        self.assertEqual(result['cash'],300.)

    def test_both_directions_hold_past_sixty_seconds_and_settle_with_entry_fees(self):
        for side,official in (('UP','yes'),('DOWN','no')):
            with self.subTest(side=side):
                if side=='DOWN':
                    self.tearDown()
                    self.setUp()
                self.enter(side=side)
                self.engine.tick(quote(1061,side=side,bid=.90,ask=.91),1061)
                self.engine.tick(quote(1799,side=side,bid=.10,ask=.11),1799)
                self.assertEqual(self.engine.summary(1799)['results']['open'],1)
                self.engine.tick({},1801,self.official(official))
                result = self.engine.summary(1801)['results']
                self.assertEqual((result['settled'],result['wins'],result['open']),(1,1,0))
                self.assertAlmostEqual(result['realized_pnl'],9.1675)
                self.assertAlmostEqual(result['cash'],309.1675)

    def test_official_loss_stays_in_ledger_and_is_not_a_sixty_second_label(self):
        self.enter()
        with self.tracker.connect() as db:
            db.execute("UPDATE cases SET state='scored',success=1")
        self.engine.tick({},1801,self.official('no'))
        self.engine.tick({},1802,self.official('no'))
        result = self.engine.summary(1802)['results']
        self.assertEqual((result['settled'],result['losses']),(1,1))
        self.assertAlmostEqual(result['realized_pnl'],-9.8325)
        self.assertAlmostEqual(result['cash'],290.1675)

    def test_missing_or_mismatched_settlement_keeps_open_cost_debited(self):
        self.enter()
        for changes in ({'status':'active'},{'ticker':'OTHER'},{'floor_strike':101.},
                        {'close_time':1801.},{'result':None}):
            self.engine.tick({},1801,self.official(**changes))
            self.assertEqual(self.engine.summary(1801)['results']['open'],1)
        self.engine.tick({},1802,{})
        result = self.engine.summary(1802)['results']
        self.assertAlmostEqual(result['open_cost'],9.8325)
        self.assertAlmostEqual(result['equity_floor'],290.1675)

    def test_multiple_calls_can_overlap_and_cash_is_conserved_after_restart(self):
        self.enter()
        self.record(created=1062.)
        self.engine.tick(quote(1067),1067)
        self.engine.tick(quote(1068),1068)
        result = self.engine.summary(1068)['results']
        self.assertEqual((result['entries'],result['open']),(2,2))
        self.assertAlmostEqual(result['cash'],280.335)
        resumed = SettlementPaper(self.state,self.root/'settlement','model',now=1070)
        resumed.tick(quote(1070),1070)
        self.assertEqual(resumed.started,999)
        self.assertEqual(resumed.summary(1070)['results']['cash'],result['cash'])
        self.assertEqual(resumed.summary(1070)['results']['entries'],2)
        resumed.tick({},1801,self.official())
        final = resumed.summary(1801)['results']
        self.assertAlmostEqual(final['cash'],300+final['realized_pnl'])

    def test_first_recorded_filters_are_frozen_and_strict_setup_is_not_required(self):
        def no_strict(s):
            s['signals'] = []
            s['oracle']['lean'] = 'MIXED / WAIT'
            s['oracle']['flow']['buy_30s'] = 5
        self.record(mutate=no_strict)
        self.engine.tick(quote(1005),1005)
        self.engine.tick(quote(1006),1006)
        self.assertEqual(self.engine.summary(1006)['results']['entries'],1)
        self.record(created=1062.,mutate=lambda s:s['supply_zones'].append(dict(level=105.,weakened=False)))
        self.engine.tick(quote(1067),1067)
        self.engine.tick(quote(1068),1068)
        result = self.engine.summary(1068)['results']
        self.assertEqual((result['captured_model_calls'],result['eligible_calls'],result['entries']),(2,1,1))

    def test_registration_excludes_history_and_late_future_calls_are_visible_skips(self):
        self.record()
        self.engine = SettlementPaper(self.state,self.root/'another','later-model',now=1001)
        self.engine.tick(quote(1005),1005)
        self.assertEqual(self.engine.summary(1005)['results']['captured_model_calls'],0)
        self.engine = SettlementPaper(self.state,self.root/'settlement','model',now=1100)
        self.engine.tick(quote(1100),1100)
        self.assertEqual(self.engine.summary(1100)['results']['skip_reasons'],{'call_seen_too_late':1})

    def test_entry_reaction_and_ten_second_window_are_enforced(self):
        self.record()
        self.engine.tick(quote(1005),1005)
        self.assertEqual(self.engine.summary(1005)['results']['entries'],0)
        self.engine.tick(quote(1011),1011)
        self.assertEqual(self.engine.summary(1011)['results']['skip_reasons'],{'entry_window_expired':1})

    def test_quote_quality_depth_identity_and_cash_gate_entries(self):
        trade=dict(ticker='BTC',side='UP',strike=100.,close_time=1800.,intent_at=1005.)
        for changed in ({'stale':True},{'updated_at':1004},{'ticker':'OTHER'},{'strike':101.},
                        {'close_time':1801.},{'yes_ask_size':18},{'yes_bid':.60}):
            with self.subTest(changed=changed):
                q=quote(1006)
                q.update(changed)
                self.assertIsNone(entry_quote(q,trade,1006)[0])
        self.record()
        with self.engine.connect() as db:
            db.execute('UPDATE runs SET cash_units=0')
        self.engine.tick(quote(1005),1005)
        self.engine.tick(quote(1006),1006)
        self.assertEqual(self.engine.summary(1006)['results']['skip_reasons'],{'insufficient_virtual_cash':1})

    def test_same_quote_depth_cannot_be_spent_twice(self):
        self.record()
        self.record(created=1000.1)
        self.engine.tick(quote(1005.1,depth=25),1005.1)
        self.engine.tick(quote(1006.1,depth=25),1006.1)
        result = self.engine.summary(1006.1)['results']
        self.assertEqual(result['entries'],1)
        self.assertEqual(result['skip_reasons'],{'displayed_size_already_used':1})

    def test_scheduled_cutoff_blocks_entries_but_drains_official_settlements(self):
        self.enter()
        (self.state/'paper-control.json').write_text(json.dumps({'stop_at':1050}),encoding='utf-8')
        self.record(created=1062.)
        self.engine.tick(quote(1067),1067)
        result=self.engine.summary(1067)
        self.assertEqual(result['health']['state'],'Finishing settlements')
        self.assertEqual(result['results']['entries'],1)
        self.engine.tick({},1801,self.official())
        self.assertEqual(self.engine.summary(1801)['health']['state'],'Stopped')

    def test_invalid_control_fails_closed_and_exports_are_auditable(self):
        (self.state/'paper-control.json').write_text('{}',encoding='utf-8')
        self.assertTrue(entries_paused(self.state,1006))
        (self.state/'paper-control.json').unlink()
        self.enter()
        result=self.engine.export(1006)
        self.assertEqual(result['results']['entries'],1)
        self.assertTrue((self.root/'settlement/trades.csv').is_file())
        report=(self.root/'settlement/report.html').read_text(encoding='utf-8')
        self.assertIn('hold to settlement',report)
        self.assertIn('$10 per call',report)
        self.assertFalse((self.state/'paper.sqlite3').exists())

    def test_stop_command_preserves_loss_and_exports_all_existing_tests(self):
        from unittest.mock import patch
        from btcdesk.paper_stop import stop_and_export
        from btcdesk.paths import Paths
        from btcdesk.combo_paper import PaperTest
        self.enter()
        old = PaperTest(self.state,self.root/'source/data/reports/combo-paper','model',now=999)
        paths = Paths(self.root,self.root/'source',self.state)
        with patch('btcdesk.paper_stop.public_market',return_value=self.official('no')['BTC']):
            result = stop_and_export(paths,wait_seconds=0)
        self.assertFalse(result['unresolved_positions'])
        self.assertEqual(len(result['paper_tests']),2)
        self.assertTrue((paths.source/'data/reports/paper-final/report.html').is_file())
        self.assertTrue(entries_paused(self.state))
        self.assertAlmostEqual(self.engine.summary()['results']['realized_pnl'],-9.8325)
        self.assertEqual(old.summary()['health']['state'],'Stopped')

    def test_scheduled_cutoff_also_blocks_the_website_paper_buy_action(self):
        from types import SimpleNamespace
        from btcdesk.runtime import Runtime
        (self.state/'paper-control.json').write_text(json.dumps({'stop_at':1050}),encoding='utf-8')
        runtime = Runtime.__new__(Runtime)
        runtime.paths = SimpleNamespace(state=self.state)
        runtime.demo = False
        with self.assertRaisesRegex(ValueError,'scheduled cutoff'):
            runtime.trade('buy',{})


if __name__=='__main__':
    unittest.main()
