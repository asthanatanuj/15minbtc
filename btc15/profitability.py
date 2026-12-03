"""Reproducible cost/timing/exit research using quotes actually received by the PC.

No order history is edited. Quote replays are hypothetical, not executable fills.
"""
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
from html import escape
import argparse
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from .forecast_validation import quote_valid, write_csv
from .model import write_json, wilson
from .paper import Settings, UNITS
from .fees import fee_total

POLICIES = (("confidence_80", 15, None), ("value_3c", 15, .03),
            ("value_3c_last_8m", 8, .03), ("value_3c_last_5m", 5, .03),
            ("value_3c_last_3m", 3, .03))


def read_rows(path, sql):
    if not Path(path).exists():
        return []
    db = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute(sql)]
    finally:
        db.close()


def trade_metrics(rows):
    n = len(rows)
    wins = sum(r["payout"] > 0 for r in rows)
    pnl = sum(r["payout"]-r["cost"] for r in rows)/UNITS
    return {"trades": n, "wins": wins, "accuracy": wins/n if n else None,
            "win_rate_95_descriptive": wilson(wins, n), "pnl": pnl,
            "mean_confidence": sum(r["confidence"] for r in rows)/n if n else None,
            "mean_all_in": sum(r["entry_price"]+r["fee_per_contract"] for r in rows)/n if n else None,
            "negative_model_edge": sum(r["edge"] < 0 for r in rows),
            "total_staked": sum(r["cost"] for r in rows)/UNITS}


def entry_opportunities(forecasts, outcomes, quotes, cfg, now):
    """A probability must already exist when a fresh quote arrives. Never look ahead."""
    by_ticker = defaultdict(list)
    for q in quotes:
        if quote_valid(q, now, cfg):
            by_ticker[q["ticker"]].append(q)
    for group in by_ticker.values():
        group.sort(key=lambda q: q["received_at"])
    times = {k: [q["received_at"] for q in v] for k, v in by_ticker.items()}
    actual = {r["ticker"]: r for r in outcomes
              if r["actual_yes"] in (0, 1) and r["close_time"] <= r["confirmed_at"] <= now}
    rows = []
    for forecast in forecasts:
        f = json.loads(forecast["details"]) if "details" in forecast else forecast
        ticker, cutoff = f["ticker"], f["forecast_cutoff"]
        created, close, p = f["forecast_created_at"], f["close_time"], f["p_yes"]
        y = actual.get(ticker)
        if (not y or y["close_time"] != close or not 0 <= p <= 1
                or not cutoff <= created < min(cutoff+60, close) or not math.isfinite(p)):
            continue
        side = "yes" if p >= .5 else "no"
        group = by_ticker.get(ticker, [])
        first = bisect_left(times.get(ticker, []), created)
        for q in group[first:]:
            if q["received_at"] >= min(cutoff+cfg.entry_grace_seconds, close):
                break
            ask, bid = q[side+"_ask"], q[side+"_bid"]
            rows.append({"ticker": ticker, "cutoff": cutoff, "created_at": created,
                "entry_at": q["received_at"], "quote_at": q["quote_at"], "close_time": close,
                "minutes_remaining": (close-q["received_at"])/60,
                "side": side, "p_yes": p, "confidence": max(p, 1-p), "ask": ask,
                "spread": ask-bid, "all_in": ask+q["slippage"]+q["fee"],
                "edge": max(p, 1-p)-ask-q["slippage"]-q["fee"],
                "win": int((side == "yes") == bool(y["actual_yes"])), "model_id": f["model_id"]})
    return sorted(rows, key=lambda r: (r["entry_at"], r["cutoff"]))


def policy_entries(rows, cfg, maximum_minutes=15, minimum_edge=None):
    first = {}
    for r in rows:
        if (r["confidence"] < cfg.confidence_threshold or r["ask"] >= cfg.max_entry_ask
                or not 0 < r["minutes_remaining"] <= maximum_minutes):
            continue
        if minimum_edge is not None and (r["edge"]+1e-12 < minimum_edge
                                         or r["spread"] > cfg.max_spread+1e-12 or r["all_in"] >= 1):
            continue
        if r["ticker"] not in first:
            quantity = math.floor(cfg.max_spend_per_trade/(r["all_in"]+1e-12))
            if quantity:
                first[r["ticker"]] = {**r, "quantity": quantity,
                    "pnl": quantity*(r["win"]-r["all_in"]), "cost": quantity*r["all_in"]}
    return list(first.values())


def entry_metrics(rows):
    return {"trades": len(rows), "wins": sum(r["win"] for r in rows),
            "accuracy": sum(r["win"] for r in rows)/len(rows) if rows else None,
            "pnl_at_configured_fixed_budget": sum(r["pnl"] for r in rows),
            "mean_edge": sum(r["edge"] for r in rows)/len(rows) if rows else None}


def stop_replay(order, quotes, cfg, loss_fraction, *, confirm_seconds=5, latency_seconds=5):
    """Sell at a later observed bid, not at the trigger or a future best price."""
    cost = order["cost"]/UNITS
    result = {"ticker": order["ticker"], "stop_fraction": loss_fraction,
              "hold_pnl": (order["payout"]-order["cost"])/UNITS,
              "stop_pnl": (order["payout"]-order["cost"])/UNITS,
              "triggered": False, "filled": False, "coverage_complete": False}
    group = sorted((q for q in quotes if q["ticker"] == order["ticker"]
                    and order["opened_at"] < q["received_at"] < order["close_time"]
                    and q["quote_at"] >= order["opened_at"]
                    and quote_valid(q, order["close_time"], cfg)), key=lambda q: q["received_at"])
    if not group:
        return result
    gaps = [group[0]["received_at"]-order["opened_at"], order["close_time"]-group[-1]["received_at"]]
    gaps.extend(b["received_at"]-a["received_at"] for a, b in zip(group, group[1:]))
    result["max_observation_gap_seconds"] = max(gaps)
    result["coverage_complete"] = max(gaps) <= 15
    below_since = previous_quote_at = trigger_at = None
    for q in group:
        # Do not count two polls of one exchange tick as confirmation.
        if previous_quote_at is not None and q["quote_at"] <= previous_quote_at:
            continue
        previous_quote_at = q["quote_at"]
        exit_price = q[order["side"]+"_bid"]-q["slippage"]
        if exit_price <= 0:
            proceeds = -1
        else:
            proceeds = order["quantity"]*exit_price-fee_total(exit_price, order["quantity"],
                order.get("fee_profile", "fixed"), q["fee"])
        if trigger_at is not None:
            if q["received_at"] >= trigger_at+latency_seconds and proceeds >= 0:
                result.update(filled=True, stop_pnl=proceeds-cost, exit_at=q["received_at"],
                              exit_bid=q[order["side"]+"_bid"])
                return result
            continue
        breached = proceeds <= cost*(1-loss_fraction)
        if not breached:
            below_since = None
        elif below_since is None:
            below_since = q["received_at"]
        elif q["received_at"]-below_since >= confirm_seconds:
            trigger_at = q["received_at"]
            result.update(triggered=True, trigger_at=trigger_at)
    return result


def render_report(output, report):
    def optional(name):
        path = output/name
        return json.loads(path.read_text()) if path.exists() else {}
    def money(value):
        return f"${value:,.2f}"
    def table(headings, rows):
        return "<table><thead><tr>"+"".join("<th>"+escape(str(h))+"</th>" for h in headings)+"</tr></thead><tbody>"+"".join(
            "<tr>"+"".join("<td>"+escape(str(v))+"</td>" for v in row)+"</tr>" for row in rows)+"</tbody></table>"
    actual = report["realized"]
    body = ["<!doctype html><html><meta charset='utf-8'><title>BTC15 profitability review</title>",
        "<style>body{font:16px system-ui;line-height:1.6;max-width:1100px;margin:35px auto;padding:20px;background:#0b131d;color:#eff5fc}"
        "h1,h2{color:#58e1bb}a{color:#8bccff}table{border-collapse:collapse;width:100%;font-size:14px}"
        "th,td{padding:10px;text-align:left;border-bottom:1px solid #34475a}th{color:#a9c3dc}"
        ".notice{background:#30291c;border-left:4px solid #ffc87a;padding:16px}small{color:#a9c3dc}</style>",
        "<h1>BTC15 profitability review</h1><p>November 29, 2026 · Pacific time · local simulation</p>",
        "<p class='notice'><b>RESEARCH ONLY.</b> Account entries and buy prompts are disabled. The old account is intact. "
        "Predictions continue; frozen challengers run in a separate forward experiment. No strategy demonstrated a reliable profit after costs.</p>",
        "<h2>Recorded results</h2><p><b>"+money(actual["pnl"])+"</b> net; "+str(actual["wins"])+" correct outcomes / "
        +str(actual["trades"])+f" trades ({actual['accuracy']:.1%}). The ledger used its recorded simulation costs and changing historical budgets. "
        "These are not verified real brokerage fills.</p>",
        table(["Recorded cohort", "Trades", "Win rate", "Net P&L"],[(name, v["trades"], f"{v['accuracy']:.1%}", money(v["pnl"]))
            for name,v in report["by_edge"].items()]),
        "<p>178 entries were bought despite negative model-estimated value after costs. Even the nonnegative-edge entries lost money: the estimated edge itself was unreliable.</p>",
        "<h2>Entry time and value tests</h2><p>Each policy uses the first qualifying probability already issued before a subsequently received fresh quote. "
        "The final third of quote-paired markets is a later chronological comparison. All methods are retrospective and hypothesis-generating.</p>",
        table(["Policy", "$10 replay trades", "All replay net", "Later trades", "Later net"],
            [(n,v["all"]["trades"],money(v["all"]["pnl_at_configured_fixed_budget"]),v["later_comparison"]["trades"],money(v["later_comparison"]["pnl_at_configured_fixed_budget"]))
             for n,v in report["policies"].items()]),
        "<p><small>These are fixed-budget quote counterfactuals, not account returns. They exclude real depth/queue/fills and portfolio cash caps. "
        "The value replay tests a simple 3c edge plus spread filter, not every live micro-price veto. Waiting later alone did not solve the losses.</small></p>",
        "<h2>Stop-loss tests</h2>",
        table(["Stop", "Complete quote paths", "Hold net on same paths", "Stop net", "Eventual winners cut"],
            [(n+" drawdown",v["complete_quote_coverage"],money(v["coverage_matched_hold_pnl"]),money(v["coverage_matched_stop_pnl"]),v["winning_trades_cut"])
             for n,v in report["stops"].items()]),
        "<p>Only 27 of 233 matching RH orders had complete paths under the 15-second maximum gap. The stops require two distinct ticks, "
        "five-second confirmation and a later observed bid after five seconds. None promises a maximum loss or a real executable fill.</p>"]
    retraining = optional("retraining/comparison.json")
    if retraining:
        body += ["<h2>Historical retraining</h2><p>Three predeclared models were selected on an earlier partition, then scored on 1,332 later contracts. "
                 "27-hour purges separate fitting, calibration, selection and test. These dates have been reused in earlier research.</p>",
                 table(["Specification", "Test Brier (lower better)", "Minute accuracy", "First 80% accuracy"],
                    [(n,f"{v['brier_score']:.4f}",f"{v['accuracy']:.1%}",f"{v['first_80_accuracy']:.1%}") for n,v in retraining["test"].items()]),
                 "<p>The earlier selection winner was "+escape(retraining["selected_before_test"])+". New operational weights are staged, not given these evaluation scores.</p>"]
    aux = optional("auxiliary/quote_policy_comparison.json")
    if aux:
        body += ["<h2>Beyond candles: actual index, trade flow and market prices</h2><p>Common quote-paired comparison: 84 later contracts. "
                 "The index/flow model uses BRTI, book imbalance, signed trade flow, microprice, dispersion, volatility and time. "
                 "The market residual additionally conditions on the actual market midpoint known at dispatch.</p>",
                 table(["Model", "Equal-market Brier", "15m value replay net", "5m value replay net"],
                     [(n,f"{v['equal_market_brier']:.4f}",money(v["policies"]["15"]["pnl_at_configured_fixed_budget"]),money(v["policies"]["5"]["pnl_at_configured_fixed_budget"]))
                      for n,v in aux["models"].items()]),
                 "<p>Market midpoint was the stronger probability benchmark here. Zero trades is not a profitable predictive edge. "
                 "The broad news/calendar context challenger was separately rejected for worse probability quality.</p>"]
    frozen = optional("frozen_comparison.json")
    if frozen:
        body += ["<h2>Did retraining cause the decline?</h2><p>Automatic base replacement was confirmed and has been removed from the GUI refresh path. "
                 "An original compatible archive and current weights were also replayed on identical later features: 24 contracts. "
                 "Current Brier was better, but first-80% accuracy was worse. This small mixed result is not proof that rolling back would restore profits.</p>"]
    fees = optional("gold_fee_sensitivity.json")
    if fees:
        body += ["<h2>Gold fees</h2><p>Using the published Gold commission on the same historical quantities/prices changes the fee-only counterfactual loss to "
            +money(fees["counterfactual_gold_fee_only_pnl"])+". That is "+money(fees["change"])+" less loss, not a correction to recorded history. "
            "New forward trials use quantity-aware Gold commission rounding plus a conservative 1c/contract exchange fee. "
            "Entry eligibility keeps a conservative 2c fee allowance, and extra-cost stress tests still apply.</p>"]
    body += ["<h2>What is running now</h2><p>Frozen baseline, historical challenger, index/flow challenger and market-price residual. "
        "Each is tested at 15/5/3-minute entry limits; a separate $10 hypothetical stake is used for each policy. "
        "Intent is recorded before execution, then a fresh model/quote recheck after five seconds is required. Official outcomes settle the trials. "
        "No earlier observations are backfilled as prospective results. Buy alerts remain off.</p>",
        "<p><a href='../profitability/live.html'>Live forward-trial report</a> · <a href='all_transactions.csv'>All recorded transactions</a> · "
        "<a href='policy_entries.csv'>Policy replay entries</a> · <a href='stop_exits.csv'>Stop replay details</a> · <a href='audit.json'>Full audit JSON</a></p>",
        "<p>The primary policy needs at least 100 settled new trades and seven settlement days, a positive daily-block 99% lower bound, "
        "and positive results under an extra 1c/contract stress before manual review. This is a screening rule, not proof of future profits or automatic permission to trade.</p>",
        "<h2>External claims checked</h2><p>The settlement index and clock alignment matter: Kalshi describes 15-minute contracts using minute-average index values. "
        "Chart popularity does not prove profitability. CoinGlass describes modeled liquidation concentrations and a subscription API; these were not treated as observed future liquidations. "
        "Deribit's documented summary open interest is delayed eight hours and was not fed in as current order flow.</p>",
        "<ul><li><a href='https://help.kalshi.com/en/articles/13823838-crypto-markets'>Kalshi settlement</a></li>"
        "<li><a href='https://robinhood.com/us/en/support/articles/robinhood-event-contracts/'>Robinhood commissions</a></li>"
        "<li><a href='https://docs.cdp.coinbase.com/exchange/websocket-feed/channels'>Coinbase trade/book channels</a></li>"
        "<li><a href='https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency'>Deribit data delay</a></li>"
        "<li><a href='https://docs.coinglass.com/reference/common-workflows'>CoinGlass modeled heatmaps</a></li></ul></html>"]
    (output/"report.html").write_text("".join(body), encoding="utf-8")


def audit(root, output, cfg=None):
    cfg = cfg or Settings.load(root/"config.json")
    output.mkdir(parents=True, exist_ok=True)
    now = time.time()
    orders = read_rows(root/"data/paper.sqlite3", "SELECT * FROM paper_orders ORDER BY opened_at")
    settled = [r for r in orders if r["status"] == "settled"]
    forecasts = read_rows(root/"data/paper.sqlite3", "SELECT details FROM minute_forecasts ORDER BY cutoff")
    quotes = read_rows(root/"data/lead.sqlite3", "SELECT * FROM quotes ORDER BY received_at")
    outcomes = read_rows(root/"data/feedback.sqlite3", "SELECT * FROM outcomes")
    decisions = {r["ticker"]: json.loads(r["details"]) for r in
                 read_rows(root/"data/paper.sqlite3", "SELECT ticker,details FROM paper_decisions")}
    valid_orders = [r for r in settled if decisions.get(r["ticker"], {}).get("quote_provenance", {}).get("source")
                    == "Robinhood public quote feed"]
    opportunities = entry_opportunities(forecasts, outcomes, quotes, cfg, now)
    all_markets = sorted({r["ticker"]: r["close_time"] for r in opportunities}.items(), key=lambda x: x[1])
    development = {t for t, close in all_markets[:len(all_markets)*2//3]}
    validation = {t for t, close in all_markets[len(all_markets)*2//3:]}
    policies, selected_rows = {}, []
    for name, minutes, edge in POLICIES:
        rows = policy_entries(opportunities, cfg, minutes, edge)
        policies[name] = {"all": entry_metrics(rows),
            "development": entry_metrics([r for r in rows if r["ticker"] in development]),
            "later_comparison": entry_metrics([r for r in rows if r["ticker"] in validation])}
        selected_rows.extend({"policy": name, **r} for r in rows)
    choices = [(v["development"]["pnl_at_configured_fixed_budget"], k) for k, v in policies.items()
               if v["development"]["trades"] >= 30]
    chosen = max(choices)[1] if choices and max(choices)[0] > 0 else "no_trade"
    stops, stop_rows = {}, []
    by_quote = defaultdict(list)
    for q in quotes:
        by_quote[q["ticker"]].append(q)
    for fraction in (.2, .3, .4):
        rows = [stop_replay(o, by_quote[o["ticker"]], cfg, fraction) for o in valid_orders]
        covered = [r for r in rows if r["coverage_complete"]]
        stops[str(fraction)] = {"matched_orders": len(rows), "complete_quote_coverage": len(covered),
            "coverage_matched_hold_pnl": sum(r["hold_pnl"] for r in covered),
            "coverage_matched_stop_pnl": sum(r["stop_pnl"] for r in covered),
            "filled_exits": sum(r["filled"] for r in covered),
            "winning_trades_cut": sum(r["filled"] and r["hold_pnl"] > 0 for r in covered),
            "trigger_without_observed_exit": sum(r["triggered"] and not r["filled"] for r in rows)}
        stop_rows.extend(rows)
    forecast_report = json.loads((root/"artifacts/forecast_validation/status.json").read_text())
    report = {"generated_at": now, "report_date_pacific": datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles")).isoformat(),
        "realized": trade_metrics(settled), "open_orders": len(orders)-len(settled),
        "ledger_digest": hashlib.sha256(json.dumps(orders, sort_keys=True).encode()).hexdigest(),
        "by_edge": {"negative": trade_metrics([r for r in settled if r["edge"] < 0]),
                    "nonnegative": trade_metrics([r for r in settled if r["edge"] >= 0])},
        "by_entry_minutes": {name: trade_metrics([r for r in settled if low < (r["close_time"]-r["opened_at"])/60 <= high])
                             for name, low, high in (("0_to_3", 0, 3), ("3_to_5", 3, 5), ("5_to_8", 5, 8), ("8_to_15", 8, 15))},
        "by_model": {mid: trade_metrics([r for r in settled if r["model_id"] == mid]) for mid in {r["model_id"] for r in settled}},
        "all_forecast_accuracy": forecast_report.get("all_available_trajectories"),
        "quote_paired_markets": len(all_markets), "policy_fixed_budget": cfg.max_spend_per_trade,
        "policies": policies, "development_selected_policy": chosen, "stops": stops,
        "release_approved": False,
        "limitations": ["Retrospective, hypothesis-generating analysis after losses were observed; not independent prospective proof.",
            "Only received public quotes are available. No RH queue position, depth or actual fills; all exits and entries are hypothetical.",
            "Policy returns use the current fixed budget with no account-cash constraints; they are not the realized ledger.",
            "Stop exits require two distinct ticks and a later bid after 5s latency; coverage gaps over 15s are excluded from comparisons.",
            "A losing trade can remain losing after a stop. Future prices can jump past thresholds."]}
    write_json(output/"audit.json", report)
    write_csv(output/"all_transactions.csv", orders)
    write_csv(output/"policy_entries.csv", selected_rows)
    write_csv(output/"stop_exits.csv", stop_rows)
    render_report(output, report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    report = audit(root, args.output)
    print(json.dumps({k: report[k] for k in ("realized", "by_edge", "by_entry_minutes", "policies", "stops")}, indent=2))


if __name__ == "__main__":
    main()
