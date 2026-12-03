from dataclasses import replace
import unittest

from btc15.execution_research import Policy, replay, metrics, pooled_probability, probability_score
from btc15.paper import Settings


TICKER='KXBTC15M-test'


def forecast(**changes):
    return {'ticker':TICKER,'forecast_cutoff':100.,'forecast_created_at':102.,
            'close_time':400.,'p_yes':.85,'model_id':'issued',**changes}


def quote(at,ask=.7,**changes):
    return {'ticker':TICKER,'quote_at':at,'received_at':at,'yes_bid':ask-.01,'yes_ask':ask,
            'no_bid':1-ask-.01,'no_ask':1-ask,'fee':.02,'slippage':.01,**changes}


class ExecutionResearchTests(unittest.TestCase):
    def setUp(self):
        self.cfg=Settings(forecast_schedule='every_minute',max_entry_ask=.9)
        self.policy=Policy('value_last5',5)
        self.outcome=[{'ticker':TICKER,'actual_yes':1,'close_time':400.,'confirmed_at':401.}]

    def run_replay(self,quotes,forecasts=None,outcomes=None,delay=5,policy=None):
        return replay(forecasts or [forecast()],quotes,self.outcome if outcomes is None else outcomes,
                      self.cfg,policy or self.policy,delay,500.)

    def test_delay_requires_new_source_quote_before_deadline_and_budget_includes_gold(self):
        rows,d=self.run_replay([quote(103),quote(109,quote_at=107),quote(111)])
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['fill_at'],111)
        self.assertLessEqual(rows[0]['cost'],10)
        self.assertEqual(rows[0]['quantity'],13)
        self.assertEqual(rows[0]['win'],1)
        self.assertEqual(d['intents'],1)
        empty,d=self.run_replay([quote(103),quote(109,quote_at=107),quote(120)])
        self.assertEqual(empty,[])
        self.assertEqual(d['expired_without_fresh_quote'],1)

    def test_first_delayed_quote_revokes_edge_without_searching_for_later_good_price(self):
        rows,d=self.run_replay([quote(103),quote(109,.83),quote(111,.7)])
        self.assertEqual(rows,[])
        self.assertEqual(d['recheck_failed_edge'],1)

    def test_outcomes_never_affect_entry_selection_and_unknown_labels_do_not_count_as_losses(self):
        quotes=[quote(103),quote(109)]
        win,_=self.run_replay(quotes)
        loss,_=self.run_replay(quotes,outcomes=[{**self.outcome[0],'actual_yes':0}])
        unknown,_=self.run_replay(quotes,outcomes=[{**self.outcome[0],'confirmed_at':501}])
        for key in ('ticker','intent_at','fill_at','side','cost','quantity','confidence'):
            self.assertEqual(win[0][key],loss[0][key])
            self.assertEqual(win[0][key],unknown[0][key])
        self.assertGreater(win[0]['pnl'],0)
        self.assertLess(loss[0]['pnl'],0)
        self.assertEqual(metrics(unknown)['trades'],0)
        self.assertEqual(metrics(unknown)['unlabeled'],1)

    def test_error_margin_filters_value_without_raising_or_relabeling_probability(self):
        quotes=[quote(103,.78),quote(109,.78)]
        ordinary,_=self.run_replay(quotes)
        guarded,_=self.run_replay(quotes,policy=Policy('margin5_last5',5,.05))
        self.assertEqual(len(ordinary),1)
        self.assertEqual(guarded,[])
        self.assertEqual(ordinary[0]['confidence'],.85)

    def test_cached_future_and_wrong_venue_quotes_cannot_create_entry(self):
        for quotes in ([quote(103,quote_at=101),quote(109,quote_at=105)],
                       [quote(501)], [quote(103,ticker='PMUS:test'),quote(109,ticker='PMUS:test')]):
            with self.subTest(quotes=quotes):
                rows,_=self.run_replay(quotes)
                self.assertEqual(rows,[])

    def test_one_position_per_contract_and_late_intents_expire(self):
        fs=[forecast(),forecast(forecast_cutoff=160.,forecast_created_at=162.)]
        rows,d=self.run_replay([quote(103),quote(109),quote(163),quote(169)],forecasts=fs)
        self.assertEqual(len(rows),1)
        self.assertEqual(d['intents'],1)
        rows,d=self.run_replay([quote(119),quote(125)],forecasts=[forecast(forecast_created_at=118.)])
        self.assertEqual(rows,[])
        self.assertEqual(d['expired_without_fresh_quote'],1)

    def test_quote_conditioned_update_cannot_reverse_the_original_entry_intent(self):
        rows,d=replay([forecast()],[quote(103),quote(109)],self.outcome,self.cfg,self.policy,5,500.,
            probability=lambda f,q:.85 if q['received_at']<108 else .15)
        self.assertEqual(rows,[])
        self.assertEqual(d['recheck_failed_direction_changed'],1)

    def test_probability_pool_preserves_endpoints_and_weights_contracts_equally(self):
        f,q=forecast(),quote(103)
        self.assertAlmostEqual(pooled_probability(f,q,1.),f['p_yes'])
        self.assertAlmostEqual(pooled_probability(f,q,0.),(q['yes_bid']+q['yes_ask'])/2)
        middle=pooled_probability(f,q,.5)
        self.assertLess(middle,f['p_yes']);self.assertGreater(middle,q['yes_bid'])
        one=(f,q,1)
        two=(forecast(ticker='KXBTC15M-other'),quote(103),0)
        self.assertAlmostEqual(probability_score([one,two],.5)['equal_market_brier'],
            probability_score([one]*15+[two],.5)['equal_market_brier'])
