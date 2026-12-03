"""Pretrain comparable horizon-specific models, without learning from the test set."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

from .features import Dataset, SCHEMA, build_dataset
from .multiscale import FeatureFrame
from .model import predict, train, write_json
from .timing import LEGACY_SECONDS, SUPPORTED_SECONDS, validate_horizon


def train_horizons(markets, candles, directory: Path, selected_seconds: int,
                   threshold: float = .8, history_days: int = 365) -> dict:
    validate_horizon(selected_seconds)
    frame = FeatureFrame(candles)
    key = hashlib.sha256(SCHEMA.encode())
    key.update(frame.times.tobytes())
    key.update(frame.values.tobytes())
    fields = ("ticker", "open_time", "close_time", "floor_strike", "result", "status",
              "is_provisional", "strike_type", "rules_primary")
    key.update(json.dumps([[m.get(k) for k in fields] for m in markets], sort_keys=True).encode())
    fingerprint = key.hexdigest()
    datasets = {}
    for seconds in sorted(set(LEGACY_SECONDS + (selected_seconds,))):
        path = directory / "feature_cache" / f"{seconds // 60}m.npz"
        if path.exists():
            with np.load(path, allow_pickle=False) as data:
                if str(data["fingerprint"]) == fingerprint:
                    datasets[seconds] = Dataset(data["X"], data["y"], data["cutoffs"], data["ends"],
                        data["tickers"].tolist(), int(data["skipped"]), seconds)
        if seconds not in datasets:
            print(f"Building causal {seconds // 60}m multiscale examples…", flush=True)
            ds = build_dataset(markets, frame, seconds)
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(f"{path.stem}.{os.getpid()}.tmp.npz")
            np.savez(temp, X=ds.X, y=ds.y, cutoffs=ds.cutoffs, ends=ds.ends,
                     tickers=np.asarray(ds.tickers), skipped=ds.skipped, fingerprint=fingerprint)
            temp.replace(path)
            datasets[seconds] = ds
    common = set.intersection(*(set(ds.tickers) for ds in datasets.values()))
    if not common:
        raise ValueError("No complete common windows for horizon comparison")
    # The same settlement windows and time partitions make the comparison fair.
    # The user's requested horizon is selected in config, never by test accuracy.
    for seconds, ds in datasets.items():
        indices = np.array([i for i, ticker in enumerate(ds.tickers) if ticker in common])
        datasets[seconds] = replace(ds, X=ds.X[indices], y=ds.y[indices],
            cutoffs=ds.cutoffs[indices], ends=ds.ends[indices],
            tickers=[ds.tickers[i] for i in indices], skipped=len(markets) - len(indices))

    previous = directory / "model.json"
    if previous.exists():
        old = json.loads(previous.read_text(encoding="utf-8"))
        archive = directory / "previous" / str(old.get("model_id", "unknown"))
        if not archive.exists():
            archive.mkdir(parents=True)
            for name in ("model.json", "report.json", "held_out_predictions.csv"):
                if (directory / name).exists():
                    shutil.copy2(directory / name, archive / name)
            for name in ("horizon_comparison.json", "horizon_comparison.csv"):
                if (directory / name).exists():
                    shutil.copy2(directory / name, archive / name)
            if (directory / "horizons").exists():
                shutil.copytree(directory / "horizons", archive / "horizons")

    models, rows = {}, []
    for seconds, dataset in datasets.items():
        model = train(dataset, directory / "horizons" / f"{seconds // 60}m", threshold)
        models[seconds] = model
        features = dataset.X[-1]
        for _ in range(100):
            predict(model, features)
        timings = []
        for _ in range(1000):
            started = time.perf_counter_ns()
            predict(model, features)
            timings.append((time.perf_counter_ns() - started) / 1e6)
        held = model["report"]["held_out"]
        high = held["high_confidence"]
        rows.append({"minutes_before_close": seconds // 60, "model_id": model["model_id"],
            "algorithm": model["algorithm"], "feature_count": model["report"]["feature_count"],
            "test_windows": model["report"]["split"]["test"]["count"],
            "accuracy": held["accuracy"],
            "continue_current_side_accuracy": held["continue_current_side_accuracy"],
            "legacy_one_hour_model_accuracy": held["legacy_one_hour_model_accuracy"],
            "paired_vs_current_side": held["paired_vs_current_side"],
            "brier_score": held["brier_score"], "log_loss": held["log_loss"],
            "confidence_threshold": threshold, "high_confidence_count": high["count"],
            "high_confidence_accuracy": high["accuracy"],
            "high_confidence_wilson_95_interval": high["wilson_95_interval"],
            "inference_median_ms": float(np.median(timings)),
            "inference_p95_ms": float(np.percentile(timings, 95))})
    comparison = {"selected_minutes_before_close": selected_seconds // 60,
        "selection": "User-configured horizon; held-out results do not select or tune the model",
        "history_days_requested": history_days, "common_complete_windows": len(common),
        "split": models[selected_seconds]["report"]["split"], "horizons": rows,
        "timing_scope": "Preloaded JSON model inference only; excludes market data/network latency",
        "limitations": models[selected_seconds]["report"]["limitations"]}
    write_json(directory / "horizon_comparison.json", comparison)
    with (directory / "horizon_comparison.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    selected = models[selected_seconds]
    write_json(directory / "report.json", selected["report"])
    source = directory / "horizons" / f"{selected_seconds // 60}m" / "held_out_predictions.csv"
    shutil.copy2(source, directory / "held_out_predictions.csv")
    write_json(directory / "model.json", selected)
    return selected
