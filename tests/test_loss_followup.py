import json

import numpy as np

from btc15.features import Dataset, FEATURE_NAMES, LOOKBACK_SECONDS
from btc15.loss_followup import exclude_reviewed_period, forecast_at, read_db, score
from btc15.paper import PaperLedger, Settings
from tests.test_review import NOW, WorkspaceFiles


class FollowupTests(WorkspaceFiles):
    def test_reviewed_period_and_full_feature_context_are_excluded(self):
        ends=np.array([NOW-LOOKBACK_SECONDS-1,NOW-LOOKBACK_SECONDS,NOW-1,NOW+900])
        dataset=Dataset(np.zeros((4,len(FEATURE_NAMES))),np.array([0,1,0,1]),ends-60,ends,
                        ['old','boundary','reviewed','future'],0,0)
        selected=exclude_reviewed_period(dataset,NOW)
        self.assertEqual(selected.tickers,['old'])
        self.assertTrue(np.all(selected.ends<NOW-LOOKBACK_SECONDS))

    def test_audit_cannot_use_a_forecast_created_after_the_purchase(self):
        ledger=PaperLedger(self.temp/'paper.sqlite3',Settings())
        self.addCleanup(ledger.db.close)
        for cutoff,created in ((NOW,NOW+1),(NOW+60,NOW+80)):
            ledger.record_forecast({'ticker':'x','forecast_cutoff':cutoff,'forecast_created_at':created,'close_time':NOW+900})
        self.assertEqual(forecast_at(ledger.db,'x',NOW+10)['forecast_created_at'],NOW+1)
        with self.assertRaises(ValueError): forecast_at(ledger.db,'x',NOW+70)

    def test_repeated_minutes_do_not_count_as_independent_first_signals(self):
        dataset=Dataset(np.zeros((4,len(FEATURE_NAMES))),np.array([1,1,0,0]),np.arange(4),np.array([10,10,20,20]),
                        ['up','up','down','down'],0,0)
        result=score(dataset,np.arange(4),np.array([.85,.9,.9,.1]))
        self.assertEqual(result['contracts'],2)
        self.assertEqual(result['first_80_signals'],2)
        self.assertEqual(result['first_80_accuracy'],.5)
