import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from btc15.resale_enrichment import ContextReader, EXTRA_FEATURES, extend_features, validation_score
from btc15.resale_train import FEATURES, build_samples, chronological_parts


class ResaleEnrichmentTests(unittest.TestCase):
    def test_historical_feed_lookup_never_uses_a_later_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'research.sqlite3'
            with sqlite3.connect(path) as database:
                database.execute('CREATE TABLE samples(source TEXT,event_at REAL,available_at REAL,payload TEXT)')
                database.executemany('INSERT INTO samples VALUES (?,?,?,?)',
                                     [('brti',99,99,json.dumps({'value':99})),('brti',100,101,json.dumps({'value':999}))])
            database.close()
            reader=ContextReader(path)
            try:
                self.assertEqual(reader.latest('brti',100,100)['value'],99)
                self.assertEqual(reader.latest('brti',100,101)['value'],999)
                self.assertIsNone(reader.latest('brti',110,110))
            finally:
                reader.database.close()

    def test_directional_inputs_reverse_for_no(self):
        micro=dict(book_imbalance_10=.3,microprice_offset_bps=.2,spread_bps=1,bid_depth_10_usd=100,ask_depth_10_usd=200)
        for horizon in (10,30,60):
            micro[f'flow_imbalance_{horizon}s']=.4
            micro[f'return_{horizon}s_bps']=2
        context=dict(distance=3,score=.8,p=.7,sigma=4,basis=2,micro=micro,
                     returns={horizon:(1,1) for horizon in (10,30,60)})
        sample=dict(side='yes',features=[.4,.41,.01,.405]+[0]*14)
        yes=extend_features(sample,context)['features'][len(FEATURES):]
        no=extend_features(dict(sample,side='no'),context)['features'][len(FEATURES):]
        self.assertEqual(len(yes),len(EXTRA_FEATURES))
        self.assertEqual(yes[0],-no[0])
        self.assertAlmostEqual(yes[2]+no[2],1)
        self.assertEqual(yes[-1],-no[-1])

    def test_slower_entry_uses_later_label_with_same_decision_features(self):
        def quote(at,bid):
            return dict(quote_at=at,received_at=at+.2,yes_bid=bid,yes_ask=bid+.01,no_bid=.98-bid,no_ask=1-bid)
        quotes=[quote(100,.59),quote(106,.6),quote(116,.61),quote(167,.65),quote(177,.7)]
        signal=dict(id=1,ticker='BTC',cutoff=60,observed_at=100.2,predicted_at=99,quote_at=100,
                    close_time=900,confidence=.7,side='yes')
        five=build_samples([signal],{'BTC':quotes})[0][0]
        fifteen=build_samples([signal],{'BTC':quotes},entry_delay=15)[0][0]
        self.assertEqual(five['features'],fifteen['features'])
        self.assertEqual(five['target_bid'],.65)
        self.assertEqual(fifteen['target_bid'],.7)

    def test_missing_validation_exit_is_preserved(self):
        samples=[]
        for day in range(10):
            for market in range(10):
                opened=day*86400+market*900
                samples.append(dict(ticker=f'{day}-{market}',decision_at=opened+60,close_time=opened+900,
                                    label_at=None if day==6 and market==0 else opened+130,
                                    target_bid=None if day==6 and market==0 else .6))
        _,validation,_=chronological_parts(samples,keep_missing=True)
        self.assertEqual(sum(row['target_bid'] is None for row in validation),1)

    def test_positive_profit_with_unknown_losses_or_failed_delay_does_not_pass(self):
        regular=dict(summary=dict(markets=30,net_if_all_missing_lose_stake=10),
                     daily={'day1':dict(net_if_all_missing_lose_stake=5),'day2':dict(net_if_all_missing_lose_stake=5)})
        slower=dict(summary=dict(net_if_all_missing_lose_stake=-1))
        self.assertEqual(validation_score(regular,slower),float('-inf'))
        slower['summary']['net_if_all_missing_lose_stake']=2
        self.assertEqual(validation_score(regular,slower),10)
        regular['summary']['net_if_all_missing_lose_stake']=-50
        self.assertEqual(validation_score(regular,slower),float('-inf'))
