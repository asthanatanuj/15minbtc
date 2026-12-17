from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from btc15.features import FEATURE_NAMES
from btcdesk.settlement_pricing import INDEX, PRIOR, book_mid, fit_output
from btcdesk.settlement_retraining import forward_exits, publish_model, side_at_intent, simulate


def case(ident=1, at=100, side='UP', yes_bid=.39, yes_ask=.4, outcome=0):
    book = dict(yes_bid=yes_bid, yes_ask=yes_ask, no_bid=1-yes_ask, no_ask=1-yes_bid)
    cutoff = dict(book,quote_at=at-.2)
    quote = dict(book,ticker='KXBTC15M-test',strike=100,close_time=900,updated_at=at+1,
                 source='kalshi_rest',stale=False,yes_ask_size=500,no_ask_size=500,
                 yes_bid_size=500,no_bid_size=500)
    return dict(ticker=quote['ticker'], source_id=ident,side=side,strike=100,close_time=900,
                x=np.zeros(len(FEATURE_NAMES)),spot=101,cutoff_book=cutoff,quote=quote,at=at-.4,
                intent_at=at,attempted_at=at+1,mid=book_mid(book),actual_yes=outcome,
                label_at=905 if outcome is not None else None)


class PricingResearchTests(unittest.TestCase):
    def test_predecision_book_rejects_crossed_binary_complements(self):
        self.assertAlmostEqual(book_mid(dict(yes_bid=.57,yes_ask=.60,no_bid=.41,no_ask=.43)), .58)
        self.assertIsNone(book_mid(dict(yes_bid=.7,yes_ask=.8,no_bid=.5,no_ask=.6)))
        self.assertIsNone(book_mid(dict(yes_bid=float('nan'),yes_ask=.8,no_bid=.2,no_ask=.3)))

    def test_refitting_counts_one_market_once(self):
        values = np.zeros((4,len(PRIOR)))
        values[:,0] = [1.,1.,-1.,-1.]
        base = np.zeros(4)
        y, keys = np.array([1,1,0,1]), np.array(['a','a','b','c'])
        w = fit_output(base,values,y,keys)
        duplicated = np.array([0,1,0,1,2,3])
        np.testing.assert_allclose(w,fit_output(base[duplicated],values[duplicated],y[duplicated],keys[duplicated]))
        self.assertFalse(np.allclose(w,PRIOR))

    def test_unsettled_trade_charged_once_and_cannot_flip_in_same_market(self):
        rows = [case(outcome=None),case(2,160,'DOWN',outcome=None)]
        stats, decisions, _ = simulate(rows,[.8,.1],0,True)
        self.assertEqual((stats['entries'],stats['pending'],stats['settled'],stats['net']),(1,1,0,0))
        self.assertEqual(decisions[1]['reason'],'market_entry_limit')
        self.assertGreater(stats['pending_cost'],0)
        self.assertLessEqual(stats['pending_cost'],10)
        self.assertAlmostEqual(stats['cash'],300-stats['pending_cost'])

    def test_later_labels_and_execution_stress_do_not_reprice_the_intent(self):
        won = case(outcome=1)
        lost = case(outcome=0)
        for stress in (0,1,2):
            a, da, _ = simulate([won],[.7],stress,True)
            b, db, _ = simulate([lost],[.7],stress,True)
            self.assertEqual((a['entries'],a['cost'],da[0]['p_yes']),(b['entries'],b['cost'],db[0]['p_yes']))
            self.assertAlmostEqual(da[0]['price'],.4+stress/100)
            self.assertAlmostEqual(a['net']-b['net'],da[0]['quantity'])

    def test_independent_side_is_chosen_before_execution(self):
        row = case(side='UP',yes_bid=.79,yes_ask=.8)
        self.assertEqual(side_at_intent(row['cutoff_book'],.65),'DOWN')
        self.assertIsNone(side_at_intent(row['cutoff_book'],.795))
        row['side'] = 'DOWN'
        row['quote'].update(no_ask=.43, no_bid=.42,yes_ask=.58,yes_bid=.57)
        s, d, _ = simulate([row],[.65],0,True)
        self.assertEqual((s['entries'],d[0]['reason']),(0,'insufficient_edge_at_fill'))

    def test_later_reversal_requires_net_bid_above_both_hold_estimates(self):
        first = case()
        later = case(2,160,side='DOWN',yes_bid=.30,yes_ask=.31)
        later['spot'] = 99.
        later['x'][INDEX['return_3_bps']] = -1
        rows = [first,later]
        _, entries, _ = simulate(rows,[.7,.1],0,True)
        hold, _ = forward_exits(rows,entries,[.7,.4],[.7,.1],0,1.6)
        sell, _ = forward_exits(rows,entries,[.7,.2],[.7,.1],0,1.6)
        self.assertEqual((hold['exits'],sell['exits'],sell['sold_eventual_losers']),(0,1,1))
        self.assertGreater(sell['net'],hold['net'])

    def test_freeze_is_exclusive(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'model.json'
            publish_model(path,{'test':'first'})
            before = path.read_bytes()
            with self.assertRaises(FileExistsError):
                publish_model(path,{'test':'second'})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual([p.name for p in path.parent.iterdir()],['model.json'])


if __name__=='__main__':
    unittest.main()
