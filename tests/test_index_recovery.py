import json
from unittest.mock import Mock, patch

from btc15.brti import BrtiClient
from btc15.data import iso
from btc15.index_recovery import insert_missing
from btc15.research_store import ResearchStore
from tests.test_review import WorkspaceFiles, NOW


class IndexRecoveryTests(WorkspaceFiles):
    def test_history_request_uses_documented_hour_boundary(self):
        client = object.__new__(BrtiClient)
        response = Mock(status_code=200)
        response.json.return_value = {'data': {'payload': []}}
        client.session = Mock()
        client.session.get.return_value = response
        client.headers = Mock(return_value={})
        with patch('btc15.brti.time.time', return_value=NOW+5000):
            client.history(NOW+123)
        params = client.session.get.call_args.kwargs['params']
        self.assertEqual(params['timestamp'], iso((NOW+123)//3600*3600))
        self.assertEqual(params['timespan'], 'HOUR')
        with self.assertRaises(ValueError):
            client.history(float('nan'))

    def test_recovered_values_are_real_late_receipts_and_do_not_replace_live_samples(self):
        store = ResearchStore(self.temp/'index.sqlite3')
        self.addCleanup(store.close)
        with store.db:
            store.sample('brti', 'live', NOW-5, NOW-4.9, {'value': 100})
        response = {'data': {'payload': [dict(time=t*1000, value='200') for t in range(NOW-5, NOW+1)]}}
        result = insert_missing(store, response, NOW+100)
        self.assertEqual(result['added'], 4)
        old = store.latest('brti', NOW-2, 10)
        self.assertEqual(old['payload']['value'], 100)
        self.assertEqual(store.latest('brti', NOW+100, 101)['payload']['value'], 200)
        for row in store.db.execute("SELECT available_at,payload FROM samples WHERE sample_id LIKE 'cf-history:%'"):
            self.assertEqual(row[0], NOW+100)
            self.assertTrue(json.loads(row[1])['historical_recovery'])
        self.assertEqual(insert_missing(store, response, NOW+101)['added'], 0)

    def test_invalid_or_future_history_is_rejected_before_any_insert(self):
        store = ResearchStore(self.temp/'index.sqlite3')
        self.addCleanup(store.close)
        response = {'data': {'payload': [dict(time=(NOW-1)*1000, value='100'), dict(time=(NOW+1)*1000, value='100')]}}
        with self.assertRaises(ValueError):
            insert_missing(store, response, NOW)
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM samples').fetchone()[0], 0)
