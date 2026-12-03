from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import queue
import threading
from unittest.mock import Mock, patch

from btc15.dashboard import ReviewWorker
from btc15.paper import Settings
from btc15.review import DraftSigner, ReviewStore
from tests.test_review import WorkspaceFiles, draft_fixture, NOW


class ReviewHandoffTests(WorkspaceFiles):
    def worker(self):
        ref, _, rh, _, ticket = draft_fixture()
        worker = ReviewWorker(Settings(), queue.Queue(), queue.Queue(), threading.Event(),
                              threading.Event(), DraftSigner(self.temp))
        worker.store = ReviewStore(self.temp / "review.sqlite3")
        self.addCleanup(worker.store.db.close)
        worker.store.put(ticket)
        worker.client = Mock()
        worker.client.market.return_value = {**ref, "status": "active"}
        worker.reader = Mock()
        worker.reader.urls = {}
        worker.reader.read.return_value = rh
        return worker, ticket

    def test_review_opens_only_a_signed_draft_and_never_assumes_a_fill(self):
        worker, ticket = self.worker()
        model = {"synthetic": False, "model_id": "test", "latest_data_end": NOW - 900,
                 "decision_seconds_before_close": 480}
        with patch("btc15.dashboard.time.time", return_value=NOW + 2), \
                patch("btc15.dashboard.load_model", return_value=model), \
                patch("btc15.dashboard.webbrowser.open", return_value=True) as browser:
            worker.handoff(ticket["id"])
            self.assertTrue(browser.call_args.args[0].startswith(ticket["url"] + "#btc15="))
            self.assertEqual(worker.store.get(ticket["id"])["state"], "handed_off")
            with self.assertRaises(ValueError):
                worker.handoff(ticket["id"])
            browser.assert_called_once()
        events = []
        while not worker.events.empty():
            events.append(worker.events.get_nowait())
        self.assertEqual(events[0][0], "handoff")
        self.assertNotIn("fill", events[0][1])

    def test_pause_blocks_even_before_any_market_request(self):
        worker, ticket = self.worker()
        worker.paused.set()
        with patch("btc15.dashboard.webbrowser.open") as browser, self.assertRaises(ValueError):
            worker.handoff(ticket["id"])
        worker.client.market.assert_not_called()
        browser.assert_not_called()

    def test_price_moved_or_model_changed_does_not_open_a_browser(self):
        worker, ticket = self.worker()
        model = {"synthetic": False, "model_id": "test", "latest_data_end": NOW - 900,
                 "decision_seconds_before_close": 480}
        worker.reader.read.return_value = replace(worker.reader.read.return_value, yes_ask=.75)
        with patch("btc15.dashboard.time.time", return_value=NOW + 2), \
                patch("btc15.dashboard.load_model", return_value=model), \
                patch("btc15.dashboard.webbrowser.open") as browser:
            with self.assertRaises(ValueError):
                worker.handoff(ticket["id"])
            browser.assert_not_called()
            self.assertEqual(worker.store.get(ticket["id"])["state"], "ready")
        with patch("btc15.dashboard.time.time", return_value=NOW + 2), \
                patch("btc15.dashboard.load_model", return_value={**model, "model_id": "new"}), \
                patch("btc15.dashboard.webbrowser.open") as browser:
            with self.assertRaises(ValueError):
                worker.handoff(ticket["id"])
            browser.assert_not_called()
