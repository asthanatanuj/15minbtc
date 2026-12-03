"""Read-only validation of every issued minute forecast, not just paper entries."""

from bisect import bisect_left
from collections import Counter, defaultdict
import csv
from datetime import datetime
from html import escape
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time

from .model import wilson, write_json
from .paper import Settings

SCHEMA = "btc15-forecast-validation-v1"
BANDS = ((.5, .6), (.6, .7), (.7, .8), (.8, .9), (.9, 1.0000001))


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def lean(p):
    return None if abs(p - .5) < 1e-12 else ("yes" if p > .5 else "no")


def correct(side, actual):
    return None if side is None or actual is None else int((side == "yes") == bool(actual))


def score(rows):
    """Callers select at most one observation per market for reliability estimates."""
    directional = [r for r in rows if r["correct"] is not None]
    wins = sum(r["correct"] for r in directional)
    return {"markets": len({r["ticker"] for r in rows}), "forecasts": len(rows),
            "directional_calls": len(directional), "wins": wins,
            "accuracy": wins / len(directional) if directional else None,
            "mean_confidence": mean(r["confidence"] for r in directional),
            "brier": mean(r["brier"] for r in rows),
            "wilson_95_descriptive": wilson(wins, len(directional))}


def confidence_bands(rows):
    result = []
    for low, high in BANDS:
        first = {}
        for r in sorted(rows, key=lambda r: (r["created_at"], r["cutoff"])):
            if low <= r["confidence"] < high:
                first.setdefault(r["ticker"], r)
        result.append({"band": f"{low:.0%}–{min(high, 1):.0%}", **score(list(first.values()))})
    return result


def trajectory(rows):
    rows = sorted(rows, key=lambda r: r["cutoff"])
    actual = rows[0]["actual_yes"]
    yes = sum(r["side"] == "yes" for r in rows)
    no = sum(r["side"] == "no" for r in rows)
    majority = "yes" if yes > no else "no" if no > yes else None
    average = mean(r["p_yes"] for r in rows)
    sides = [r["side"] for r in rows if r["side"] is not None]
    last = rows[-1]
    horizons = sorted(r["minutes_remaining"] for r in rows)
    return {"ticker": rows[0]["ticker"], "close_time": rows[0]["close_time"],
            "actual_yes": actual, "model_ids": sorted({r["model_id"] for r in rows}),
            "minutes_observed": len(rows), "complete_15_minutes": horizons == list(range(1, 16)),
            "missing_minutes_remaining": sorted(set(range(1, 16)) - set(horizons)),
            "yes_minutes": yes, "no_minutes": no, "neutral_minutes": len(rows) - yes - no,
            "correct_minutes": sum(r["correct"] == 1 for r in rows),
            "wrong_minutes": sum(r["correct"] == 0 for r in rows),
            "majority_side": majority, "majority_correct": correct(majority, actual),
            "mean_p_yes_descriptive": average, "mean_lean_correct": correct(lean(average), actual),
            "mean_minute_brier": mean(r["brier"] for r in rows),
            "mean_minute_direction_accuracy": mean(r["correct"] for r in rows if r["correct"] is not None),
            "last_p_yes": last["p_yes"], "last_correct": last["correct"],
            "direction_flips": sum(a != b for a, b in zip(sides, sides[1:])),
            "highest_wrong_confidence": max((r["confidence"] for r in rows if r["correct"] == 0), default=None)}


def trajectory_summary(markets):
    directional = [r for r in markets if r["majority_correct"] is not None]
    return {"markets": len(markets), "majority_calls": len(directional),
            "majority_wrong": sum(r["majority_correct"] == 0 for r in markets),
            "majority_accuracy": mean(r["majority_correct"] for r in directional),
            "every_directional_minute_wrong": sum(r["correct_minutes"] == 0 and r["wrong_minutes"] > 0 for r in markets),
            "equal_market_mean_brier": mean(r["mean_minute_brier"] for r in markets),
            "equal_market_mean_minute_accuracy": mean(r["mean_minute_direction_accuracy"] for r in markets
                                                       if r["mean_minute_direction_accuracy"] is not None)}


def quote_valid(q, now, cfg):
    try:
        values = [q[k] for k in ("quote_at", "received_at", "yes_bid", "yes_ask", "no_bid", "no_ask", "fee", "slippage")]
        return (all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)
                and 0 <= q["received_at"] - q["quote_at"] <= cfg.max_quote_age_seconds
                and q["received_at"] <= now and 0 <= q["fee"] < 1 and 0 <= q["slippage"] < 1
                and 0 < q["yes_bid"] <= q["yes_ask"] < 1 and 0 < q["no_bid"] <= q["no_ask"] < 1)
    except (KeyError, TypeError):
        return False


def add_quote_evaluation(row, quotes, received_times, order, cfg):
    """Entry selection uses only issued probability and subsequently received quotes."""
    created, close = row["created_at"], row["close_time"]
    start = bisect_left(received_times, created)
    q = None
    for candidate in quotes[start:]:
        if candidate["received_at"] > created + 10:
            break
        if created <= candidate["quote_at"] < close and candidate["received_at"] < close:
            q = candidate
            break
    row.update(quote_status="missing_causal_quote", quote_actionable=False,
               paper_order_at=order["opened_at"] if order else None,
               paper_order_eventually_recorded=bool(order))
    if row["side"] is None:
        row["quote_status"] = "neutral_forecast"
        return
    if q is None:
        return
    side = row["side"]
    ask, bid = q[side + "_ask"], q[side + "_bid"]
    net_edge = row["confidence"] - ask - q["fee"] - q["slippage"]
    row.update(quote_at=q["quote_at"], quote_received_at=q["received_at"], entry_ask=ask,
               quote_source=q.get("source", "Robinhood public quote feed"),
               entry_bid=bid, spread=ask-bid, fee=q["fee"], slippage=q["slippage"], estimated_net_edge=net_edge,
               paper_order_already_open=bool(order and order["opened_at"] <= q["received_at"]),
               quote_status="paired")
    if q["received_at"] > min(row["cutoff"] + cfg.entry_grace_seconds, row["cutoff"] + 60):
        row["quote_status"] = "outside_entry_window"
    elif ask >= cfg.max_entry_ask:
        row["quote_status"] = "ask_at_or_above_cap"
    elif cfg.paper_entry_policy != "confidence" and ask - bid > cfg.max_spread + 1e-12:
        row["quote_status"] = "spread_too_wide"
    elif cfg.paper_entry_policy != "confidence" and net_edge + 1e-12 < cfg.minimum_edge:
        row["quote_status"] = "net_edge_too_small"
    else:
        row["quote_actionable"] = True
    if row["correct"] is not None:
        row["quote_based_settlement_net"] = row["correct"] - ask - q["fee"] - q["slippage"]
    for horizon in (30, 60):
        due = q["quote_at"] + horizon
        followup = next((f for f in quotes if due <= f["quote_at"] <= due + 15
                         and f["quote_at"] < close and f["received_at"] < close), None)
        row[f"bid_change_{horizon}s"] = None
        row[f"round_trip_net_{horizon}s"] = None
        if followup is not None:
            change = followup[side + "_bid"] - ask
            row[f"followup_quote_at_{horizon}s"] = followup["quote_at"]
            row[f"followup_received_at_{horizon}s"] = followup["received_at"]
            row[f"followup_bid_{horizon}s"] = followup[side + "_bid"]
            row[f"bid_change_{horizon}s"] = change
            row[f"round_trip_net_{horizon}s"] = change - 2 * q["fee"] - 2 * q["slippage"]


def policy_summary(entries):
    settled = [r for r in entries if r["actual_yes"] is not None]
    result = {"selected_markets": len(entries), "settled_markets": len(settled),
              "pending_markets": len(entries)-len(settled),
              "accuracy": mean(r["correct"] for r in settled),
              "mean_confidence": mean(r["confidence"] for r in settled),
              "mean_estimated_net_edge": mean(r["estimated_net_edge"] for r in settled),
              "mean_quote_based_settlement_net_per_contract": mean(r["quote_based_settlement_net"] for r in settled),
              "winning_calls": sum(r["correct"] == 1 for r in settled),
              "losing_calls": sum(r["correct"] == 0 for r in settled)}
    for horizon in (30, 60):
        observed = [r for r in entries if r.get(f"round_trip_net_{horizon}s") is not None]
        result[f"price_followup_{horizon}s"] = {"markets": len(observed),
            "bid_above_entry_ask_fraction": mean(r[f"bid_change_{horizon}s"] > 0 for r in observed),
            "positive_after_assumed_costs_fraction": mean(r[f"round_trip_net_{horizon}s"] > 0 for r in observed),
            "mean_net_per_contract": mean(r[f"round_trip_net_{horizon}s"] for r in observed)}
    return result


def analyze(predictions, outcomes, orders, quotes, cfg, now):
    """Pure analysis: never changes model parameters, confidence, or paper orders."""
    outcome_map = {r["ticker"]: r for r in outcomes
                   if r["actual_yes"] in (0, 1) and r["close_time"] <= r["confirmed_at"] <= now}
    order_map = {r["ticker"]: r for r in orders if r["opened_at"] <= now}
    quote_map = defaultdict(list)
    for q in quotes:
        if quote_valid(q, now, cfg):
            quote_map[q["ticker"]].append(q)
    for group in quote_map.values():
        group.sort(key=lambda q: (q["received_at"], q["quote_at"]))
    quote_times = {ticker: [q["received_at"] for q in group] for ticker, group in quote_map.items()}
    rows, rejected, seen = [], Counter(), set()
    for r in sorted(predictions, key=lambda r: (r["created_at"], r["cutoff"])):
        p, cutoff, created, close = r["chosen_p"], r["cutoff"], r["created_at"], r["close_time"]
        if (not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (p, cutoff, created, close))
                or not 0 <= p <= 1 or not cutoff <= created < min(cutoff + 60, close)
                or created > now or close - cutoff not in range(60, 901, 60)):
            rejected["invalid_or_late_forecast"] += 1
            continue
        key = (r["ticker"], cutoff)
        if key in seen:
            rejected["duplicate_forecast"] += 1
            continue
        seen.add(key)
        outcome = outcome_map.get(r["ticker"])
        if outcome and outcome["close_time"] != close:
            rejected["outcome_close_mismatch"] += 1
            outcome = None
        actual = outcome["actual_yes"] if outcome else None
        side = lean(p)
        row = {"ticker": r["ticker"], "cutoff": cutoff, "created_at": created, "close_time": close,
               "created_at_local": datetime.fromtimestamp(created).astimezone().isoformat(timespec="seconds"),
               "close_time_local": datetime.fromtimestamp(close).astimezone().isoformat(timespec="seconds"),
               "minutes_remaining": (close-cutoff)//60, "model_id": r["model_id"], "p_yes": p,
               "confidence": max(p, 1-p), "side": side, "actual_yes": actual,
               "correct": correct(side, actual), "brier": (p-actual)**2 if actual is not None else None,
               "outcome_confirmed_at": outcome["confirmed_at"] if outcome else None}
        add_quote_evaluation(row, quote_map.get(r["ticker"], []), quote_times.get(r["ticker"], []),
                             order_map.get(r["ticker"]), cfg)
        rows.append(row)
    labeled = [r for r in rows if r["actual_yes"] is not None]
    groups = defaultdict(list)
    for r in labeled:
        groups[r["ticker"]].append(r)
    markets = [trajectory(group) for group in groups.values()]
    by_model = {}
    for model_id in sorted({r["model_id"] for r in labeled}):
        model_rows = [r for r in labeled if r["model_id"] == model_id]
        model_groups = defaultdict(list)
        for r in model_rows:
            model_groups[r["ticker"]].append(r)
        model_markets = [trajectory(g) for g in model_groups.values()]
        by_model[model_id] = {"all_available_trajectories": trajectory_summary(model_markets),
                            "complete_trajectories": trajectory_summary([m for m in model_markets if m["complete_15_minutes"]]),
                            "confidence_bands": confidence_bands(model_rows),
                            "by_minutes_remaining": {str(m): score([r for r in model_rows if r["minutes_remaining"] == m])
                                                     for m in range(15, 0, -1)}}
    thresholds = sorted({.7, cfg.confidence_threshold})
    policies, policy_entries, selections = {}, [], {}
    for threshold in thresholds:
        first = {}
        for r in rows:
            if r["quote_actionable"] and r["confidence"] >= threshold:
                first.setdefault(r["ticker"], r)
        entries = list(first.values())
        key = f"{threshold * 100:g}%"
        selections[key] = first
        policies[key] = policy_summary(entries)
        policy_entries += [{"policy": key, **r} for r in entries]
    lower = [r for r in selections["70%"].values() if r["confidence"] < cfg.confidence_threshold
             and not r["paper_order_already_open"]]
    common = set.intersection(*(set(v) for v in selections.values()))
    report = {"schema": SCHEMA, "generated_at": now,
              "latest_issued_model_id": rows[-1]["model_id"] if rows else None,
              "forecasts_recorded": len(rows), "labeled_forecasts": len(labeled),
              "pending_forecasts": len(rows)-len(labeled), "rejected": dict(rejected),
              "settlement_days_utc": len({int(r["close_time"]//86400) for r in labeled}),
              "all_available_trajectories": trajectory_summary(markets),
              "complete_trajectories": trajectory_summary([m for m in markets if m["complete_15_minutes"]]),
              "confidence_bands": confidence_bands(labeled), "by_model": by_model,
              "by_minutes_remaining": {str(m): score([r for r in labeled if r["minutes_remaining"] == m]) for m in range(15, 0, -1)},
              "quote_coverage": dict(Counter(r["quote_status"] for r in rows)),
              "policy_experiments": policies,
              "paired_policy_markets": {k: policy_summary([v[t] for t in sorted(common)]) for k, v in selections.items()},
              "lower_confidence_no_prior_paper_order": policy_summary(lower),
              "lower_confidence_market_ids": [r["ticker"] for r in lower],
              "rules": {"live_confidence_threshold": cfg.confidence_threshold,
                        "paper_entry_policy": cfg.paper_entry_policy, "paper_quote_source": cfg.paper_quote_source,
                        "max_entry_ask_exclusive": cfg.max_entry_ask,
                        "entry_grace_seconds": cfg.entry_grace_seconds, "max_quote_age_seconds": cfg.max_quote_age_seconds,
                        "minimum_net_edge": cfg.minimum_edge, "max_spread": cfg.max_spread,
                        "comparison_thresholds": thresholds},
              "notes": [
                  "Every issued minute forecast is scored against its own verified final 15-minute outcome, including untraded markets.",
                  "Overall wrong means a majority of observed, non-neutral minute leans were wrong. Full 15-minute coverage is reported separately.",
                  "Mean trajectory probability is descriptive; it is not a calibrated tradable probability. Missing minutes are never invented.",
                  "Confidence bins use the first observed call per market per bin, not every correlated minute. A market may appear in several bins.",
                  "Pooled scores cover all logged model versions. Per-model scores cover different market periods, not a controlled comparison of model quality.",
                  "Wilson intervals are descriptive; serially dependent markets and repeated monitoring prevent treating these as release tests.",
                  "Policies select the first eligible quoted minute per market using only entry-time information, including losers and pending outcomes.",
                  "Quotes are recorded public venue books: first fresh snapshot after issuance received within 10 seconds, before close. CSV quote_source and market identifiers distinguish venues.",
                  "Only the first paired quote is tested; this is not a replay of every intra-minute retry. Historical missing quotes remain missing.",
                  "Quote returns assume one contract, recorded entry fees/slippage, and the same assumed exit costs. Depth, fills, cash and account restrictions are not simulated.",
                  "Historical entries can use different price sources and policies; each saved paper decision records its terms. Quote counterfactuals are separate from actual paper P&L.",
                  "Confidence mode applies the ask cap without edge or spread gates. Other policies retain their configured value checks.",
                  "No-prior-paper-order status is measured at quote receipt. An order recorded later is retained in the CSV, not used to select an entry.",
                  "These are retrospective diagnostics on monitored data, not independent holdout results. They never activate weights or lower the live threshold."]}
    return report, rows, markets, policy_entries


def read_table(path, query):
    if not path.exists():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute(query)]
    finally:
        db.close()


def atomic_text(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    temp.write_text(content, encoding="utf-8")
    temp.replace(path)


def write_csv(path, rows):
    fields = list(dict.fromkeys(k for r in rows for k in r))
    output = io.StringIO(newline="")
    if fields:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in row.items()})
    atomic_text(path, output.getvalue())


def pct(value):
    return "—" if value is None else f"{value:.1%}"


def money(value):
    return "—" if value is None else f"${value:+.4f}"


def html_report(report, markets):
    complete = report["complete_trajectories"]
    overall = report["all_available_trajectories"]
    table = "".join(f"<tr><td>{escape(r['ticker'])}</td><td>{r['minutes_observed']}/15</td>"
                    f"<td>{'YES' if r['actual_yes'] else 'NO'}</td><td>{(r['majority_side'] or 'tie').upper()}</td>"
                    f"<td>{'WRONG' if r['majority_correct'] == 0 else 'correct' if r['majority_correct'] == 1 else 'tie'}</td>"
                    f"<td>{r['wrong_minutes']}</td><td>{pct(r['mean_p_yes_descriptive'])}</td>"
                    f"<td>{pct(r['highest_wrong_confidence'])}</td></tr>" for r in reversed(markets))
    bands = "".join(f"<tr><td>{r['band']}</td><td>{r['markets']}</td><td>{pct(r['mean_confidence'])}</td>"
                    f"<td>{pct(r['accuracy'])}</td></tr>" for r in report["confidence_bands"])
    policies = "".join(f"<tr><td>{escape(k)}</td><td>{r['settled_markets']}</td><td>{r['pending_markets']}</td>"
                       f"<td>{r['winning_calls']} / {r['losing_calls']}</td><td>{pct(r['accuracy'])}</td>"
                       f"<td>{money(r['mean_quote_based_settlement_net_per_contract'])}</td></tr>"
                       for k, r in report["policy_experiments"].items())
    models = "".join(f"<tr><td>{escape(k)}</td><td>{r['all_available_trajectories']['markets']}</td>"
                     f"<td>{r['all_available_trajectories']['majority_wrong']}</td>"
                     f"<td>{pct(r['all_available_trajectories']['majority_accuracy'])}</td>"
                     f"<td>{r['complete_trajectories']['markets']}</td></tr>" for k, r in report["by_model"].items())
    notes = "".join(f"<li>{escape(note)}</li>" for note in report["notes"])
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>BTC15 forecast validation</title>
<style>body{{font:16px system-ui;background:#0b131d;color:#eff5fc;max-width:1200px;margin:30px auto;padding:0 20px}}
table{{border-collapse:collapse;width:100%;margin:16px 0 30px}}th,td{{padding:9px;border-bottom:1px solid #2a3b4f;text-align:left}}
a{{color:#58e1bb}}p,li{{line-height:1.5}}th{{color:#9bb0c7}}input{{padding:8px;width:340px}}small{{color:#9bb0c7}}</style>
<h1>Every minute counts</h1><p>Updated {escape(time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(report['generated_at'])))}.
{report['labeled_forecasts']} scored forecasts across {overall['markets']} settled markets; {report['pending_forecasts']} forecasts await confirmed outcomes.</p>
<p><b>Overall wrong: {overall['majority_wrong']} / {overall['majority_calls']} markets</b> with a non-tied majority lean.
Complete 15-minute histories: {complete['markets']}; majority wrong {complete['majority_wrong']} / {complete['majority_calls']}.</p>
<p><a href="forecast_rows.csv">Every forecast and quote</a> · <a href="market_trajectories.csv">Market trajectories</a> ·
<a href="policy_entries.csv">Counterfactual entries, winners and losers</a> · <a href="report.json">Full report, per-model and per-horizon scores</a></p>
<h2>Does confidence match outcomes?</h2><p>First observed call per market per band. Separate model versions and remaining-minute scores are in the full report.</p>
<table><tr><th>Band</th><th>Markets</th><th>Mean confidence</th><th>Observed accuracy</th></tr>{bands}</table>
<h2>Model versions</h2><p>Latest issued model: {escape(report['latest_issued_model_id'] or 'none')}.
These versions ran during different market periods; this table does not establish that one set of weights is better.</p>
<table><tr><th>Model</th><th>Observed markets</th><th>Majority wrong</th><th>Majority accuracy</th><th>Complete histories</th></tr>{models}</table>
<h2>Lower-confidence entry experiment</h2><p>First eligible minute at each threshold using recorded venue asks and assumed costs.
Policy: {escape(report['rules']['paper_entry_policy'])}; quoted ask strictly below {report['rules']['max_entry_ask_exclusive'] * 100:g}¢.
One-contract quote counterfactuals; account restrictions and fills are not simulated. This does not change the live threshold.</p>
<table><tr><th>Threshold</th><th>Settled</th><th>Pending</th><th>Wins / losses</th><th>Accuracy</th><th>Mean settlement net / contract</th></tr>{policies}</table>
<h2>Market trajectories</h2><p>Overall wrong means the majority of observed minute leans lost at final settlement.
Mean YES probability describes the trajectory; it is not a new trading signal. Coverage stays visible.</p>
<label>Filter market: <input id="filter" placeholder="Ticker or WRONG" oninput="filterMarkets(this.value)"></label>
<table id="markets"><thead><tr><th>Market</th><th>Minutes</th><th>Outcome</th><th>Majority</th><th>Result</th><th>Wrong minutes</th><th>Mean YES</th><th>Peak wrong confidence</th></tr></thead><tbody>{table}</tbody></table>
<h2>How to read this</h2><ul>{notes}</ul><script>function filterMarkets(value){{
for(const row of document.querySelectorAll('#markets tbody tr')) row.hidden=!row.textContent.toLowerCase().includes(value.toLowerCase());}}</script></html>"""


def refresh(root, cfg, now=None):
    root = Path(root)
    now = time.time() if now is None else now
    predictions = read_table(root / "data/feedback.sqlite3", "SELECT ticker,cutoff,created_at,close_time,chosen_p,model_id FROM predictions ORDER BY created_at,cutoff")
    outcomes = read_table(root / "data/feedback.sqlite3", "SELECT ticker,close_time,actual_yes,confirmed_at FROM outcomes")
    orders = read_table(root / "data/paper.sqlite3", "SELECT ticker,opened_at FROM paper_orders")
    quotes = read_table(root / "data/lead.sqlite3", "SELECT * FROM quotes ORDER BY received_at,quote_at")
    quotes += read_table(root / "data/polymarket_us.sqlite3", "SELECT *, 'Polymarket US public book' source FROM quotes ORDER BY received_at,quote_at")
    report, rows, markets, entries = analyze(predictions, outcomes, orders, quotes, cfg, now)
    directory = root / "data/reports/forecast-validation/latest"
    report["files"] = {"forecasts": str(directory / "forecast_rows.csv"), "markets": str(directory / "market_trajectories.csv"),
                       "entries": str(directory / "policy_entries.csv"), "html": str(directory / "report.html")}
    write_csv(directory / "forecast_rows.csv", rows)
    write_csv(directory / "market_trajectories.csv", markets)
    write_csv(directory / "policy_entries.csv", entries)
    atomic_text(directory / "report.html", html_report(report, markets))
    write_json(directory / "report.json", report)
    write_json(root / "artifacts/forecast_validation/status.json", report)
    return report


class ForecastValidator(threading.Thread):
    def __init__(self, root, stop):
        super().__init__(daemon=True, name="btc15-forecast-validation")
        self.root, self.stop = Path(root), stop

    def run(self):
        while not self.stop.is_set():
            try:
                refresh(self.root, Settings.load(self.root / "config.json"))
            except Exception as exc:
                write_json(self.root / "artifacts/forecast_validation/error.json", {
                    "at": time.time(), "error": type(exc).__name__, "detail": str(exc)[:160],
                    "effect": "Validation report delayed; forecasts and paper trading are unaffected"})
            self.stop.wait(60)


if __name__ == "__main__":
    project = Path(__file__).resolve().parents[1]
    result = refresh(project, Settings.load(project / "config.json"))
    print(json.dumps({k: result[k] for k in ("generated_at", "labeled_forecasts", "all_available_trajectories", "policy_experiments", "files")}, indent=2))
