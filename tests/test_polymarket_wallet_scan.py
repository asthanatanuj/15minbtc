import unittest
from decimal import Decimal
from btc15.polymarket_wallet_scan import classify, summarize, deduplicate, API

WALLET="0x"+"1"*40

def position(token="1",slug="btc-updown-15m-1796099400",realized="10",unrealized="0",condition="market"):
    return dict(proxy_wallet=WALLET,token_id=token,condition_id=condition,slug=slug,title="Bitcoin Up or Down",
                realized_pnl=realized,unrealized_pnl=unrealized,total_pnl=str(Decimal(realized)+Decimal(unrealized)),
                current_size=0,status="CLOSED",outcome_index=token)

class WalletScreenTests(unittest.TestCase):
    def test_only_exact_btc_15_minute_series_is_counted(self):
        self.assertEqual(classify(position()),"btc15")
        self.assertEqual(classify(position(slug="btc-updown-5m-1796099400")),"other")
        self.assertEqual(classify(position(slug="eth-updown-15m-1796099400")),"unclassified")
        self.assertEqual(classify(position(slug="btc-updown-15m-1796099401")),"unclassified")

    def test_losses_and_open_position_losses_are_never_ignored(self):
        rows=[position(realized="100"),position(token="2",realized="-40"),
              dict(position(token="3",realized="0",unrealized="-80",condition="open"),current_size=100,status="OPEN")]
        r,_=summarize(WALLET,"test",rows,True,[])
        self.assertEqual(r["api_reported_realized_pnl"],Decimal("60"))
        self.assertEqual(r["api_reported_total_pnl"],Decimal("-20"))
        self.assertEqual(r["markets"],2)
        self.assertEqual(r["two_sided_markets"],1)

    def test_duplicate_pages_do_not_double_profit_and_changed_rows_fail(self):
        p=position()
        self.assertEqual(len(deduplicate([p,p])),1)
        with self.assertRaises(ValueError):
            deduplicate([p,position(realized="11")])

    def test_changes_in_five_minute_positions_do_not_invalidate_btc15(self):
        other=position(token="5",slug="btc-updown-5m-1796099400",realized="10")
        changed=dict(other,realized_pnl="11",total_pnl="11")
        r,_=summarize(WALLET,"test",[position(),other,changed],True,[])
        self.assertEqual(r["api_reported_total_pnl"],Decimal("10"))
        self.assertTrue(r["canonical_series_complete"])

    def test_equivalent_decimal_formatting_is_not_a_position_change(self):
        p=position(realized="10.00")
        same=dict(p,realized_pnl="10",total_pnl="10.0",current_size="0.0")
        self.assertEqual(len(deduplicate([p,same])),1)

    def test_closed_and_redeemable_are_one_economic_position(self):
        opened=dict(position(realized=".4286",unrealized=".4452"),status="REDEEMABLE",current_size=".84",last_event_at=100)
        closed=dict(opened,status="CLOSED",realized_pnl=".8738",unrealized_pnl="0")
        for rows in ([opened,closed],[closed,opened]):
            r,valid=summarize(WALLET,"test",rows,True,[])
            self.assertEqual(len(valid),1)
            self.assertEqual(r["api_reported_total_pnl"],Decimal(".8738"))
            self.assertEqual(r["api_reported_realized_pnl"],Decimal(".4286"))
            self.assertEqual(r["api_reported_unrealized_pnl"],Decimal(".4452"))

    def test_incomplete_history_remains_incomplete(self):
        r,_=summarize(WALLET,"test",[position()],False,["page cap"])
        self.assertFalse(r["canonical_series_complete"])
        self.assertEqual(r["issues"],["page cap"])

    def test_invalid_accounting_or_wallet_is_rejected(self):
        with self.assertRaises(ValueError):
            summarize(WALLET,"test",[dict(position(),total_pnl="999")],True,[])
        with self.assertRaises(ValueError):
            summarize(WALLET,"test",[dict(position(),proxy_wallet="0x"+"2"*40)],True,[])

    def test_cursor_truncation_cannot_silently_become_complete(self):
        api=object.__new__(API)
        api.get=lambda *args:dict(data=[position()],pagination=dict(has_more=True,next_cursor="same"))
        with self.assertRaisesRegex(ValueError,"repeated cursor"):
            list(api.pages("/positions",{},3))
        with self.assertRaisesRegex(ValueError,"Page budget"):
            list(api.pages("/positions",{},1))

if __name__=="__main__":
    unittest.main()
