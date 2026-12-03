from btc15.reporting import account_statement, export
from tests.test_review import WorkspaceFiles


def order(ticker, opened, cost, settled=None, payout=None):
    return {"ticker": ticker, "opened_at": opened, "cost": cost, "settled_at": settled,
            "payout": payout, "status": "settled" if settled is not None else "open",
            "outcome": "yes" if payout else "no" if settled else None, "side": "yes",
            "quantity": 10, "entry_price": .7, "fee_per_contract": .02, "confidence": .85,
            "model_id": "test", "close_time": opened + 900}


class ReportingTests(WorkspaceFiles):
    def test_settlements_open_positions_and_running_cash_reconcile(self):
        rows = [order("win", 1, 70000, 20, 100000), order("loss", 2, 80000, 30, 0),
                order("pending", 3, 90000)]
        statement = account_statement(10000000, rows, 40)
        self.assertEqual(statement["summary"]["realized_pnl_units"], -50000)
        self.assertEqual(statement["summary"]["cash_units"], 9860000)
        self.assertEqual(statement["summary"]["open_cost_units"], 90000)
        self.assertEqual(statement["transactions"][-1]["balance"], 9860000)
        report = export(statement, self.temp)
        self.assertEqual(report["transaction_count"], 5)
        self.assertEqual(len((self.temp / "transactions.csv").read_text(encoding="utf-8-sig").splitlines()), 6)
        self.assertIn("Unsettled positions", (self.temp / "report.html").read_text(encoding="utf-8"))

    def test_settlements_and_purchases_after_cutoff_do_not_leak_into_statement(self):
        statement = account_statement(10000000, [order("late-settlement", 1, 70000, 50, 100000),
                                                order("future-purchase", 60, 90000)], 40)
        self.assertEqual(statement["summary"]["realized_pnl_units"], 0)
        self.assertEqual(statement["summary"]["open"], 1)
        self.assertEqual(statement["summary"]["cash_units"], 9930000)
        self.assertIsNone(statement["orders"][0]["outcome"])
        self.assertEqual(len(statement["transactions"]), 1)
