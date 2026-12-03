import unittest
from unittest.mock import Mock, patch

from btc15.data import PublicClient, PublicReply
from btc15.cli import watch_cycle
from tests import test_stream
from tests.test_review import NOW, WorkspaceFiles


class ExchangeStatusTests(unittest.TestCase):
    def test_status_is_cached_then_refreshed_without_using_an_expired_pause(self):
        client = PublicClient()
        self.addCleanup(client.session.close)
        paused = {"exchange_active": True, "trading_active": False}
        client.get = Mock(side_effect=[PublicReply(paused, NOW, NOW), RuntimeError("offline")])
        with patch("btc15.data.time.monotonic", side_effect=[0, 10, 31]):
            self.assertEqual(client.exchange_status(), paused)
            self.assertEqual(client.exchange_status(), paused)
            self.assertIsNone(client.exchange_status())
        self.assertEqual(client.get.call_count, 2)

    def test_malformed_status_is_unknown_not_a_confirmed_pause(self):
        client = PublicClient()
        self.addCleanup(client.session.close)
        client.get = Mock(return_value=PublicReply({"exchange_active": "true", "trading_active": "false"}, NOW, NOW))
        self.assertIsNone(client.exchange_status())


class ExchangeAvailabilityTests(WorkspaceFiles):
    def test_exchange_pause_is_reported_and_monitor_can_resume_with_a_real_market(self):
        ledger, model, market, clock, fixture = test_stream.MinuteUpdateTests.fixtures(self)
        client = PublicClient()
        self.addCleanup(client.session.close)
        client.open_markets = Mock(side_effect=[[], [market]])
        client.get = Mock(return_value=PublicReply({"exchange_active": True, "trading_active": False}, NOW, NOW))
        client.context_candles = fixture.context_candles
        client.book = fixture.book
        events = Mock()
        with patch("btc15.stream.time.time", return_value=NOW), patch("btc15.stream.predict", return_value=.6):
            message = watch_cycle(model, test_stream.settings(), ledger, client, on_decision=events)
            self.assertIn("trading paused", message)
            self.assertEqual(client.market_availability["state"], "exchange_paused")
            events.assert_not_called()
            self.assertEqual(ledger.status(NOW)["open_positions"], 0)
            watch_cycle(model, test_stream.settings(), ledger, client, on_decision=events)
        self.assertIsNone(client.market_availability)
        events.assert_called_once()

    def test_no_market_with_unknown_exchange_status_is_not_called_maintenance(self):
        ledger, model, _, _, _ = test_stream.MinuteUpdateTests.fixtures(self)
        client = PublicClient()
        self.addCleanup(client.session.close)
        client.open_markets = Mock(return_value=[])
        client.get = Mock(side_effect=RuntimeError("status unavailable"))
        with patch("btc15.stream.time.time", return_value=NOW):
            message = watch_cycle(model, test_stream.settings(), ledger, client)
        self.assertIn("Waiting for an active BTC market", message)
        self.assertEqual(client.market_availability["state"], "waiting_market")
