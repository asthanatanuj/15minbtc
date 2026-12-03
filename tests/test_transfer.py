import copy
import json
import threading
from unittest.mock import Mock,patch

import numpy as np

from btc15.brti import check_access
from btc15.lead_features import LEAD_NAMES
from btc15.lead_learning import fit_fast
from btc15.lead_store import LeadStore
from btc15.paper import Settings
from btc15.transfer import TRANSFER_NAMES,TRANSFER_SCHEMA,TransferStore,transfer_features
from tests.test_review import NOW,WorkspaceFiles
from tests.test_lead_learning import forecast,context,quote


def base():
    return {'ticker':'test','slot':NOW+10,'created_at':NOW+10,'cutoff':NOW,
            'baseline_created_at':NOW+1,'close_time':NOW+900,'baseline_model_id':'minute',
            'baseline_p':.6,'features':json.dumps([0.]*len(LEAD_NAMES)),'feed_mode':'001:111'}


def short():
    return {'window_start':NOW,'created_at':NOW+5,'close_time':NOW+60,'origin':'live',
            'p_up':.7,'diffusion_p':.65,'model_id':'short','model_created_at':NOW-100}


class TransferTests(WorkspaceFiles):
    def test_only_actual_earlier_current_short_predictions_can_be_features(self):
        b,s=base(),short();x=transfer_features(b,s)
        self.assertEqual(len(x),len(TRANSFER_NAMES))
        s['actual_up']=0;s['terminal_price']=1
        self.assertEqual(x,transfer_features(b,s))
        for changed in ({'created_at':NOW+11},{'created_at':NOW-10},{'origin':'reconstructed'},
                        {'model_created_at':NOW+6},{'close_time':NOW+10},{'window_start':NOW-60}):
            with self.assertRaises(ValueError):transfer_features(b,{**short(),**changed})

    def test_quote_pairing_uses_transfer_publication_not_earlier_source_time(self):
        store=TransferStore(self.temp/'transfer.sqlite3');self.addCleanup(store.db.close)
        lead=LeadStore(self.temp/'lead.sqlite3');self.addCleanup(lead.db.close)
        self.assertTrue(store.add(base(),short(),NOW+12))
        self.assertFalse(store.add(base(),short(),NOW+13))
        lead.observe_quote(quote(NOW+11),Settings(),NOW+11.1)
        store.update_labels_and_quotes(lead.db,NOW+14)
        self.assertIsNone(store.db.execute('SELECT quote_at FROM predictions').fetchone()[0])
        lead.observe_quote(quote(NOW+13),Settings(),NOW+13.1)
        store.update_labels_and_quotes(lead.db,NOW+14)
        self.assertEqual(store.db.execute('SELECT quote_at FROM predictions').fetchone()[0],NOW+13)
        lead.import_outcomes([{'ticker':'test','close_time':NOW+900,'actual_yes':1,'confirmed_at':NOW+930}],NOW+930)
        store.update_labels_and_quotes(lead.db,NOW+930)
        self.assertEqual(store.rows()[0]['actual_yes'],1)

    def test_augmented_fit_retains_small_fit_release_rejection(self):
        rng=np.random.default_rng(8);rows=[]
        for i in range(100):
            for offset in (1,5,10):
                x=rng.normal(size=len(TRANSFER_NAMES));x[0]=.2
                rows.append({'ticker':str(i),'close_time':NOW+i*900,'confirmed_at':NOW+i*900+20,
                             'schema':TRANSFER_SCHEMA,'features':json.dumps(x.tolist()),'actual_yes':i%2,
                             'baseline_p':.55,'feed_mode':'001:111'})
        model,info=fit_fast(rows,NOW+100*900,minimum_contracts=20,purge_seconds=900,
                            feature_names=TRANSFER_NAMES,feature_schema=TRANSFER_SCHEMA)
        self.assertEqual(model['feature_names'],list(TRANSFER_NAMES))
        self.assertFalse(info['release_eligible'])

    def test_access_check_explains_missing_configuration_without_auth_request(self):
        with patch('btc15.brti.BrtiClient.configured',return_value=None):
            self.assertEqual(check_access(self.temp)['state'],'not_configured')
