"""Read-only paper-account statements and complete cash-flow exports."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
import html
import json
from pathlib import Path
import sqlite3
import time

from .model import write_json
from .paper import UNITS

ROOT = Path(__file__).resolve().parents[1]
# Explicit offset for the requested November 25, 2026 Pacific-time statement.
REPORT_TZ = timezone(timedelta(hours=-8), "PST")


def account_statement(initial, orders, as_of):
    """Keep integer accounting and reconstruct settlements as of the cutoff."""
    rows, events = [], []
    for original in orders:
        if original["opened_at"] > as_of:
            continue
        row = dict(original)
        settled = (row["status"] == "settled" and row["settled_at"] is not None
                   and row["settled_at"] <= as_of)
        if not settled:
            row.update(status="open", outcome=None, payout=None, settled_at=None)
        elif row["payout"] is None:
            raise ValueError("A settled position is missing its recorded payout")
        rows.append(row)
        events.append({"at": row["opened_at"], "type": "PURCHASE", "change": -row["cost"], "pnl": None, "order": row})
        if settled:
            events.append({"at": row["settled_at"], "type": "SETTLEMENT", "change": row["payout"],
                           "pnl": row["payout"] - row["cost"], "order": row})
    events.sort(key=lambda e: (e["at"], e["type"] != "PURCHASE", e["order"]["ticker"]))
    cash = initial
    for event in events:
        cash += event["change"]
        event["balance"] = cash
    settled = [r for r in rows if r["status"] == "settled"]
    opened = [r for r in rows if r["status"] == "open"]
    pnl = sum(r["payout"] - r["cost"] for r in settled)
    open_cost = sum(r["cost"] for r in opened)
    assert cash + open_cost == initial + pnl
    return {"as_of": as_of, "summary": {"initial_cash_units": initial, "cash_units": cash,
            "realized_pnl_units": pnl, "open_cost_units": open_cost,
            "cash_plus_positions_at_cost_units": cash + open_cost,
            "purchases": len(rows), "settled": len(settled), "open": len(opened),
            "wins": sum(r["payout"] > 0 for r in settled),
            "losses": sum(r["payout"] == 0 for r in settled)}, "orders": rows, "transactions": events}


def snapshot(path, as_of):
    # A read transaction provides one consistent WAL snapshot while the app runs.
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        initial = db.execute("SELECT initial_cash FROM paper_account WHERE id=1").fetchone()[0]
        orders = [dict(r) for r in db.execute("SELECT * FROM paper_orders ORDER BY opened_at,ticker")]
        policies = {r[0]: json.loads(r[1]).get("paper_entry_policy", "legacy")
                    for r in db.execute("SELECT ticker,details FROM paper_decisions")}
        for row in orders:
            row["entry_policy"] = policies.get(row["ticker"], "legacy")
        return account_statement(initial, orders, as_of)
    finally:
        db.close()


def local(at):
    return datetime.fromtimestamp(at, REPORT_TZ).strftime("%Y-%m-%d %I:%M:%S %p PST")


def money(amount):
    return f"${amount / UNITS:,.2f}"


def export(statement, output, baseline=None):
    output.mkdir(parents=True, exist_ok=True)
    s = statement["summary"]
    overview = [("Original simulated balance", money(s["initial_cash_units"])),
                ("Available simulated cash", money(s["cash_units"])),
                ("Realized profit / loss after recorded costs", money(s["realized_pnl_units"])),
                ("Cost of unsettled positions", money(s["open_cost_units"])),
                ("Cash plus unsettled positions at cost", money(s["cash_plus_positions_at_cost_units"])),
                ("Purchases / settled / unsettled", f"{s['purchases']} / {s['settled']} / {s['open']}"),
                ("Winning / losing settlements", f"{s['wins']} / {s['losses']}")]
    if baseline:
        before = baseline["summary"]
        overview.extend([(f"Realized P&L since report setup ({local(baseline['as_of'])})",
                          money(s["realized_pnl_units"] - before["realized_pnl_units"])),
                         ("Change in available cash since setup", money(s["cash_units"] - before["cash_units"])),
                         ("New purchases since setup", str(s["purchases"] - before["purchases"]))])
    report = {"as_of_pacific": local(statement["as_of"]), "summary": s,
              "transaction_count": len(statement["transactions"]), "baseline": baseline,
              "note": "Simulated reference fills only. Open positions are shown at cost, with no mark-to-market P&L. Costs already include the recorded assumed fee and slippage."}
    changes_path = ROOT / "data/strategy_changes.json"
    changes = json.loads(changes_path.read_text(encoding="utf-8")) if changes_path.exists() else []
    report["strategy_changes"] = [c for c in changes if c["at"] <= statement["as_of"]]
    write_json(output / "statement.json", report)
    fields = ["time_pacific", "time_utc", "type", "market", "side", "quantity", "entry_price",
              "assumed_fee_per_contract", "model_confidence", "model_id", "entry_policy", "cash_change_usd",
              "running_cash_usd", "realized_pnl_usd", "position_status_at_cutoff", "official_outcome"]
    html_rows = []
    with (output / "transactions.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for event in statement["transactions"]:
            row = event["order"]
            writer.writerow(dict(zip(fields, [local(event["at"]), datetime.fromtimestamp(event["at"], timezone.utc).isoformat(),
                event["type"], row["ticker"], row["side"], row["quantity"], row["entry_price"],
                row["fee_per_contract"], row["confidence"], row["model_id"], row.get("entry_policy", "legacy"), f"{event['change'] / UNITS:.4f}",
                f"{event['balance'] / UNITS:.4f}", "" if event["pnl"] is None else f"{event['pnl'] / UNITS:.4f}",
                row["status"], row["outcome"] or ""])))
            values = [local(event["at"]), event["type"], row["ticker"], f"{row['side'].upper()} × {row['quantity']}",
                      money(event["change"]), money(event["balance"]),
                      "—" if event["pnl"] is None else money(event["pnl"])]
            html_rows.append("<tr>" + "".join(f"<td>{html.escape(v)}</td>" for v in values) + "</tr>")
    overview_html = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(v)}</td></tr>" for k, v in overview)
    changes_html = ("<h2>Strategy changes during this account's history</h2><ul>" + "".join(
        f"<li>{local(change['at'])}: {html.escape(change['description'])}</li>" for change in report["strategy_changes"]) + "</ul>") if report["strategy_changes"] else ""
    open_html = "".join(f"<li>{html.escape(r['ticker'])}: {r['quantity']} {r['side'].upper()}, cost {money(r['cost'])}, "
                        f"closes {local(r['close_time'])}; awaiting an official final settlement.</li>"
                        for r in statement["orders"] if r["status"] == "open") or "<li>None.</li>"
    body = ("<!doctype html><html><head><meta charset='utf-8'><style>"
            "body{font:14px Arial,sans-serif;color:#172b3d}table{border-collapse:collapse;margin:16px 0}"
            "th,td{padding:7px;border:1px solid #ccd5df;text-align:left}th{background:#edf2f7}"
            "</style></head><body><h1>BTC15 simulation profit and loss statement</h1>"
            f"<p>As of {local(statement['as_of'])}. All amounts are simulated USD.</p>"
            f"<table>{overview_html}</table><p>{html.escape(report['note'])}</p>{changes_html}"
            f"<h2>Unsettled positions</h2><ul>{open_html}</ul>"
            "<h2>All saved transactions</h2><p>Purchases debit cash; settlements credit the payout, including $0 for a loss. "
            "The transaction history covers the whole saved account, including trades before tonight.</p>"
            "<table><tr><th>Time</th><th>Transaction</th><th>Market</th><th>Position</th><th>Cash flow</th>"
            f"<th>Cash balance</th><th>Realized P&amp;L</th></tr>{''.join(html_rows)}</table>"
            "<p>Fees are assumptions already included in purchase costs; they are not deducted twice. "
            "Unsettled positions are not treated as losses or wins. These results do not represent Robinhood fills.</p></body></html>")
    (output / "report.html").write_text(body, encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=ROOT / "data/paper.sqlite3")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--as-of", help="ISO timestamp; defaults to now")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--checkpoint", action="store_true")
    args = parser.parse_args()
    as_of = datetime.fromisoformat(args.as_of).timestamp() if args.as_of else time.time()
    if as_of > time.time() + 2:
        raise ValueError("The statement cutoff is in the future; generate the report at the scheduled time")
    statement = snapshot(args.database, as_of)
    if args.checkpoint:
        if args.output.exists():
            raise ValueError("A baseline already exists; preserve the original overnight starting point")
        write_json(args.output, {"as_of": as_of, "summary": statement["summary"]})
        print(f"Saved starting snapshot: {args.output}")
    else:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
        report = export(statement, args.output, baseline)
        print(json.dumps({"output": str(args.output.resolve()), **report}, indent=2))


if __name__ == "__main__":
    main()
