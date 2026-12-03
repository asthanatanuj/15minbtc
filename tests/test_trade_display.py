import unittest
from unittest.mock import Mock

from btc15.dashboard import ReviewDesk


class Tree:
    def __init__(self):
        self.rows, self.order, self.calls = {}, [], []
        self.position = 0.
        self.selection = None

    def get_children(self):
        return tuple(self.order)

    def yview(self):
        return self.position, min(1., self.position+.1)

    def yview_moveto(self, fraction):
        self.position = fraction
        self.calls.append(("scroll", fraction))

    def insert(self, parent, index, *, iid, values):
        self.rows[iid] = values
        self.order.append(iid)
        self.calls.append(("insert", iid))

    def delete(self, iid):
        del self.rows[iid]
        self.order.remove(iid)
        if self.selection == iid:
            self.selection = None
        self.calls.append(("delete", iid))

    def item(self, iid, *, values):
        self.rows[iid] = values
        self.calls.append(("update", iid))

    def move(self, iid, parent, index):
        self.order.remove(iid)
        self.order.insert(index, iid)
        self.calls.append(("move", iid))


def order(n, **changes):
    return {"ticker": f"market-{n}", "opened_at": 1800000000+n*900, "side": "yes",
            "quantity": 100, "cost": 990000, "status": "open", "payout": None, **changes}


class TradeDisplayTests(unittest.TestCase):
    def setUp(self):
        self.desk = ReviewDesk.__new__(ReviewDesk)
        self.desk.history = Tree()
        self.desk.trade_count = Mock()
        self.desk._trade_rows = {}

    def test_unchanged_poll_does_not_rebuild_or_scroll(self):
        rows = [order(n) for n in range(20)]
        self.desk.update_trades(rows)
        self.desk.history.position = .5
        self.desk.history.selection = "market-9"
        self.desk.history.calls.clear()
        self.desk.update_trades(rows)
        self.assertEqual(self.desk.history.calls, [])
        self.assertEqual(self.desk.history.position, .5)
        self.assertEqual(self.desk.history.selection, "market-9")

    def test_settlement_updates_existing_row_without_losing_selection(self):
        self.desk.update_trades([order(1)])
        tree = self.desk.history
        tree.selection = "market-1"
        tree.calls.clear()
        self.desk.update_trades([order(1, status="settled", payout=1000000)])
        self.assertEqual(tree.calls, [("update", "market-1")])
        self.assertEqual(tree.selection, "market-1")
        self.assertIn("Won", tree.rows["market-1"][-1])
        self.assertIn("+1.00", tree.rows["market-1"][-1])

    def test_new_trade_preserves_scrolled_market_and_shows_latest_at_top(self):
        rows = [order(n) for n in range(20)]
        self.desk.update_trades(rows)
        tree = self.desk.history
        tree.position = .5
        anchor = tree.order[10]
        self.desk.update_trades(rows+[order(20)])
        self.assertEqual(tree.order[0], "market-20")
        self.assertAlmostEqual(tree.position*len(tree.order), tree.order.index(anchor))
        tree.position = 0
        self.desk.update_trades(rows+[order(20), order(21)])
        self.assertEqual(tree.position, 0)
        self.assertEqual(tree.order[0], "market-21")

    def test_limited_history_removes_only_expired_rows(self):
        self.desk.update_trades([order(1), order(2)])
        tree = self.desk.history
        tree.selection = "market-2"
        tree.calls.clear()
        self.desk.update_trades([order(2), order(3)])
        self.assertEqual([call for call in tree.calls if call[0]=="delete"], [("delete", "market-1")])
        self.assertEqual(tree.selection, "market-2")
        self.assertEqual(tree.order, ["market-3", "market-2"])
