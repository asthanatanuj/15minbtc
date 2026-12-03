import base64
from dataclasses import replace
import json
import queue
import threading
import time
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import requests

from btc15.notifications import (AlertService, AlertSettings, AlertStore, PhonePairing,
    Telegram, TelegramError, _dpapi, decision_key, load_settings, save_settings, signal_alert,
    toast_xml)
from btc15.paper import Settings
from btc15.dashboard import ReviewWorker
from tests.test_review import NOW, WorkspaceFiles, draft_fixture


TOKEN = "123456:"+"x"*30  # Synthetic test credential.


def fixture():
    market, _, rh, _, _ = draft_fixture()
    cfg = Settings(forecast_schedule="every_minute", paper_entry_policy="confidence",
                   paper_quote_source="robinhood", max_entry_ask=.9, max_spend_per_trade=100)
    proof = dict(source="Robinhood public quote feed", ticker=rh.symbol, contract_id=rh.contract_id,
                 url=rh.url, start=rh.start, close=rh.close, target=rh.target,
                 quote_at=NOW, received_at=NOW, yes_bid=.7, yes_ask=.89, no_bid=.1, no_ask=.11)
    decision = dict(ticker=market["ticker"], model_id="model", forecast_cutoff=NOW,
                    action="PAPER_BUY", side="yes", p_yes=.8, confidence=.8, ask=.89,
                    quote_as_of=NOW, quote_provenance=proof)
    return market, cfg, decision


class NotificationTests(WorkspaceFiles):
    def test_cash_skip_alerts_with_actual_rh_ask_even_when_model_edge_is_negative(self):
        market, cfg, decision = fixture()
        decision.update(action="SKIP", reason="not enough paper cash")
        alert = signal_alert(decision, market, cfg, NOW+1)
        self.assertIsNotNone(alert)
        self.assertEqual((alert.side, alert.ask, alert.budget), ("yes", .89, 100))
        self.assertEqual(alert.expires_at, NOW+20)
        self.assertIn("RH ask observed: 89¢", alert.text())
        self.assertIn("Manual review", alert.text())

    def test_below_eighty_exactly_ninety_stale_and_future_quotes_never_alert(self):
        market, cfg, decision = fixture()
        bad = [dict(p_yes=.799), dict(ask=.9, quote_provenance={**decision["quote_provenance"], "yes_ask": .9}),
               dict(quote_provenance={**decision["quote_provenance"], "quote_at": NOW-5}),
               dict(quote_provenance={**decision["quote_provenance"], "quote_at": NOW+2}),
               dict(quote_as_of=NOW-5), dict(action="HOLD")]
        for change in bad:
            with self.subTest(change=change):
                self.assertIsNone(signal_alert({**decision, **change}, market, cfg, NOW+1))
        self.assertIsNone(signal_alert(decision, market, cfg, NOW+20))

    def test_opposite_side_uses_no_ask_and_exact_verified_contract(self):
        market, cfg, decision = fixture()
        decision.update(p_yes=.19, side="no", ask=.11)
        alert = signal_alert(decision, market, cfg, NOW+1)
        self.assertEqual((alert.side, alert.confidence, alert.ask), ("no", .81, .11))
        for key, value in (("ticker", "other"), ("target", 123), ("close", NOW),
                           ("source", "Kalshi reference book"), ("url", "https://evil.invalid/")):
            with self.subTest(key=key):
                wrong = {**decision, "quote_provenance": {**decision["quote_provenance"], key: value}}
                self.assertIsNone(signal_alert(wrong, market, cfg, NOW+1))

    def test_dedupe_survives_restart_and_does_not_store_phone_credentials(self):
        market, cfg, decision = fixture()
        alert = signal_alert(decision, market, cfg, NOW+1)
        path = self.temp/"notifications.sqlite3"
        store = AlertStore(path)
        self.assertTrue(store.claim(alert))
        store.record(alert, "phone", "accepted", 123)
        store.db.close()
        store = AlertStore(path)
        try:
            self.assertFalse(store.claim(replace(alert, cutoff=NOW+60, side="no")))
            row = store.db.execute("SELECT phone,message_id,payload FROM alerts").fetchone()
            self.assertEqual(row[:2], ("accepted", 123))
            self.assertNotIn("token", row[2])
        finally:
            store.db.close()

    def test_queue_never_replays_expired_paused_or_superseded_signal(self):
        market, cfg, decision = fixture()
        service = AlertService(self.temp, queue.Queue(), threading.Event(), threading.Event())
        with patch("btc15.notifications.time.time", return_value=NOW+1):
            service.observe(decision, market, cfg)
            alert = service.inbox.get_nowait()
            self.assertTrue(service.live(alert))
            service.paused.set()
            self.assertFalse(service.live(alert))
            service.paused.clear()
            service.observe({**decision, "p_yes": .7}, market, cfg)
            self.assertFalse(service.live(alert))
            service.latest_key = alert.key
            service.market(None)
            self.assertFalse(service.live(alert))
            service.latest_key = alert.key
        with patch("btc15.notifications.time.time", return_value=NOW+20):
            self.assertFalse(service.live(alert))

    def test_monitor_callback_only_enqueues_and_is_independent_of_paper_action(self):
        market, cfg, decision = fixture()
        service = AlertService(self.temp, queue.Queue(), threading.Event(), threading.Event())
        worker = ReviewWorker(cfg, queue.Queue(), queue.Queue(), service.stop, service.paused, Mock())
        worker.alerts = service
        decision.update(action="SKIP", reason="not enough paper cash")
        with patch("btc15.notifications.time.time", return_value=NOW+1), \
                patch.object(Telegram, "call") as network, patch("btc15.notifications.windows_toast") as toast:
            worker.on_decision(decision, market)
        self.assertFalse(service.inbox.empty())
        self.assertFalse(worker.pending)
        network.assert_not_called()
        toast.assert_not_called()

    def test_xml_handles_special_characters_as_data(self):
        market, cfg, decision = fixture()
        alert = signal_alert(decision, market, cfg, NOW+1)
        alert = replace(alert, ticker="A <B> & $() `literal`")
        parsed = ET.fromstring(toast_xml(alert))
        self.assertEqual(parsed.attrib["launch"], alert.url)
        self.assertEqual(parsed.find("audio").attrib["silent"], "true")

    def test_settings_keep_token_encrypted_and_windows_roundtrip(self):
        import os
        if os.name != "nt":
            self.skipTest("DPAPI is Windows-specific")
        encrypted = base64.b64encode(_dpapi(TOKEN.encode())).decode()
        path = self.temp/"alerts.json"
        save_settings(path, AlertSettings(phone_enabled=True, chat_id=123, token_encrypted=encrypted))
        self.assertNotIn(TOKEN, path.read_text())
        self.assertEqual(load_settings(path).token(), TOKEN)

    def test_telegram_errors_never_expose_bot_token_or_request_url(self):
        session = Mock()
        session.post.side_effect = requests.Timeout("https://api.telegram.org/bot"+TOKEN)
        with self.assertRaises(TelegramError) as raised:
            Telegram(TOKEN, session).call("getMe")
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertNotIn("api.telegram", str(raised.exception))
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])
        response = session.post.return_value
        session.post.side_effect = None
        response.status_code = 401
        response.json.return_value = {"ok": False, "description": TOKEN}
        with self.assertRaises(TelegramError) as raised:
            Telegram(TOKEN, session).call("getMe")
        self.assertNotIn(TOKEN, str(raised.exception))

    def test_pairing_requires_matching_recent_nonce_from_private_human_chat(self):
        with patch("btc15.notifications.time.time", return_value=NOW):
            pairing = PhonePairing(TOKEN)
        pairing.api = Mock()
        good = dict(update_id=10, message={"text": "/start "+pairing.nonce, "date": NOW,
            "chat": {"id": 123, "type": "private"}, "from": {"id": 123, "is_bot": False}})
        bad = [dict(update_id=1, message={**good["message"], "text": "/start wrong"}),
               dict(update_id=2, message={**good["message"], "date": NOW-100}),
               dict(update_id=3, message={**good["message"], "chat": {"id": 123, "type": "group"}}),
               dict(update_id=4, message={**good["message"], "from": {"id": 999}})]
        with patch("btc15.notifications.time.time", return_value=NOW+1):
            pairing.api.call.return_value = bad
            self.assertIsNone(pairing.check())
            pairing.api.call.return_value = [good]
            self.assertEqual(pairing.check(), 123)
        self.assertEqual(pairing.offset, 11)

    def test_webhook_is_not_silently_deleted_or_taken_over(self):
        pairing = PhonePairing(TOKEN)
        pairing.api = Mock()
        pairing.api.call.side_effect = [{"is_bot": True, "username": "btc15_test_bot"},
                                        {"url": "https://existing.invalid"}]
        with self.assertRaisesRegex(TelegramError, "existing webhook"):
            pairing.begin()
        self.assertEqual([c.args[0] for c in pairing.api.call.call_args_list], ["getMe", "getWebhookInfo"])

    def test_slow_phone_does_not_delay_pc_and_each_market_alerts_once(self):
        market, cfg, decision = fixture()
        stop, paused, events = threading.Event(), threading.Event(), queue.Queue()
        service = AlertService(self.temp, events, stop, paused)
        service.settings = AlertSettings(phone_enabled=True, chat_id=123)
        phone_started, phone_release, pc_done = threading.Event(), threading.Event(), threading.Event()
        def slow_send(*args):
            phone_started.set()
            phone_release.wait(2)
            return 999
        def toast(alert):
            pc_done.set()
            return "test banner submitted"
        with patch("btc15.notifications.time.time", return_value=NOW+1), \
                patch.object(AlertSettings, "token", return_value=TOKEN), \
                patch.object(Telegram, "send", side_effect=slow_send) as phone, \
                patch("btc15.notifications.windows_toast", side_effect=toast), \
                patch.object(AlertService, "_sound"):
            service.start()
            try:
                service.observe(decision, market, cfg)
                self.assertTrue(phone_started.wait(2))
                self.assertTrue(pc_done.wait(1), "PC delivery blocked by phone network")
                service.observe(decision, market, cfg)
                phone_release.set()
                # A deterministic queue barrier lets the dispatcher process the repeated signal.
                deadline = time.monotonic()+1
                while not service.inbox.empty() and time.monotonic() < deadline:
                    stop.wait(.01)
                self.assertEqual(phone.call_count, 1)
            finally:
                stop.set()
                phone_release.set()
                for thread in service.threads:
                    thread.join(2)
