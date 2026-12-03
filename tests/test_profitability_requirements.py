"""Checks that the financial audit cannot manufacture accuracy or cheap entries."""
import unittest

from btc15.profitability_requirements import economics, first_confident, labeled, quote_gates


class ProfitabilityRequirementsTests(unittest.TestCase):
    def test_trade_accuracy_is_not_size_weighted_break_even(self):
        r = economics([dict(quantity=1, cost=.8, confidence=.9, win=1),
                       dict(quantity=9, cost=7.2, confidence=.9, win=0)])
        self.assertEqual(r['trade_win_rate'], .5)
        self.assertEqual(r['contract_weighted_outcome'], .1)
        self.assertEqual(r['contract_weighted_break_even'], .8)
        self.assertAlmostEqual(r['net'], -7)
        self.assertAlmostEqual(r['forecast_expected_net']-r['forecast_minus_realized_payout'], r['net'])

    def test_invalid_positions_do_not_become_results(self):
        with self.assertRaises(ValueError):
            economics([dict(quantity=0, cost=0, confidence=.8, win=1)])
        with self.assertRaises(ValueError):
            economics([dict(quantity=1, cost=.7, confidence=float('nan'), win=1)])
        self.assertEqual(economics([])['trades'], 0)

    def test_only_matching_already_confirmed_settlements_are_scored(self):
        rows = [dict(ticker=t, close_time=100, created_at=90) for t in ['a', 'b', 'c', 'd']]
        labels = [dict(ticker='a', close_time=100, confirmed_at=101, actual_yes=1),
                  dict(ticker='b', close_time=100, confirmed_at=200, actual_yes=1),
                  dict(ticker='c', close_time=101, confirmed_at=102, actual_yes=0),
                  dict(ticker='d', close_time=100, confirmed_at=101, actual_yes=None)]
        self.assertEqual([r['ticker'] for r in labeled(rows, labels, 150, 'created_at')], ['a'])

    def test_first_80_does_not_pick_the_later_correct_direction(self):
        rows = [dict(ticker='a', created_at=1, p_yes=.7, actual_yes=0),
                dict(ticker='a', created_at=2, p_yes=.82, actual_yes=0),
                dict(ticker='a', created_at=3, p_yes=.1, actual_yes=0)]
        r = first_confident(list(reversed(rows)))
        self.assertEqual(r['markets'], 1)
        self.assertEqual(r['correct'], 0)
        self.assertAlmostEqual(r['mean_forecast'], .82)

    def test_quote_funnel_requires_after_cost_value(self):
        cfg = dict(confidence_threshold=.8, max_entry_ask=.9, max_spread=.05,
                   fee_per_contract=.02, slippage_per_contract=.01, minimum_edge=.03)
        row = dict(ticker='a', cutoff=100, source_created=102, quote_at=103,
                   received_at=104, observed=105, close_time=300, p_yes=.8,
                   yes_bid=.79, yes_ask=.8, no_bid=.19, no_ask=.2)
        r = quote_gates([row, {**row, 'quote_at': 104, 'received_at': 105}], cfg)
        self.assertEqual(r['stages']['price_cap'], dict(snapshots=2, markets=1))
        self.assertEqual(r['stages']['estimated_value']['markets'], 0)
        row.update(yes_ask=.74, yes_bid=.73)
        self.assertEqual(quote_gates([row], cfg)['stages']['last_five_minutes']['markets'], 1)

    def test_pre_prediction_quote_cannot_create_apparent_lead(self):
        with self.assertRaises(ValueError):
            quote_gates([dict(cutoff=100, source_created=104, quote_at=103,
                              received_at=104, observed=105, close_time=300)], {})


if __name__ == '__main__':
    unittest.main()
