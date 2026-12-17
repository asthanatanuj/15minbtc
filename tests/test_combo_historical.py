import unittest
from btcdesk.combo_historical import select_calls,qualifies,summary


class HistoricalComboTests(unittest.TestCase):
    def test_call_spacing_is_chosen_without_labels_or_filters(self):
        data={'at':[1000,1005,1055,1060,1065,1120], 'close':[1200]*6}
        self.assertEqual(select_calls(data),[0,3,5])

    def test_no_call_can_expire_after_market_close(self):
        self.assertEqual(select_calls({'at':[1141], 'close':[1200]}),[])

    def test_three_filter_rule_is_symmetric_and_requires_bias(self):
        for sign in (-1,1):
            o=dict(dirs=[sign,sign,-sign,sign],fresh_up=False,fresh_down=False)
            self.assertTrue(qualifies(o,sign==1))
            o['dirs'][3]=-sign
            self.assertFalse(qualifies(o,sign==1))

    def test_fresh_opposing_zone_blocks_matching_trend(self):
        self.assertFalse(qualifies(dict(dirs=[1]*4,fresh_up=True,fresh_down=False),True))

    def test_accuracy_counts_real_outcomes_with_market_counts(self):
        result=summary([dict(correct=1,current_correct=1,close=1200),dict(correct=0,current_correct=1,close=1200)])
        self.assertEqual(result['calls'],2)
        self.assertEqual(result['markets'],1)
        self.assertEqual(result['accuracy'],.5)


if __name__=='__main__':unittest.main()
