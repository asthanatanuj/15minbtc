import unittest
from unittest.mock import Mock, patch

from btc15.wallet_ui import buyer_counts, fetch_wallet


class WalletActivityTests(unittest.TestCase):
    def test_counts_distinct_buyers_in_same_market_and_window(self):
        trade = dict(wallet='wallet-a', condition_id='market-a', outcome='Up', side='BUY', timestamp=990)
        rows = [trade, trade, dict(trade, wallet='wallet-b'), dict(trade, wallet='seller', side='SELL'),
                dict(trade, wallet='old', timestamp=699), dict(trade, wallet='future', timestamp=1001),
                dict(trade, wallet='other', condition_id='market-b'), dict(trade, outcome='Down')]
        result = buyer_counts(rows, 1000)
        self.assertEqual(result[('market-a','up')], {'wallet-a', 'wallet-b'})
        self.assertEqual(result[('market-a','down')], {'wallet-a'})

    @patch('btc15.wallet_ui.requests.get')
    def test_filters_other_timeframes_and_checks_owner(self, get):
        wallet = dict(wallet='0x'+'a'*40, name='Trader')
        row = dict(proxy_wallet=wallet['wallet'], slug='btc-updown-15m-1796112000',
                   price=.8, size=10, timestamp=1796112010)
        get.return_value = Mock(json=lambda:dict(data=[row, dict(row,slug='btc-updown-5m-1796112000')],pagination={}))
        rows, partial = fetch_wallet(wallet)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['trader'], 'Trader')
        get.return_value = Mock(json=lambda:dict(data=[dict(row,proxy_wallet='0x'+'b'*40)]))
        with self.assertRaises(ValueError):
            fetch_wallet(wallet)
