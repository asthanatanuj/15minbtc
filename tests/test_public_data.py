import unittest
from unittest.mock import Mock

from btc15.data import PublicClient, PublicReply, iso


class PublicOutcomeTests(unittest.TestCase):
    def test_close_filters_are_not_combined_with_incompatible_settled_filter(self):
        client = PublicClient()
        client.get = Mock(side_effect=[PublicReply({"market_settled_ts": iso(50)}, 0, 0),
            PublicReply({"cursor": "", "markets": [
            {"ticker": "final", "status": "finalized", "result": "yes", "close_time": iso(150)},
            {"ticker": "open", "status": "active", "result": ""},
            {"ticker": "provisional", "status": "finalized", "result": "no", "is_provisional": True},
        ]}, 0, 0)])
        rows = list(client.settled_markets(100, 200))
        self.assertEqual([m["ticker"] for m in rows], ["final"])
        params = client.get.call_args.args[2]
        self.assertNotIn("status", params)
        self.assertEqual((params["min_close_ts"], params["max_close_ts"]), (100, 200))
        client.session.close()

    def test_archive_is_fully_paginated_filtered_locally_and_deduplicated(self):
        def market(name, close):
            return {"ticker": name, "close_time": iso(close), "status": "finalized", "result": "yes"}
        client = PublicClient()
        client.get = Mock(side_effect=[PublicReply({"market_settled_ts": iso(180)}, 0, 0),
            PublicReply({"markets": [market("new", 190)], "cursor": ""}, 0, 0),
            PublicReply({"markets": [market("too-old", 50), market("new", 190)], "cursor": "next"}, 0, 0),
            PublicReply({"markets": [market("old", 150), market("too-new", 250)], "cursor": ""}, 0, 0)])
        rows = list(client.settled_markets(100, 200))
        self.assertEqual([m["ticker"] for m in rows], ["old", "new"])
        for call in client.get.call_args_list[2:]:
            self.assertEqual(call.args[1], "/historical/markets")
            self.assertNotIn("min_close_ts", call.args[2])
        client.session.close()
