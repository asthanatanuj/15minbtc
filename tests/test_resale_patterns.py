import unittest

from btc15.resale_patterns import TEST_START, VALIDATION_START, partition, replay


class ResalePatternTests(unittest.TestCase):
    def test_contracts_are_assigned_by_opening_not_decision_time(self):
        row=dict(close_time=TEST_START+850,exit_at=TEST_START+100)
        # Opened 50s before midnight: must be purged, not leak into test.
        self.assertIsNone(partition(row))
        row['close_time']=TEST_START+900
        self.assertEqual(partition(row),'historical_test')

    def test_label_receipt_purge_at_validation_boundary(self):
        row=dict(close_time=VALIDATION_START-1000,exit_at=VALIDATION_START-900)
        self.assertIsNone(partition(row))
        row['exit_at']-=1
        self.assertEqual(partition(row),'train')

    def row(self,minute,at,exit_at,*,side='yes',economical=True):
        return dict(ticker='BTC',minute=minute,side=side,decision_at=at,
                    exit_at=exit_at,close_time=1000,base=[.49,.5,.01],
                    stress=dict(net=1,exit_economical=economical))

    def test_replay_picks_one_side_and_blocks_overlap(self):
        rows=[self.row(60,100,170),self.row(60,100,170,side='no'),self.row(120,160,230)]
        result=replay(rows,[.8,.9,.9],.75)
        self.assertEqual(result['rows'],1)

    def test_nonexecuting_sale_blocks_until_close(self):
        rows=[self.row(60,100,170,economical=False),self.row(180,200,270)]
        self.assertEqual(replay(rows,[.9,.9],.75)['rows'],1)


if __name__=='__main__':
    unittest.main()
