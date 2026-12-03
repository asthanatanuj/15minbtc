import unittest
from btc15.gold_compare import policy, vector


class GoldComparisonTests(unittest.TestCase):
    def row(self,at=100,missing=False):
        return dict(ticker='gold',decision_at=at,close_time=900,side='yes',ask=.5,bid=.49,
                    delayed_ask=.6,future_bid=None if missing else .7,exit_at=at+120,features=[.49,.5,.01])

    def test_features_ignore_future_candle(self):
        book={60:dict(yb=.4,ya=.41,volume=10,oi=20),120:dict(yb=.5,ya=.51,volume=11,oi=22),180:dict(yb=.9,ya=.91,volume=999,oi=999)}
        old=vector(book,120,'yes',900);book[180]['yb']=.1
        self.assertEqual(vector(book,120,'yes',900),old)
        self.assertAlmostEqual(old[5],.1)
        self.assertAlmostEqual(old[-2],__import__('math').log1p(11))

    def test_policy_uses_ask_not_bid_and_delay_worsens_entry(self):
        immediate=policy([self.row()],[[.1,0,.9]],.8)
        delayed=policy([self.row()],[[.1,0,.9]],.8,delay=True)
        self.assertEqual(immediate['entries'],1)
        self.assertLess(delayed['net'],immediate['net'])
        self.assertEqual(policy([self.row()],[[.3,0,.7]],.8)['entries'],0)

    def test_unknown_exit_blocks_reentry_and_charges_stake_bound(self):
        result=policy([self.row(missing=True),self.row(at=300)],[[.1,0,.9],[.1,0,.9]],.8)
        self.assertEqual(result['entries'],1)
        self.assertEqual(result['missing_exits'],1)
        self.assertLess(result['net'],0)


if __name__=='__main__':
    unittest.main()
