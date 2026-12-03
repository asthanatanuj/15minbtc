import unittest

from btc15.resale_train import FEATURES, build_samples, chronological_parts, features, resale_policy


class ResaleTrainingTests(unittest.TestCase):
    def quote(self, at, bid=.59, ask=.60):
        return dict(quote_at=at,received_at=at+.2,yes_bid=bid,yes_ask=ask,
                    no_bid=1-ask-.01,no_ask=1-bid)

    def signal(self):
        return dict(id=1,ticker='BTC',cutoff=60,observed_at=100.2,predicted_at=99,
                    quote_at=100,close_time=900,confidence=.7,side='yes')

    def samples(self, *, missing=False):
        quotes=[self.quote(100),self.quote(106)]
        if not missing:
            quotes.extend([self.quote(160,bid=.9,ask=.91),self.quote(167,bid=.65,ask=.66)])
        return build_samples([self.signal()],{'BTC':quotes})[0]

    def test_future_quotes_cannot_change_features(self):
        signal=self.signal()
        quotes=[self.quote(40),self.quote(70),self.quote(90),self.quote(100)]
        expected=features(signal,'yes',quotes,[quote['received_at'] for quote in quotes])
        quotes.append(self.quote(106,bid=.1,ask=.11))
        actual=features(signal,'yes',quotes,[quote['received_at'] for quote in quotes])
        self.assertEqual(expected,actual)
        self.assertEqual(len(actual),len(FEATURES))

    def test_target_is_later_bid_for_both_outcomes_without_80percent_gate(self):
        samples=self.samples()
        self.assertEqual(len(samples),2)
        self.assertAlmostEqual(samples[0]['target_bid'],.65)
        self.assertAlmostEqual(samples[1]['target_bid'],.33)
        self.assertEqual(samples[0]['features'][0],.59)
        self.assertGreaterEqual(samples[0]['label_at']-samples[0]['entry_at'],60)

    def test_duplicates_across_model_versions_do_not_inflate_samples(self):
        signal=self.signal()
        samples,_=build_samples([signal,dict(signal,id=2)],{'BTC':[self.quote(100),self.quote(106),self.quote(167)]})
        self.assertEqual(len(samples),2)

    def test_missing_label_is_retained_and_cost_is_not_hidden(self):
        samples=self.samples(missing=True)
        result=resale_policy(samples,[.9,.1])
        self.assertEqual(result['summary']['missing_exits'],1)
        self.assertLess(result['summary']['net_if_all_missing_lose_stake'],0)

    def test_trading_side_does_not_depend_on_actual_exit(self):
        samples=self.samples()
        first=resale_policy(samples,[.9,.1])['trades'][0]
        changed=[dict(sample,target_bid=.01 if sample['side']=='yes' else .98) for sample in samples]
        second=resale_policy(changed,[.9,.1])['trades'][0]
        self.assertEqual(first['side'],second['side'])
        self.assertEqual(first['quantity'],second['quantity'])
        self.assertGreater(first['net'],second['net'])

    def test_split_groups_markets_by_day_and_purges_labels(self):
        samples=[]
        for day in range(10):
            for market in range(10):
                opened=day*86400+market*900
                for side in ('yes','no'):
                    samples.append(dict(ticker=f'{day}-{market}',decision_at=opened+60,
                                        close_time=opened+900,label_at=opened+130,target_bid=.6,side=side))
        training,validation,testing=chronological_parts(samples)
        groups=[{row['ticker'] for row in partition} for partition in (training,validation,testing)]
        self.assertTrue(groups[0].isdisjoint(groups[1]))
        self.assertTrue(groups[1].isdisjoint(groups[2]))
        self.assertLess(max(row['label_at'] for row in training),min(row['decision_at'] for row in validation)-900)
