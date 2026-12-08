"""Reproduce frozen Terminal-pressure scores and check simulation accounting.

python -B -m btc15.terminal_pressure_audit --run <directory>
No fitting or live state changes. Writes an audit only inside the research run.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import joblib
import numpy as np
from threadpoolctl import threadpool_limits

from .terminal_pressure import (
    CONTRACT_HORIZON, PURGE, ROOT, SPOT_HORIZON, TEST_START, VALIDATION_START,
    class_metrics, class_probabilities, hashes, trade_simulation, write_json,
)


def paired_day_interval(rows, baseline, candidate):
    truth = np.array([r["spot_class"] for r in rows])
    onehot = np.eye(3)[truth]
    row_accuracy_gain = (candidate.argmax(axis=1) == truth).astype(float) - (baseline.argmax(axis=1) == truth)
    row_brier_gain = np.sum((baseline - onehot) ** 2, axis=1) - np.sum((candidate - onehot) ** 2, axis=1)
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        groups[row["close_time"]].append(i)
    days = defaultdict(list)
    for close, indices in sorted(groups.items()):
        day = datetime.fromtimestamp(close - 1, timezone.utc).strftime("%Y-%m-%d")
        days[day].append([float(np.mean(row_accuracy_gain[indices])), float(np.mean(row_brier_gain[indices]))])
    blocks = [np.array(v) for v in days.values()]
    actual = np.concatenate(blocks).mean(axis=0)
    rng = np.random.default_rng(17)
    draws = np.array([np.concatenate([blocks[i] for i in rng.integers(0, len(blocks), len(blocks))]).mean(axis=0)
                      for _ in range(4000)])
    lower, upper = np.quantile(draws, [.025, .975], axis=0)
    return dict(utc_days=len(blocks), markets=len(groups),
                accuracy_gain=float(actual[0]), accuracy_gain_daily_bootstrap_95=[float(lower[0]), float(upper[0])],
                brier_gain=float(actual[1]), brier_gain_daily_bootstrap_95=[float(lower[1]), float(upper[1])],
                qualification="Descriptive interval from a short, previously inspected historical period; not prospective proof.")


def audit(root, directory):
    data = joblib.load(directory / "dataset.joblib")
    bundle = joblib.load(directory / "models.joblib")
    report = json.loads((directory / "report.json").read_text())
    rows, x = data["rows"], data["X"]
    assert len(x) == len(rows) and x.shape[1] == len(data["feature_names"])
    assert hashes(root) == data["protocol"]["protected_hashes"]
    assert bundle["selections"] == report["selections"]
    group_phases = defaultdict(set)
    for row in rows:
        at, phase = row["decision_at"], row["phase"]
        group_phases[row["close_time"]].add(phase)
        if row["spot_label_at"] is not None:
            assert at + SPOT_HORIZON <= row["spot_label_at"] <= at + SPOT_HORIZON + 2
        if row["contract_delta"] is not None:
            q = row["exit_quote"]
            assert at + CONTRACT_HORIZON <= q["quote_at"] <= q["received_at"] <= at + CONTRACT_HORIZON + 10
        if row["quote"] is not None:
            assert row["quote"]["quote_at"] <= row["quote"]["received_at"] <= at
        if phase == "train":
            assert at + CONTRACT_HORIZON + 10 < VALIDATION_START - PURGE
        elif phase == "validation":
            assert VALIDATION_START <= at and at + CONTRACT_HORIZON + 10 < TEST_START - PURGE
        else:
            assert at >= TEST_START
    assert all(len(phases) == 1 for phases in group_phases.values())
    result = dict(accounting_reproduced=True, temporal_boundaries_checked=True,
                  model_serialization_checked=True, protected_files_unchanged=True,
                  cohort={}, quiet_before_test={}, pressure_vs_price_comparison={},
                  simulation_exit_breakdown={},
                  additional_execution_limitations=[
                      "Fixed independent 10 USD trade budgets; no portfolio cash or borrowing constraints simulated.",
                      "Bid/ask quotes are from the existing Robinhood public-quote recorder; depth and real fills are unknown.",
                      "One historical test period with three correlated UTC dates; no new model tuning during this audit.",
                  ])
    pt = ZoneInfo("America/Los_Angeles")
    for phase in ("train", "validation", "historical_test"):
        subset = [r for r in rows if r["phase"] == phase]
        result["cohort"][phase] = dict(
            first_decision_pt=datetime.fromtimestamp(subset[0]["decision_at"], pt).isoformat(),
            last_decision_pt=datetime.fromtimestamp(subset[-1]["decision_at"], pt).isoformat(),
            markets=len({r["close_time"] for r in subset}),
            rows=len(subset), queue_rows=sum(r["queue_available"] for r in subset),
            contract_eligible=sum(r["contract_eligible"] for r in subset),
            contract_missing_exit=sum(r["contract_eligible"] and r["contract_delta"] is None for r in subset))
    spot_ids = np.array([i for i, r in enumerate(rows) if r["phase"] == "historical_test" and r["spot_class"] is not None])
    spot_rows = [rows[i] for i in spot_ids]
    quiet = np.array([r["quiet_before"] for r in spot_rows])
    eligible_ids = np.array([i for i, r in enumerate(rows) if r["phase"] == "historical_test" and r["contract_eligible"]])
    eligible_rows = [rows[i] for i in eligible_ids]
    predictions = {}
    with threadpool_limits(limits=2):
        for group in data["protocol"]["feature_groups"]:
            spec = bundle["models"]["spot_" + group]
            p = class_probabilities(spec["model"], x[spot_ids][:, spec["indices"]], spec["temperature"])
            predictions[group] = p
            metrics = class_metrics(spot_rows, p)
            expected = report["spot"][group]["historical_test"]
            for name in ("accuracy", "log_loss", "brier"):
                assert abs(metrics[name] - expected[name]) < 1e-12
            if quiet.any():
                result["quiet_before_test"][group] = class_metrics(
                    [r for r, keep in zip(spot_rows, quiet) if keep], p[quiet])
            spec = bundle["models"]["contract_" + group]
            delta = np.column_stack([m.predict(x[eligible_ids][:, spec["indices"]]) for m in spec["models"]])
            for delay in (5, 15):
                simulation = trade_simulation(eligible_rows, delta, delay)
                for field in ("entries", "completed", "missing_exits", "net_zero_recovery_bound", "net_upper_missing_pay_one"):
                    assert simulation[field] == report["contract"][group]["historical_test"][f"simulation_delay_{delay}"][field]
                for trade in simulation["trades"]:
                    assert trade["quantity"] >= 1 and trade["cost"] <= 10
                    assert trade["entry_at"] >= trade["decision_at"] + delay
                    assert trade["lower_net"] >= -trade["cost"] - 1e-9
                    assert trade["upper_net"] <= trade["quantity"] - trade["cost"] + 1e-9
                economical = [t for t in simulation["trades"] if t["state"] == "closed"]
                uneconomical = [t for t in simulation["trades"] if t["state"] == "uneconomical_exit_zero_recovery"]
                result["simulation_exit_breakdown"][f"{group}_delay_{delay}"] = dict(
                    economical_simulated_sales=len(economical),
                    economical_sales_net=round(sum(t["net"] for t in economical), 4),
                    economical_profitable_sales=sum(t["net"] > 0 for t in economical),
                    uneconomical_exit_quotes=len(uneconomical),
                    assumed_zero_recovery_loss=round(sum(t["lower_net"] for t in uneconomical), 4),
                    missing_exit_quotes=simulation["missing_exits"],
                    note="Main report completed counts include observed uneconomical exits assigned zero recovery; "
                         "they do not establish actual sale fills. Missing-exit bounds retain that zero-recovery assumption.")
        baseline = predictions["prices_context"]
        for group in ("terminal", "terminal_pressure"):
            result["pressure_vs_price_comparison"][group] = paired_day_interval(spot_rows, baseline, predictions[group])
    write_json(directory / "verification.json", result)
    full = report["contract"]["terminal_pressure"]["historical_test"]
    test = result["cohort"]["historical_test"]
    summary = [
        "BTC15 TERMINAL TERMINAL MODEL RESULTS",
        "",
        "Conclusion: this experiment did not demonstrate useful early movement prediction",
        "or a profitable contract-trading rule. Models remain isolated research artifacts.",
        "",
        "DATA AND METHOD",
        f"Raw executed trades: {report['data_summary']['raw_trades']:,}",
        f"Decision points: {len(rows):,}; recorded features: {x.shape[1]}",
        f"Test period Pacific: {test['first_decision_pt']} through {test['last_decision_pt']}",
        f"Test market windows: {test['markets']}",
        "Earlier dates trained the models; a separate validation period selected models",
        "and softened probabilities. Three-hour embargoes separate the periods.",
        "These dates were already used in project research; this is historical development evidence.",
        "",
        "NEXT-MINUTE BITCOIN MOVEMENT",
        "Three classes: DOWN, FLAT, UP. Meaningful threshold is the larger of 2 basis",
        "points or half the past-15-minute estimate of one-minute volatility.",
    ]
    for name, label in (("prices_context", "Prices and contract context"),
                        ("terminal", "Prices plus terminal indicators"),
                        ("terminal_pressure", "Terminal plus depth, queue and cross-venue pressure")):
        m = report["spot"][name]["historical_test"]
        summary.append(f"{label}: {100*m['accuracy']:.2f}% class accuracy; "
                       f"{100*m['direction_accuracy_on_nonflat']:.2f}% direction accuracy on nonflat outcomes.")
    prior = report["baselines"]["training_prior_spot"]
    summary += [
        f"Always choosing the training-majority class: {100*prior['accuracy']:.2f}% class accuracy.",
        "All accuracies weight each 15-minute market window equally.",
        "The full model slightly improved probability scores, but the short daily-block",
        "comparison interval includes no improvement.",
        "Early warnings: zero met the fixed 60% directional-probability requirement while",
        "the preceding 30-second price move was small. This provides no measured warning-time gain.",
        "",
        "TWO-MINUTE CONTRACT RESALE",
        "Independent 10 USD whole-contract budgets; one entry per contract; buy the ask",
        "and sell the later bid, with existing Gold fee assumptions and 1 cent adverse",
        "slippage on each leg. Quotes do not establish depth or real fills.",
    ]
    for delay in (5, 15):
        s = full[f"simulation_delay_{delay}"]
        b = result["simulation_exit_breakdown"][f"terminal_pressure_delay_{delay}"]
        summary += [
            f"Full model, {delay}-second entry delay: {s['entries']} entries; "
            f"{s['completed']} observed exit quotes; {s['missing_exits']} missing exit quotes.",
            f"Economical simulated sales: {b['economical_simulated_sales']}; "
            f"profitable: {b['economical_profitable_sales']}; net: {b['economical_sales_net']:.2f} USD.",
            f"Uneconomical exit quotes: {b['uneconomical_exit_quotes']}; "
            f"assumed zero-recovery loss: {b['assumed_zero_recovery_loss']:.2f} USD.",
            f"Combined observed-quote net using that assumption: {s['completed_net']:.2f} USD.",
            f"Missing-exit bounds for all entries: {s['net_zero_recovery_bound']:.2f} to "
            f"{s['net_upper_missing_pay_one']:.2f} USD. The lower bound assumes zero recovery;",
            "the upper bound assumes full 1 USD payout on missing exits. Both retain zero recovery",
            "for uneconomical exits. These are assumptions, not actual verified fills.",
        ]
    summary += [
        f"Full-model bid forecast mean absolute error: {full['mean_absolute_bid_error_cents']:.2f} cents.",
        "Unchanged-bid control error: "
        f"{report['baselines']['unchanged_contract_bid']['mean_absolute_bid_error_cents']:.2f} cents.",
        "",
        "LIMITS AND VERIFICATION",
        f"Only {result['cohort']['train']['queue_rows']:,} training decisions had complete queue inputs",
        "(approximately 14.5 hours at the 30-second sampling interval).",
        "Nearby forecasts are correlated, and the historical test covers three UTC dates.",
        "Frozen models reproduced their saved scores and simulated accounting.",
        "Protected live models, configuration and trial files retained their original hashes.",
        "",
        "FILES",
        "models.joblib: trained research models and feature names",
        "protocol.json: choices fixed before fitting",
        "report.json: model comparisons, daily scores and execution stress results",
        "verification.json: temporal/accounting audit and paired comparison intervals",
        "historical_test_predictions.json: individual saved test forecasts",
        "*_trades_delay*.json: individual simulated trades",
    ]
    (directory / "results.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    audit(ROOT, args.run)


if __name__ == "__main__":
    main()
