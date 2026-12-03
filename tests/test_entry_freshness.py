from unittest.mock import Mock,patch
import queue
import threading

from btc15.comparison import comparison
from btc15.data import Candle,CandleDataPending,PublicReply
from btc15.paper import PaperLedger,Settings,Book
from btc15.cli import watch_cycle
from btc15.stream import completed_context
from btc15.dashboard import ReviewWorker
from tests.test_review import NOW,WorkspaceFiles
from tests import test_stream
from tests.test_stream import settings
from tests.test_market_comparison import forecast,quote


class EntryFreshnessTests(WorkspaceFiles):
    def ledger(self):
        ledger=PaperLedger(self.temp/'paper.sqlite3',Settings(forecast_schedule='every_minute',paper_entry_policy='confidence'))
        self.addCleanup(ledger.db.close);return ledger

    def test_old_minute_probability_skips_without_consuming_next_fresh_minute(self):
        ledger=self.ledger()
        result=ledger.consider('x',NOW+900,.95,Book(.69,.7,.29,.3,100,100,NOW+40),'model',NOW+40,forecast_seconds=900,
            probability_provenance={'forecast_created_at':NOW+39})
        self.assertEqual(result['action'],'SKIP');self.assertIsNone(ledger.entry_veto('x'))
        result=ledger.consider('x',NOW+900,.95,Book(.69,.7,.29,.3,100,100,NOW+61),'model',NOW+61,forecast_seconds=840)
        self.assertEqual(result['action'],'PAPER_BUY')

    def test_lock_wait_rechecks_input_age_even_with_fresh_quote(self):
        ledger=self.ledger()
        with patch('btc15.paper.time.monotonic',side_effect=[0.,3.]):
            result=ledger.consider('x',NOW+900,.95,Book(.69,.7,.29,.3,100,100,NOW+18),'model',NOW+18,forecast_seconds=900)
        self.assertEqual(result['action'],'SKIP');self.assertEqual(ledger.status(NOW+21)['cash'],1000)

    def test_validated_fresh_fast_forecast_can_act_later_in_the_minute(self):
        ledger=self.ledger();provenance={'lead_model_id':'qualified','probability_source':'Prospectively validated five-second model','forecast_created_at':NOW+39}
        result=ledger.consider('x',NOW+900,.95,Book(.69,.7,.29,.3,100,100,NOW+40),'model',NOW+40,forecast_seconds=900,
                                probability_provenance=provenance)
        self.assertEqual(result['action'],'PAPER_BUY')
        self.assertLess(result['forecast_data_age_seconds'],2)

    def test_stream_rejects_quote_returning_after_configured_grace(self):
        ledger,model,_,clock,client=test_stream.MinuteUpdateTests.fixtures(self)
        def delayed(_):
            clock[0]=NOW+21
            return PublicReply({'orderbook_fp':{'yes_dollars':[['.7','100']],'no_dollars':[['.1','100']]}},clock[0],clock[0])
        client.book.side_effect=delayed
        with patch('btc15.stream.time.time',side_effect=lambda:clock[0]),patch('btc15.stream.predict',return_value=.95):
            watch_cycle(model,settings(),ledger,client)
        self.assertIsNone(ledger.position(client.open_markets()[0]['ticker']))

    def test_missing_feed_is_named_and_never_interpolated(self):
        bars=[Candle(NOW,100,100,100,100,1)]
        with self.assertRaisesRegex(CandleDataPending,'Bitstamp.*1 completed.*2-minute'):
            completed_context('Bitstamp',bars,NOW,NOW+120)
        self.assertEqual(len(bars),1)

    def test_price_quote_can_be_fresh_while_forecast_is_no_longer_actionable(self):
        result=comparison(forecast(),quote(NOW+30),Settings(),NOW+30)
        self.assertTrue(result['fresh']);self.assertFalse(result['actionable'])

    def test_old_data_error_notice_clears_when_forecasting_recovers(self):
        events=queue.Queue()
        worker=ReviewWorker(Settings(),events,queue.Queue(),threading.Event(),threading.Event(),Mock())
        worker.data_notice=True
        worker.on_decision({'action':'SKIP','forecast_cutoff':NOW},{'ticker':'x'})
        messages=[]
        while not events.empty():messages.append(events.get_nowait())
        self.assertTrue(any(kind=='connection' and 'recovered' in text for kind,text in messages))
        self.assertFalse(worker.data_notice)
