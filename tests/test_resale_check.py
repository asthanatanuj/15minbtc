import unittest

from btc15.resale_check import evaluate, summarize


class ResaleCheckTests(unittest.TestCase):
    def quote(self, at, ask=.6, bid=.59):
        return dict(quote_at=at, received_at=at+.2, yes_ask=ask, yes_bid=bid,
                    no_bid=1-ask-.01, no_ask=1-bid)

    def signal(self, at=100, identifier=1):
        return dict(id=identifier,ticker='BTC',observed_at=at,cutoff=int(at//60)*60,
                    close_time=900,confidence=.85,side='yes')

    def test_uses_later_ask_and_later_bid_charges_both_fees(self):
        quotes=[self.quote(102,ask=.5,bid=.49),self.quote(106),self.quote(160,bid=.9,ask=.91),
                self.quote(167,bid=.65,ask=.66)]
        trades,_=evaluate([self.signal()],{'BTC':quotes},policy='confidence80',slippage=0)
        self.assertEqual(trades[0]['entry_ask'],.6)
        self.assertEqual(trades[0]['exit_bid'],.65)
        self.assertAlmostEqual(trades[0]['net'],.16)
        self.assertAlmostEqual(trades[0]['fees'],.64)

    def test_missing_exit_is_not_removed_or_reentered(self):
        quotes=[self.quote(106),self.quote(156)]
        trades,_=evaluate([self.signal(),self.signal(150,2)],{'BTC':quotes},policy='confidence80',slippage=0)
        result=summarize(trades)
        self.assertEqual(result['entries'],1)
        self.assertEqual(result['missing_exits'],1)
        self.assertLess(result['net_if_all_missing_lose_stake'],0)

    def test_price_filter_and_nonoverlap(self):
        quotes=[self.quote(106,ask=.95,bid=.94),self.quote(116),self.quote(167)]
        trades,_=evaluate([self.signal(),self.signal(110,2)],{'BTC':quotes},policy='confidence80',slippage=0)
        self.assertEqual(len(trades),1)
        trades,_=evaluate([self.signal()],{'BTC':quotes},policy='value80',slippage=0)
        self.assertEqual(trades,[])
