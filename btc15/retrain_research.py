"""Small prespecified chronological challenger comparison; never publishes live weights."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import time

import numpy as np

from .estimators import CANDIDATES, fit_calibrated, probabilities
from .features import Dataset, FEATURE_NAMES, LOOKBACK_SECONDS, SCHEMA
from .loss_analysis import load_dataset
from .loss_followup import score
from .model import model_hash, write_json
from .timing import SUPPORTED_SECONDS


def partitions(dataset):
    end = int(dataset.ends[-1])
    boundaries = [end-42*86400, end-28*86400, end-14*86400]
    first = [int(np.searchsorted(dataset.ends, b, side="right")) for b in boundaries]
    fit = np.flatnonzero(dataset.ends < dataset.cutoffs[first[0]]-LOOKBACK_SECONDS)
    cal = np.arange(first[0], first[1])
    cal = cal[dataset.ends[cal] < dataset.cutoffs[first[1]]-LOOKBACK_SECONDS]
    selection = np.arange(first[1], first[2])
    selection = selection[dataset.ends[selection] < dataset.cutoffs[first[2]]-LOOKBACK_SECONDS]
    test = np.arange(first[2], len(dataset.y))
    if min(map(len, (fit, cal, selection, test))) < 100:
        raise ValueError("Insufficient chronological partitions")
    return fit, cal, selection, test


def run(root, output):
    output.mkdir(parents=True, exist_ok=True)
    dataset = load_dataset(root)
    tr, ca, va, te = partitions(dataset)
    # Declared before the selection period or final test are scored.
    specs = [dict(CANDIDATES[3], name="control_recent45_regime", half_life_days=45, regime_calibration=True),
             dict(CANDIDATES[3], name="recent14_pooled_calibration", recent_days=180, half_life_days=14),
             dict(CANDIDATES[0], name="regularized_linear", recent_days=180)]
    plan = {"created_at": time.time(), "schema": SCHEMA, "candidates": specs,
        "partitions": {name: {"examples": len(ix), "first_cutoff": int(dataset.cutoffs[ix[0]]),
                              "last_settlement": int(dataset.ends[ix[-1]])}
                       for name, ix in zip(("fit", "calibration", "selection", "test"), (tr, ca, va, te))},
        "selection": "Lowest Brier on earlier selection period; final test is scored once afterward",
        "historical_reuse": True, "independent_validation": False,
        "test_quotes_available": False, "auto_publish": False}
    write_json(output/"plan.json", plan)
    fitted, validation = {}, {}
    for spec in specs:
        print("Fitting "+spec["name"], flush=True)
        model = fit_calibrated(spec, dataset, tr, ca)
        fitted[spec["name"]] = model
        validation[spec["name"]] = score(dataset, va, probabilities(model, dataset.X[va]))
        write_json(output/(spec["name"]+"_fit.json"), model)
    chosen = min(validation, key=lambda n: validation[n]["brier_score"])
    results = {}
    for name, model in fitted.items():
        p = probabilities(model, dataset.X[te])
        results[name] = score(dataset, te, p)
    print("Selection winner: "+chosen, flush=True)
    chosen_spec = next(s for s in specs if s["name"] == chosen)
    # Operational shadow refit: evaluation scores do not apply to these newer weights.
    start = int(np.searchsorted(dataset.ends, dataset.ends[-1]-7*86400, side="right"))
    dep_ca = np.arange(start, len(dataset.y))
    dep_tr = np.flatnonzero(dataset.ends < dataset.cutoffs[start]-LOOKBACK_SECONDS)
    operational = fit_calibrated(chosen_spec, dataset, dep_tr, dep_ca)
    candidate = {"schema": SCHEMA, "feature_names": list(FEATURE_NAMES), "synthetic": False,
        "created_at": time.time(), "latest_data_end": int(dataset.ends[-1]), "algorithm": chosen,
        "forecast_schedule": "every_minute", "decision_seconds_before_close": 0,
        "supported_horizons_seconds": list(SUPPORTED_SECONDS), "requires_secondary_feed": True,
        "uses_third_feed": True, **operational,
        "report": {"metrics_apply_to": "Earlier frozen evaluation fit only; this shadow refit requires prospective results",
                   "selection": validation, "historical_test": results, "release_approved": False},
        "deployment": {"method": "Research-only selected specification; 7-day calibration with 27-hour purge",
                       "requires_prospective_validation": True, "historical_test_metrics_apply": False}}
    candidate["model_id"] = model_hash(candidate)
    write_json(output/"candidate.json", candidate)
    write_json(root/"artifacts/candidates"/(candidate["model_id"]+".json"), candidate)
    report = {"selected_before_test": chosen, "selection": validation, "test": results,
              "candidate_id": candidate["model_id"], "published_to_live": False,
              "independent_validation": False, "test_metrics_are_not_trading_returns": True}
    write_json(output/"comparison.json", report)
    print(json.dumps(report, indent=2), flush=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(Path(__file__).resolve().parents[1], args.output)
