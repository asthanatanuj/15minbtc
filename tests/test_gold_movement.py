import unittest
from btc15.gold_movement import NAMES, feature_vector, samples


class GoldMovementTests(unittest.TestCase):
    def bars(self):
        return [dict(at=i*60,open=100+i*.1,high=101+i*.1,low=99+i*.1,close=100.1+i*.1,volume=10) for i in range(185)]

    def test_features_use_only_completed_context_and_all_named_fields(self):
        bars=self.bars();before=feature_vector(bars[:181]);bars[181]['close']=9999
        self.assertEqual(before,feature_vector(bars[:181]))
        self.assertEqual(len(before),len(NAMES))

    def test_session_gap_is_not_filled(self):
        bars=self.bars()[:181];bars[100]['at']+=1
        with self.assertRaises(ValueError):feature_vector(bars)

    def test_future_labels_are_price_direction_not_contract_settlement(self):
        rows=samples(self.bars())
        self.assertEqual(rows[0]['labels'],{120:2,180:2})
        self.assertTrue(all(row['at']<=182*60 for row in rows))


if __name__=='__main__':
    unittest.main()
