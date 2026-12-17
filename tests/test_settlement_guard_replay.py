from unittest import TestCase
from unittest.mock import patch

from btcdesk import settlement_guard_replay as guard


class ReversalCheckTests(TestCase):
    def setUp(self):
        self.entry = dict(ticker='KXBTC15M-test', side='UP', strike=100, close_time=900)
        self.quote = dict(ticker=self.entry['ticker'], strike=100, close_time=900, source='kalshi_rest',
                          stale=False, updated_at=101, yes_bid=.40, yes_ask=.42, yes_bid_size=20)
        self.obs = dict(at=99, intent_at=100, attempted_at=101, quote=self.quote,
                        trend_inputs=dict(spot=99, returns_bps={'3m':-1}, values=[]))

    def check(self, stress=0):
        with patch.object(guard, 'probabilities', return_value=dict(raw_yes=.35, calibrated_yes=.37)):
            return guard.reversal_check({'model':{}}, self.entry, self.obs, 15, 2, stress)

    def test_full_exit_uses_bid_net_of_fee_and_rechecks_price_under_stress(self):
        self.assertEqual(self.check(), ('sell', 4000*15-guard.fee(4000,15)))
        self.assertEqual(self.check(2), ('hold_for_price', None))

    def test_depth_age_and_signal_latency(self):
        for change in (dict(yes_bid_size=14), dict(updated_at=99), dict(stale=True)):
            with self.subTest(change=change), patch.dict(self.quote, change):
                self.assertEqual(self.check(), ('unavailable', None))
        self.obs['attempted_at'] = 100.9
        self.assertEqual(self.check(), ('unavailable', None))

    def test_down_uses_no_bid_and_complement(self):
        self.entry['side'] = 'DOWN'
        self.obs['trend_inputs'].update(spot=101, returns_bps={'3m':1})
        self.quote.update(no_bid=.70,no_ask=.71,no_bid_size=15)
        self.assertEqual(self.check(), ('sell', 7000*15-guard.fee(7000,15)))

    def test_inside_buffer_or_no_adverse_momentum_holds(self):
        for spot, movement in ((99.99,-1),(99,1)):
            self.obs['trend_inputs'].update(spot=spot, returns_bps={'3m':movement})
            self.assertEqual(self.check(), ('hold', None))

    def test_forward_sell_stress_uses_actual_entry_and_official_payout(self):
        qty = guard.quantity_for_budget(5000)
        cost = (qty*5000+guard.fee(5000,qty))/guard.UNITS
        entry = dict(self.entry, at=50, source_id=1, attempted_at=52, actual_yes=0,
                     quote=dict(yes_ask=.50))
        later = dict(self.obs, ticker=entry['ticker'], close_time=900, source_id=2)
        later['quote'] = dict(self.quote, yes_bid_size=qty)
        with patch.object(guard,'probabilities',return_value=dict(raw_yes=.3,calibrated_yes=.31)):
            results, checks = guard.exit_comparison([later,entry],[dict(source_id=1,cost=cost,pnl=-cost)],
                                                    {'model':{}},2,1,actual_buys=True)
        proceeds = (qty*3900-guard.fee(3900,qty))/guard.UNITS
        self.assertAlmostEqual(results['net'], proceeds-cost)
        self.assertEqual(results['sold_eventual_losers'], 1)
        self.assertEqual(checks[0]['decision'], 'sell')
