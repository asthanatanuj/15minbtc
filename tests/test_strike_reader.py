from pathlib import Path
import tempfile
import unittest

import numpy as np

from btcdesk.strike import StrikeReader
from btc15.strike_minute import CallFeedback


class StrikeReaderTests(unittest.TestCase):
    def test_pending_call_remains_visible_during_final_contract_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader=StrikeReader.__new__(StrikeReader)
            reader.feedback=CallFeedback(Path(tmp)/'feedback.sqlite3')
            reader.bundle={'model_id':'test','test':{},'latest_data_end':900}
            reader.feedback.issue('BTC','test',1000,100,101,.8,np.array([1.]))
            quote={'ticker':'BTC','strike':100,'close_time':1060,'stale':False}
            value=reader.read(quote,{1015:[101,102,100,101,10,5,2]},now=1020)
            self.assertEqual(value['state'],'ready')
            self.assertEqual(value['due_at'],1060)
            self.assertEqual(value['created_at'],1000)

    def test_new_call_requires_a_complete_future_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader=StrikeReader.__new__(StrikeReader)
            reader.feedback=CallFeedback(Path(tmp)/'feedback.sqlite3')
            quote={'ticker':'BTC','strike':100,'close_time':1060,'stale':False}
            with self.assertRaisesRegex(ValueError,'full minute'):
                reader.read(quote,{1015:[101,102,100,101,10,5,2]},now=1020)


if __name__=='__main__':
    unittest.main()
