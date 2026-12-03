import unittest

from btc15.resale_opportunities import minute_pairs, round_trip
from btc15.resale_projection import display_state


def quote(at,bid=.49):
    return dict(ticker='BTC',quote_at=at,received_at=at+.2,
                yes_bid=bid,yes_ask=bid+.01,no_bid=.99-bid,no_ask=1-bid)


class ResaleOpportunityTests(unittest.TestCase):
    def test_correct_margin_includes_slippage_and_both_rounded_fees(self):
        self.assertLess(round_trip(.5,.57)['net_per_contract'],.02)
        self.assertGreaterEqual(round_trip(.5,.58)['net_per_contract'],.02)
        self.assertLess(round_trip(.05,.11)['net_per_contract'],.02)
        self.assertGreaterEqual(round_trip(.05,.12)['net_per_contract'],.02)

    def test_winner_arithmetic(self):
        result=round_trip(.024,.7)
        self.assertEqual(result['quantity'],219)
        self.assertAlmostEqual(result['net'],136.73)

    def test_spread_is_not_charged_twice(self):
        result=round_trip(.5,.56)
        self.assertAlmostEqual(result['net'],0)

    def test_uneconomical_sale_is_flagged_and_bounded_not_fabricated(self):
        result=round_trip(.007,.001)
        self.assertFalse(result['exit_economical'])
        self.assertEqual(result['net_proceeds'],0)
        self.assertEqual(result['net'],-result['cost'])

    def test_census_uses_first_exit_not_best_future_bid(self):
        rows,counts=minute_pairs([quote(120),quote(126),quote(187,.55),quote(192,.9)],900,as_of=1000)
        pair=next(r for r in rows if r['side']=='yes' and r['minute']==120)
        self.assertEqual(pair['exit_bid'],.55)
        self.assertEqual(pair['entry_at'],126.2)

    def test_missing_exits_are_counted_not_invented(self):
        rows,counts=minute_pairs([quote(120),quote(126)],900,as_of=1000)
        self.assertEqual(rows,[])
        self.assertEqual(counts['missing_exit_minutes'],1)

    def test_stale_or_future_projection_never_gets_active_color(self):
        snapshot=dict(decision_at=100,close_time=900,quote_age=1)
        self.assertTrue(display_state(snapshot,120)[0])
        self.assertFalse(display_state(snapshot,190)[0])
        self.assertFalse(display_state(snapshot,99)[0])
        self.assertFalse(display_state(dict(snapshot,quote_age=11),120)[0])
        self.assertFalse(display_state(dict(snapshot,checked_at=100),120)[0])


if __name__=='__main__':
    unittest.main()
