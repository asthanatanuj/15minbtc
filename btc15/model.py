"""Chronological training, separate probability calibration and held-out scoring."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import time
from pathlib import Path

import numpy as np
from sklearn.metrics import accuracy_score, brier_score_loss, log_loss

from .data import iso
from .features import BASE_FEATURE_NAMES, Dataset, FEATURE_NAMES, LOOKBACK_SECONDS, SCHEMA
from .timing import SUPPORTED_SECONDS, validate_horizon
from .estimators import CANDIDATES, fit_calibrated, probabilities
from .crossvenue import CROSS_NAMES
from .selection import choose_model, paired_comparison


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    for attempt in range(8):
        try:
            temp.replace(path)
            return
        except PermissionError:
            if attempt >= 7:
                raise
            time.sleep(0.02 * (attempt + 1))


def wilson(wins: int, count: int) -> list[float] | None:
    if not count:
        return None
    p = wins / count
    z2 = 1.96 ** 2
    midpoint = (p + z2 / (2 * count)) / (1 + z2 / count)
    radius = 1.96 * math.sqrt(p * (1 - p) / count + z2 / (4 * count ** 2)) / (1 + z2 / count)
    return [midpoint - radius, midpoint + radius]


def subgroup(y: np.ndarray, probabilities: np.ndarray, mask: np.ndarray) -> dict:
    confidence = np.maximum(probabilities, 1 - probabilities)
    count = int(mask.sum())
    correct = (probabilities >= 0.5) == y
    wins = int(correct[mask].sum())
    return {"count": count, "wins": wins, "accuracy": wins / count if count else None,
            "mean_predicted_confidence": float(confidence[mask].mean()) if count else None,
            "wilson_95_interval": wilson(wins, count)}


def uses_calendar_split(dataset: Dataset) -> bool:
    return len(dataset.y) >= 5000 and dataset.ends[-1] - dataset.ends[0] >= 60 * 86400


def chronological_split(dataset: Dataset) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if dataset.remaining_seconds == 0:
        valid = np.isin(dataset.ends - dataset.cutoffs, SUPPORTED_SECONDS).all()
    else:
        validate_horizon(dataset.remaining_seconds)
        valid = np.all(dataset.ends - dataset.cutoffs == dataset.remaining_seconds)
    if not valid:
        raise ValueError("Dataset labels and decision horizon do not match")
    n = len(dataset.y)
    if n < 500:
        raise ValueError(f"Only {n} complete windows; collect at least 500 (prefer 30+ days)")
    if not np.all(np.diff(dataset.cutoffs) > 0):
        raise ValueError("Dataset must contain unique windows in chronological order")
    if uses_calendar_split(dataset):
        # Keep the evaluation recent when expanding history to a year. A fixed
        # final fortnight avoids leaving the live classifier months out of date.
        split1 = int(np.searchsorted(dataset.ends, dataset.ends[-1] - 28 * 86400, side="right"))
        split2 = int(np.searchsorted(dataset.ends, dataset.ends[-1] - 14 * 86400, side="right"))
    else:
        split1, split2 = int(n * 0.6), int(n * 0.8)
    # Leave the full context between the last target in a partition and the first
    # decision in the next. This also separates overlapping feature lookbacks.
    train = np.where(dataset.ends < dataset.cutoffs[split1] - LOOKBACK_SECONDS)[0]
    calibration = np.arange(split1, split2)
    calibration = calibration[
        dataset.ends[calibration] < dataset.cutoffs[split2] - LOOKBACK_SECONDS]
    test = np.arange(split2, n)
    for name, indices in (("training", train), ("calibration", calibration), ("test", test)):
        if len(indices) < 50 or len(np.unique(dataset.y[indices])) < 2:
            raise ValueError(f"Need at least 50 examples and both outcomes in {name}")
    return train, calibration, test


def train(dataset: Dataset, directory: Path, threshold: float = 0.8,
          synthetic: bool = False, progress=print, pattern_focus=None) -> dict:
    tr, ca, te = chronological_split(dataset)
    if dataset.X.shape[1] != len(FEATURE_NAMES):
        raise ValueError("Dataset does not match the multiscale feature schema")
    prior = {**CANDIDATES[3], "name": "prior_two_venue_depth2",
             "feature_indices": list(range(len(BASE_FEATURE_NAMES) + len(CROSS_NAMES))) + [len(FEATURE_NAMES) - 1]}
    regime = {**CANDIDATES[3], "name": "regime_calibrated_depth2", "regime_calibration": True}
    recent = {**regime, "name": "recent_weighted_regime_depth2", "half_life_days": 45}
    candidates = (prior, CANDIDATES[3], CANDIDATES[4], regime, recent) if dataset.remaining_seconds == 0 else CANDIDATES
    if pattern_focus is not None and dataset.remaining_seconds == 0 and not synthetic:
        # Keep the incumbent specification as a comparator. Bounded emphasis
        # is applied only to fitting rows, never to calibration/test metrics.
        focused = tuple({**recent, "name": f"loss_focus_{multiplier}x_depth2",
                         "loss_pattern_focus": {**pattern_focus, "maximum_multiplier": float(multiplier)}}
                        for multiplier in (2, 3))
        candidates = (recent,) + focused
    write_json(directory / "training_plan.json", {
        "schema": SCHEMA, "candidates": list(candidates), "feature_names": list(FEATURE_NAMES),
        "horizon_seconds": dataset.remaining_seconds, "test_count": len(te),
        "first_test_decision": iso(int(dataset.cutoffs[te[0]])),
        "test_policy": "Select on past walk-forward folds, calibrate on a later partition, "
                       "then score the selected frozen model once. No test refit.",
        "historical_reuse": "Some recent dates appeared in earlier project evaluations. "
                            "A new prospective period is required for independent confirmation.",
        "loss_pattern_focus": pattern_focus})
    if synthetic:
        spec, selection = CANDIDATES[0], {"method": "Fixed model for synthetic smoke test"}
    else:
        spec, selection = choose_model(dataset, int(tr[-1]) + 1, progress, candidates,
                                       "brier_score" if dataset.remaining_seconds == 0 else "accuracy")
    fitted = fit_calibrated(spec, dataset, tr, ca)
    # Legacy one-hour model is an ablation/comparator, never a test-time selector.
    legacy = fit_calibrated({"kind": "linear", "C": .25, "features": 18}, dataset, tr, ca)
    p = probabilities(fitted, dataset.X[te])
    legacy_p = probabilities(legacy, dataset.X[te])
    y = dataset.y[te]
    confidence = np.maximum(p, 1 - p)

    def partition(indices: np.ndarray) -> dict:
        return {"count": len(indices), "first_decision": iso(int(dataset.cutoffs[indices[0]])),
                "last_settlement": iso(int(dataset.ends[indices[-1]]))}

    high = confidence >= threshold
    secondary_available = not synthetic and bool(np.any(dataset.X[:, len(BASE_FEATURE_NAMES):len(BASE_FEATURE_NAMES) + len(CROSS_NAMES)]))
    selected_features = spec.get("feature_indices", list(range(len(FEATURE_NAMES))))
    uses_secondary = secondary_available and any(i in selected_features for i in range(len(BASE_FEATURE_NAMES), len(BASE_FEATURE_NAMES) + len(CROSS_NAMES)))
    third_available = not synthetic and bool(np.any(dataset.X[:, FEATURE_NAMES.index("bitfinex_available")]))
    uses_third = third_available and FEATURE_NAMES.index("bitfinex_available") in selected_features
    report = {
        "synthetic": synthetic,
        "target": ("Synthetic generated outcomes; not official market data" if synthetic else
                   "Official KXBTC15M Yes/No outcome; CF Benchmarks BRTI settlement"),
        "input": ("Synthetic generated minute candles" if synthetic else
                  "Completed Coinbase BTC-USD candles aggregated across 1m/5m/15m/1h/3h; "
                  "rolling context through 24h plus published target price" +
                  ("; independent Bitstamp BTC/USD minute prices, volume and cross-venue basis" if uses_secondary else "")),
        "algorithm": spec["name"], "feature_count": len(FEATURE_NAMES),
        "data_sources": (["Synthetic generated data"] if synthetic else
                         ["Kalshi verified final outcomes and target prices", "Coinbase BTC-USD completed minute bars"] +
                         (["Bitstamp BTC/USD completed minute bars"] if secondary_available else [])),
        "uses_secondary_feed": uses_secondary,
        "uses_third_feed": uses_third,
        "regimes": ["range", "quiet", "trend", "reversal"],
        "recent_weighting_half_life_days": spec.get("half_life_days"),
        "loss_pattern_emphasis": spec.get("loss_pattern_focus"),
        "context_hours": LOOKBACK_SECONDS // 3600,
        "feature_timeframes_minutes": [1, 5, 15, 60, 180, 360, 720, 1440],
        "model_selection": selection,
        "decision_seconds_before_close": dataset.remaining_seconds,
        "complete_windows": len(dataset.y), "skipped_windows": dataset.skipped,
        "split": {"training": partition(tr), "calibration": partition(ca), "test": partition(te),
                  "gap_seconds": LOOKBACK_SECONDS,
                  "method": ("Final 14 calendar days held out; preceding 14 days reserved for calibration; "
                             "earlier data for training; purged boundaries; no test refit"
                             if uses_calendar_split(dataset) else
                             "60/20/20 chronological split with purged boundaries; no refit on test")},
        "held_out": {
            "accuracy": float(accuracy_score(y, p >= 0.5)),
            "brier_score": float(brier_score_loss(y, p)),
            "log_loss": float(log_loss(y, p, labels=[0, 1])),
            "continue_current_side_accuracy": float(accuracy_score(y, dataset.X[te, 0] >= 0)),
            "legacy_one_hour_model_accuracy": float(accuracy_score(y, legacy_p >= .5)),
            "legacy_one_hour_model_brier_score": float(brier_score_loss(y, legacy_p)),
            "paired_vs_current_side": paired_comparison(y, p, dataset.X[te, 0] >= 0, dataset.ends[te]),
            "training_majority_accuracy": float(accuracy_score(y, np.full(len(te),
                int(dataset.y[tr].mean() >= 0.5)))),
            "confidence_threshold": threshold,
            "high_confidence": subgroup(y, p, high),
            "high_confidence_current_side_accuracy": (float(accuracy_score(y[high], dataset.X[te[high], 0] >= 0))
                                                        if high.any() else None),
            "high_confidence_yes": subgroup(y, p, high & (p >= 0.5)),
            "high_confidence_no": subgroup(y, p, high & (p < 0.5)),
            "reliability_bins": [
                {"lower": low, "upper": min(low + 0.1, 1.0),
                 **subgroup(y, p, (confidence >= low) & (confidence < low + 0.1 +
                    (1e-9 if low == 0.9 else 0)))}
                for low in (0.5, 0.6, 0.7, 0.8, 0.9)
            ],
        },
        "limitations": [
            "An estimated probability is not a guaranteed win rate or profit.",
            "These are Kalshi reference outcomes, not verified Robinhood contract or fill data.",
            "Historical minute bars omit dissemination latency; live missing bars cause a skip.",
            "No historical entry quotes were used, so this is not a profitability backtest.",
            "Wilson intervals are descriptive; serial dependence can reduce effective sample size.",
            "A single holdout period does not establish performance across future regimes.",
            "Recent test dates were reported in earlier project runs; prospective confirmation is required.",
        ],
    }
    if third_available:
        report["data_sources"].append("Bitfinex BTC/USD completed minute bars; missingness explicitly represented")
    if dataset.remaining_seconds == 0:
        report["forecast_schedule"] = "every_minute"
        report["complete_contracts"] = len(set(dataset.tickers))
        report["test_contracts"] = len({dataset.tickers[i] for i in te})
        report["per_horizon"] = {}
        for seconds in SUPPORTED_SECONDS:
            mask = dataset.ends[te] - dataset.cutoffs[te] == seconds
            report["per_horizon"][str(seconds)] = {
                "count": int(mask.sum()), "accuracy": float(accuracy_score(y[mask], p[mask] >= .5)),
                "baseline_accuracy": float(accuracy_score(y[mask], dataset.X[te[mask], 0] >= 0)),
                "brier_score": float(brier_score_loss(y[mask], p[mask])),
                "high_confidence": subgroup(y[mask], p[mask], confidence[mask] >= threshold)}
        seen, first = set(), []
        for position, index in enumerate(te):
            if confidence[position] >= threshold and dataset.tickers[index] not in seen:
                seen.add(dataset.tickers[index])
                first.append(position)
        mask = np.zeros(len(te), dtype=bool)
        mask[first] = True
        report["first_qualifying_signal"] = {
            **subgroup(y, p, mask), "threshold": threshold,
            "description": "First qualifying minute per contract; classification only, no historical execution quotes",
            "mean_minutes_remaining": (float((dataset.ends[te[mask]] - dataset.cutoffs[te[mask]]).mean() / 60)
                                        if mask.any() else None)}
    params = {
        "schema": SCHEMA, "feature_names": list(FEATURE_NAMES),
        "synthetic": synthetic, "created_at": time.time(),
        "latest_data_end": int(dataset.ends[-1]),
        "decision_seconds_before_close": dataset.remaining_seconds,
        "algorithm": spec["name"], "context_hours": LOOKBACK_SECONDS // 3600,
        "requires_secondary_feed": uses_secondary,
        "uses_third_feed": uses_third,
        "feature_timeframes_minutes": report["feature_timeframes_minutes"],
        **fitted,
        "report": report,
    }
    if dataset.remaining_seconds == 0:
        params["forecast_schedule"] = "every_minute"
        params["supported_horizons_seconds"] = list(SUPPORTED_SECONDS)
    params["model_id"] = model_hash(params)
    # JSON weights avoid unsafe pickle loading and make the fitted model inspectable.
    write_json(directory / "model.json", params)
    write_json(directory / "report.json", report)
    with (directory / "held_out_predictions.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["ticker", "decision_utc", "actual_yes", "predicted_p_yes", "confidence",
                         "baseline_predicted_yes", "legacy_predicted_p_yes", "minutes_remaining"])
        for index, prob, old_prob in zip(te, p, legacy_p):
            writer.writerow([dataset.tickers[index], iso(int(dataset.cutoffs[index])),
                             int(dataset.y[index]), float(prob), float(max(prob, 1 - prob)),
                             int(dataset.X[index, 0] >= 0), float(old_prob),
                             int((dataset.ends[index] - dataset.cutoffs[index]) // 60)])
    return params


def model_hash(payload: dict) -> str:
    contents = {k: v for k, v in payload.items() if k != "model_id"}
    encoded = json.dumps(contents, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def model_path(directory: Path, remaining_seconds: int, forecast_schedule: str | None = None) -> Path:
    validate_horizon(remaining_seconds)
    if forecast_schedule != "single" and (directory / "minute_model.json").exists():
        return directory / "minute_model.json"
    bank = directory / "horizons" / f"{remaining_seconds // 60}m" / "model.json"
    return bank if bank.exists() else directory / "model.json"


def load_model(path: Path, expected_remaining_seconds: int | None = None) -> dict:
    if not path.exists():
        raise ValueError("No trained model. Run setup.bat or python main.py setup first")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != SCHEMA or payload.get("feature_names") != list(FEATURE_NAMES):
        raise ValueError("Model feature schema changed; train a new model")
    if payload.get("model_id") != model_hash(payload):
        raise ValueError("Model checksum does not match; train a new model")
    if payload.get("decision_seconds_before_close") == 0:
        if (payload.get("forecast_schedule") != "every_minute"
                or payload.get("supported_horizons_seconds") != list(SUPPORTED_SECONDS)):
            raise ValueError("Incomplete minute-by-minute model schedule")
    else:
        validate_horizon(payload.get("decision_seconds_before_close"))
    if (expected_remaining_seconds is not None
            and payload["decision_seconds_before_close"] != expected_remaining_seconds
            and expected_remaining_seconds not in payload.get("supported_horizons_seconds", [])):
        raise ValueError("Model and live decision horizon do not match; retrain")
    return payload


def predict(model: dict, features: np.ndarray) -> float:
    values = np.asarray(features, dtype=float)
    if values.shape != (len(FEATURE_NAMES),) or not np.isfinite(values).all():
        raise ValueError("Invalid multiscale inference features")
    p = float(probabilities(model, values)[0])
    if not math.isfinite(p) or not 0 <= p <= 1:
        raise ValueError("Model produced an invalid prediction")
    return p


def short_report(model: dict) -> str:
    report = model["report"]
    held = report["held_out"]
    high = report.get("first_qualifying_signal", held["high_confidence"])
    accuracy = f"{high['accuracy']:.1%}" if high["count"] else "n/a"
    heading = "SYNTHETIC DEMO - NOT MARKET PERFORMANCE" if model["synthetic"] else "Held-out reference-market results"
    timing = ("At opening and every minute" if model.get("forecast_schedule") == "every_minute"
              else f"{report['decision_seconds_before_close'] // 60} minutes before close")
    counts = (f"  Complete contracts: {report['complete_contracts']} ({report['complete_windows']} minute examples)\n"
              f"  Test contracts: {report['test_contracts']}\n" if "complete_contracts" in report else
              f"  Complete windows: {report['complete_windows']} (skipped: {report['skipped_windows']})\n"
              f"  Test windows: {report['split']['test']['count']}\n")
    signal_label = "First qualifying minute per contract" if "first_qualifying_signal" in report else "Confidence"
    deployment_note = ("\n  These scores describe the frozen evaluation model. The later live refit requires prospective validation."
                       f"\n  Evaluation model: {model['deployment']['evaluation_model_id']}" if model.get("deployment") else "")
    return (f"{heading}\n"
            f"  Forecast: {timing}\n"
            f"  Algorithm: {report['algorithm']} ({report['feature_count']} features, 27-hour context)\n"
            f"{counts}"
            f"  Direction accuracy: {held['accuracy']:.1%}\n"
            f"  Continue-current-side baseline: {held['continue_current_side_accuracy']:.1%}\n"
            f"  Brier score (lower is better): {held['brier_score']:.4f}\n"
            f"  {signal_label} >= {held['confidence_threshold']:.0%}: {high['count']} signals, {accuracy} observed accuracy\n"
            f"  Profitability: not measured (no historical executable entry quotes)\n"
            f"  Model: {model['model_id']}{deployment_note}")
