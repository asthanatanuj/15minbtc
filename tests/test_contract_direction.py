import unittest
import numpy as np
from btc15.contract_direction import candle_rows, direction, probabilities
from btc15.direction_view import fresh


class Model:
    classes_=np.array([0,2])
    def predict_proba(self,x):
        return np.tile([.1,.9],(len(x),1))


class DirectionTests(unittest.TestCase):
    def test_three_directions_include_zero_and_float_noise(self):
        self.assertEqual([direction(v) for v in [-.01,-1e-12,0,1e-12,.01]],[0,1,1,1,2])

    def test_probabilities_keep_class_order_and_temperature_softens(self):
        raw=probabilities(Model(),[[1]])[0];soft=probabilities(Model(),[[1]],2)[0]
        self.assertAlmostEqual(raw.sum(),1)
        self.assertEqual(raw.argmax(),2)
        self.assertLess(soft.max(),raw.max())

    def test_historical_labels_use_exact_future_close_not_candle_high(self):
        candles=[]
        for at,bid in [(60,.4),(120,.3),(180,.5),(240,.2)]:
            candles.append(dict(end_period_ts=at,yes_bid=dict(close_dollars=str(bid),high_dollars='.99'),
                                yes_ask=dict(close_dollars=str(bid+.01))))
        rows=candle_rows(dict(markets=[dict(ticker='BTC',close_time=900,candlesticks=candles)]))
        row=next(r for r in rows if r['decision_at']==60 and r['features'][0]==.4)
        self.assertAlmostEqual(row['deltas'][120],.1)
        self.assertAlmostEqual(row['deltas'][180],-.2)
        self.assertEqual(row['features'][-3:],[0,0,1])
        self.assertEqual(row['partition'],'train')

    def test_stale_or_future_quotes_are_hidden(self):
        row=dict(quote_at=100,decision_at=101,close_time=900)
        self.assertTrue(fresh(row,105))
        self.assertFalse(fresh(row,111))
        self.assertFalse(fresh(row,99))
        self.assertFalse(fresh(dict(row,error='disconnected'),105))


if __name__=='__main__':
    unittest.main()
