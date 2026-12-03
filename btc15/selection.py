"""Select models using past-only walk-forward folds; test labels stay outside."""

from __future__ import annotations

import numpy as np
from sklearn.metrics import accuracy_score, brier_score_loss, log_loss

from .data import iso
from .estimators import CANDIDATES, fit_calibrated, probabilities
from .features import LOOKBACK_SECONDS


def walk_forward_splits(dataset, development_end):
    """All selection folds lie inside the final classifier's training period."""
    splits = []
    for fraction in (.55, .70, .85):
        start = int(development_end * fraction)
        end = min(int(development_end * (fraction + .15)), development_end)
        calibration_start = int(start * .8)
        tr = np.where(dataset.ends[:calibration_start] < dataset.cutoffs[calibration_start] - LOOKBACK_SECONDS)[0]
        ca = np.arange(calibration_start, start)
        ca = ca[dataset.ends[ca] < dataset.cutoffs[start] - LOOKBACK_SECONDS]
        va = np.arange(start, end)
        if min(len(tr), len(ca), len(va)) < 50:
            raise ValueError("Too few windows for purged walk-forward selection")
        for indices in (tr, ca, va):
            if len(np.unique(dataset.y[indices])) < 2:
                raise ValueError("Walk-forward partition has only one outcome")
        splits.append((tr, ca, va))
    return splits


def choose_model(dataset, development_end, progress=print, candidates=CANDIDATES, metric="accuracy"):
    if development_end < 2000:
        return CANDIDATES[0], {"method": "Fixed strongly regularized model; insufficient data for search", "candidates": []}
    splits = walk_forward_splits(dataset, development_end)
    results = []
    for spec in candidates:
        truth, predictions, baseline, folds = [], [], [], []
        try:
            for tr, ca, va in splits:
                fitted = fit_calibrated(spec, dataset, tr, ca)
                p = probabilities(fitted, dataset.X[va])
                y = dataset.y[va]
                truth.extend(y.tolist())
                predictions.extend(p.tolist())
                baseline.extend((dataset.X[va, 0] >= 0).tolist())
                folds.append({"first_validation": iso(int(dataset.cutoffs[va[0]])),
                    "last_validation_settlement": iso(int(dataset.ends[va[-1]])),
                    "training_count": len(tr), "calibration_count": len(ca), "validation_count": len(va),
                    "accuracy": float(accuracy_score(y, p >= .5)),
                    "baseline_accuracy": float(accuracy_score(y, dataset.X[va, 0] >= 0))})
            p, y = np.asarray(predictions), np.asarray(truth)
            result = {"name": spec["name"], "accuracy": float(accuracy_score(y, p >= .5)),
                "brier_score": float(brier_score_loss(y, p)), "log_loss": float(log_loss(y, p)),
                "baseline_accuracy": float(accuracy_score(y, baseline)), "count": len(y), "folds": folds}
            results.append(result)
            progress(f"  {dataset.remaining_seconds // 60}m validation {spec['name']}: "
                     f"accuracy {result['accuracy']:.2%}, baseline {result['baseline_accuracy']:.2%}, "
                     f"Brier {result['brier_score']:.4f}")
        except ValueError as exc:
            results.append({"name": spec["name"], "rejected": str(exc)})
            progress(f"  Candidate {spec['name']} rejected: {exc}")
    eligible = [r for r in results if "accuracy" in r]
    if not eligible:
        raise ValueError("No candidate passed chronological selection")
    winner = sorted(eligible, key=(lambda r: (r["brier_score"], r["log_loss"], r["name"])) if metric == "brier_score"
                    else (lambda r: (-r["accuracy"], r["brier_score"], r["name"])))[0]
    spec = next(c for c in candidates if c["name"] == winner["name"])
    return spec, {"method": "Three expanding chronological folds within the fitting partition; "
                 "27-hour purges; choose " + ("lowest Brier score, tie-break by log loss" if metric == "brier_score"
                                              else "pooled validation accuracy, tie-break by Brier score"),
                 "selected": spec["name"], "candidates": results,
                 "test_labels_used_for_selection": False}


def paired_comparison(y, p, baseline, ends):
    correct = (p >= .5) == y
    baseline_correct = baseline == y
    delta = correct.astype(float) - baseline_correct
    days = np.unique(ends // 86400)
    totals = np.asarray([delta[ends // 86400 == day].sum() for day in days])
    counts = np.asarray([(ends // 86400 == day).sum() for day in days])
    rng = np.random.default_rng(4711)
    samples = rng.integers(0, len(days), size=(2000, len(days)))
    differences = totals[samples].sum(axis=1) / counts[samples].sum(axis=1)
    interval = np.quantile(differences, [.025, .975]).tolist()
    return {"accuracy_difference": float(delta.mean()),
            "model_only_correct": int((correct & ~baseline_correct).sum()),
            "baseline_only_correct": int((~correct & baseline_correct).sum()),
            "paired_daily_bootstrap_95_interval": interval, "day_blocks": len(days),
            "positive_point_estimate": bool(delta.mean() > 0),
            "interval_excludes_zero_in_favor_of_model": bool(interval[0] > 0),
            "method": "2000 paired UTC-day bootstrap samples; historical evidence only"}
