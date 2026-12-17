from pathlib import Path
import tempfile
import unittest

import numpy as np

from btc15.strike_minute import (CallFeedback, RAW_NAMES, endpoint_result,
                                feature_row, NAMES, raw_window_features)
from btc15.features import FEATURE_NAMES


class StrikeMinuteTests(unittest.TestCase):
    def test_endpoint_equality_is_up_and_down_requires_below(self):
        self.assertTrue(endpoint_result(100,100,'UP'))
        self.assertFalse(endpoint_result(100,100,'DOWN'))
        self.assertTrue(endpoint_result(99,100,'DOWN'))

    def test_earlier_touch_does_not_turn_later_failed_call_into_win(self):
        with tempfile.TemporaryDirectory() as tmp:
            feedback=CallFeedback(Path(tmp)/'feedback.sqlite3')
            feedback.issue('BTC','v1',1000,100,101,.8,np.array([1,np.nan]))
            feedback.observe(1010,105,1009)
            feedback.observe(1059,99,1058)
            feedback.observe(1061,110,1060)
            status=feedback.status()
            self.assertEqual(status['scored'],1)
            self.assertEqual(status['wins'],0)
            self.assertEqual(status['last']['outcome_price'],99)

    def test_repeated_refreshes_and_restart_preserve_first_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'feedback.sqlite3'
            f=CallFeedback(path)
            first=f.issue('BTC','v1',1000,100,101,.8,np.array([1.]))
            restarted=CallFeedback(path)
            second=restarted.issue('BTC','v2',1009,100,98,.1,np.array([2.]))
            self.assertEqual(first,second)
            self.assertEqual(second['due_at'],1060)
            self.assertEqual(second['side'],'UP')

    def test_missing_endpoint_cannot_use_a_later_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=CallFeedback(Path(tmp)/'feedback.sqlite3')
            f.issue('BTC','v1',1000,100,101,.8,np.array([1.]))
            f.observe(1072,110,1071)
            status=f.status()
            self.assertEqual(status['scored'],0)
            self.assertEqual(status['unobserved'],1)

    def test_minute_boundary_does_not_create_overlapping_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=CallFeedback(Path(tmp)/'feedback.sqlite3')
            first=f.issue('BTC','v1',1018,100,101,.8,np.array([1.]))
            self.assertEqual(f.current('BTC',1021)['created_at'],1018)
            next_call=f.issue('BTC','v1',1021,100,101,.9,np.array([2.]))
            self.assertEqual(first,next_call)

    def test_raw_features_exclude_unclosed_bucket_and_require_full_coverage(self):
        buckets={i:[100+i,101+i,99+i,100+i,10,5,2] for i in range(0,70,5)}
        expected=raw_window_features(buckets,65)
        buckets[65]=[5000]*7
        np.testing.assert_equal(expected,raw_window_features(buckets,65))
        self.assertTrue(np.isfinite(expected).all())
        del buckets[10]
        self.assertTrue(np.isnan(raw_window_features(buckets,65)).all())

    def test_live_features_keep_exact_future_horizon_inside_contract(self):
        base=np.ones(len(FEATURE_NAMES))
        row=feature_row(base,101,100,1000,960,1800,True,np.ones(len(RAW_NAMES)),.6)
        self.assertEqual(len(row),len(NAMES))
        self.assertEqual(row[NAMES.index('candle_age_seconds')],40)
        with self.assertRaises(ValueError):
            feature_row(base,101,100,1000,960,1059,True,np.ones(len(RAW_NAMES)),.6)


if __name__=='__main__':
    unittest.main()
