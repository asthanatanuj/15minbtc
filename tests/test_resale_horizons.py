import unittest

from btc15.resale_horizons import holding_summary, labels_for_entry, profit_policy


def quote(at,bid=.49):
    return dict(ticker='BTC',quote_at=at,received_at=at+.2,
                yes_bid=bid,yes_ask=bid+.01,no_bid=.99-bid,no_ask=1-bid)


class ResaleHorizonTests(unittest.TestCase):
    def test_labels_use_first_quote_at_each_horizon_not_best_future_price(self):
        book=[quote(100),quote(131,.55),quote(135,.9),quote(161,.6),quote(221,.65),quote(281,.7)]
        labels=labels_for_entry(book,[q['received_at'] for q in book],book[0],900,'yes',1000)
        self.assertEqual([labels[h]['exit_bid'] for h in (30,60,120,180)],[.55,.6,.65,.7])

    def test_expiry_and_missing_quotes_are_distinct(self):
        entry=quote(100)
        labels=labels_for_entry([entry],[entry['received_at']],entry,250,'yes',1000)
        self.assertTrue(labels[60]['eligible'])
        self.assertTrue(labels[60]['missing'])
        self.assertFalse(labels[180]['eligible'])

    def row(self,*,missing=False,economical=True,at=100):
        label=dict(eligible=True,missing=missing)
        if not missing:
            label.update(net=1,exit_economical=economical,exit_at=at+60)
        return dict(ticker='BTC',minute=int(at//60)*60,side='yes',decision_at=at,entry_at=at+5,
                    entry_ask=.5,entry_bid=.49,entry_cost=9.54,close_time=900,features=[.49,.5,.01],
                    labels={60:label})

    def test_missing_exit_is_not_silently_dropped_from_comparison(self):
        result=holding_summary([self.row(),self.row(missing=True)],60)
        self.assertEqual(result['missing'],1)
        self.assertAlmostEqual(result['mean_net_zero_recovery_bound'],(1-9.54)/2)

    def test_missing_exit_blocks_reentry_until_close(self):
        rows=[self.row(missing=True),self.row(at=200)]
        result=profit_policy(rows,[1,1],60)
        self.assertEqual(result['entries'],1)
        self.assertEqual(result['missing_exits'],1)
        self.assertAlmostEqual(result['net_zero_recovery_bound'],-9.54)

    def test_nonpositive_prediction_means_no_trade(self):
        self.assertEqual(profit_policy([self.row()],[0],60)['entries'],0)
        self.assertEqual(profit_policy([self.row()],[-1],60)['entries'],0)


if __name__=='__main__':
    unittest.main()
