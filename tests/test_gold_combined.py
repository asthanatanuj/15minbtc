import unittest
from btc15.gold_combined import EXTRA_NAMES, gold_context
from btc15.gold_movement import NAMES


class CombinedGoldTests(unittest.TestCase):
    def setup_data(self):
        book={i*60:dict(at=i*60,open=100+i*.1,close=100.05+i*.1,
                       high=100.2+i*.1,low=99.9+i*.1,volume=10) for i in range(310)}
        row=dict(decision_at=300*60,close_time=310*60,side='yes',features=[.49,.5,.01,.495])
        return row,book

    def test_underlying_excludes_current_and_future_bars(self):
        row,book=self.setup_data();before=gold_context(row,book)
        book[row['decision_at']]['close']=9999
        self.assertEqual(gold_context(row,book),before)
        self.assertEqual(len(before),len(NAMES)+len(EXTRA_NAMES))
        self.assertEqual(before[-1],60)

    def test_no_side_reverses_gold_direction_but_not_volatility(self):
        row,book=self.setup_data();yes=gold_context(row,book);no=gold_context(dict(row,side='no'),book)
        self.assertAlmostEqual(yes[0],-no[0]);self.assertEqual(yes[8],no[8])
        self.assertAlmostEqual(yes[-3]+no[-3],1)

    def test_unavailable_gold_is_not_interpolated(self):
        row,book=self.setup_data();del book[299*60]
        with self.assertRaises(ValueError):gold_context(row,book)


if __name__=='__main__':
    unittest.main()
