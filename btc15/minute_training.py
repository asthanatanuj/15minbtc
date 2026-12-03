"""Train one horizon-aware model on opening and all subsequent minute cutoffs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import numpy as np

from .features import Dataset, SCHEMA, build_dataset
from .model import train, write_json
from .multiscale import FeatureFrame
from .timing import SUPPORTED_SECONDS
from .regimes import ThirdVenueFrame
from .estimators import fit_calibrated
from .features import LOOKBACK_SECONDS
from .model import model_hash


def refit_for_deployment(dataset, evaluated, directory):
    """Past validation chooses the spec; a separate operational fit uses recent labels.

    Evaluation weights/predictions stay frozen. Their test scores are never
    attributed to these newer weights, which need prospective validation.
    """
    if evaluated.get("synthetic"):
        return evaluated
    plan = json.loads((directory / "training_plan.json").read_text(encoding="utf-8"))
    spec = next(c for c in plan["candidates"] if c["name"] == evaluated["algorithm"])
    start = int(np.searchsorted(dataset.ends, dataset.ends[-1] - 3 * 86400, side="right"))
    calibration = np.arange(start, len(dataset.y))
    training = np.flatnonzero(dataset.ends < dataset.cutoffs[start] - LOOKBACK_SECONDS)
    horizons = dataset.ends[calibration] - dataset.cutoffs[calibration]
    if len(training) < 500 or any((horizons == seconds).sum() < 50 for seconds in SUPPORTED_SECONDS):
        raise ValueError("Need sufficient complete markets for the separate recent live calibration")
    deployment = {"method": "Refit the validation-selected specification on available settled history; last 3 calendar days reserved for calibration; 27-hour purge",
        "training_examples": len(training), "calibration_examples": len(calibration),
        "training_last_settlement": int(dataset.ends[training[-1]]),
        "calibration_first_decision": int(dataset.cutoffs[calibration[0]]),
        "calibration_last_settlement": int(dataset.ends[calibration[-1]]),
        "historical_test_metrics_apply": False, "requires_prospective_validation": True,
        "evaluation_model_id": evaluated["model_id"]}
    write_json(directory / "deployment_plan.json", deployment)
    fitted = fit_calibrated(spec, dataset, training, calibration)
    report = {**evaluated["report"], "metrics_apply_to": "Frozen evaluation model only; not the later deployment refit",
              "deployment": deployment}
    model = {**evaluated, **fitted, "created_at": time.time(), "deployment": deployment, "report": report}
    model["model_id"] = model_hash(model)
    write_json(directory / "evaluation_report.json", evaluated["report"])
    write_json(directory / "deployment_model.json", model)
    write_json(directory / "report.json", report)
    return model


def minute_dataset(markets, candles, cache: Path, secondary_candles=None, third_candles=None) -> Dataset:
    frame = FeatureFrame(candles)
    secondary = FeatureFrame(secondary_candles) if secondary_candles is not None else None
    digest = hashlib.sha256(SCHEMA.encode())
    digest.update(frame.times.tobytes())
    digest.update(frame.values.tobytes())
    if secondary is not None:
        digest.update(secondary.times.tobytes())
        digest.update(secondary.values.tobytes())
    third = ThirdVenueFrame(third_candles or {})
    digest.update(third.times.tobytes())
    digest.update(third.prices.tobytes())
    fields = ("ticker", "open_time", "close_time", "floor_strike", "result", "status",
              "is_provisional", "strike_type", "rules_primary")
    digest.update(json.dumps([[m.get(k) for k in fields] for m in markets]).encode())
    fingerprint = digest.hexdigest()
    if cache.exists():
        with np.load(cache, allow_pickle=False) as data:
            if str(data["fingerprint"]) == fingerprint:
                return Dataset(data["X"], data["y"], data["cutoffs"], data["ends"],
                               data["tickers"].tolist(), int(data["skipped"]), 0)
    datasets = []
    for seconds in reversed(SUPPORTED_SECONDS):
        print(f"Building {seconds // 60} minutes remaining (opening through final minute)...", flush=True)
        datasets.append(build_dataset(markets, frame, seconds, secondary, third))
    # Complete-market grouping keeps every horizon equally represented and
    # prevents a contract from appearing on both sides of an evaluation split.
    common = set.intersection(*(set(ds.tickers) for ds in datasets))
    if not common:
        raise ValueError("No contracts have complete inputs at all fifteen minute cutoffs")
    xs, ys, cuts, ends, tickers = [], [], [], [], []
    for ds in datasets:
        indices = np.asarray([i for i, ticker in enumerate(ds.tickers) if ticker in common])
        xs.append(ds.X[indices]); ys.append(ds.y[indices])
        cuts.append(ds.cutoffs[indices]); ends.append(ds.ends[indices])
        tickers.extend(ds.tickers[i] for i in indices)
    order = np.argsort(np.concatenate(cuts))
    ds = Dataset(np.concatenate(xs)[order], np.concatenate(ys)[order], np.concatenate(cuts)[order],
                 np.concatenate(ends)[order], np.asarray(tickers)[order].tolist(), len(markets) - len(common), 0)
    cache.parent.mkdir(parents=True, exist_ok=True)
    temp = cache.with_name(f"{cache.stem}.{os.getpid()}.tmp.npz")
    np.savez(temp, X=ds.X, y=ds.y, cutoffs=ds.cutoffs, ends=ds.ends,
             tickers=np.asarray(ds.tickers), skipped=ds.skipped, fingerprint=fingerprint)
    temp.replace(cache)
    return ds


def train_minute_model(markets, candles, directory: Path, threshold=.8, secondary_candles=None, third_candles=None,
                       *, publish=True):
    previous = directory / "minute_model.json"
    if publish and previous.exists():
        old = json.loads(previous.read_text(encoding="utf-8"))
        archive = directory / "previous" / old["model_id"]
        if not archive.exists():
            archive.mkdir(parents=True)
            shutil.copy2(previous, archive / "minute_model.json")
            if (directory / "minute_updates").exists():
                shutil.copytree(directory / "minute_updates", archive / "minute_updates")
    dataset = minute_dataset(markets, candles, directory / "feature_cache/minute_updates.npz", secondary_candles, third_candles)
    print(f"Training {len(dataset.y)} minute forecasts across {len(set(dataset.tickers))} contracts...", flush=True)
    from .loss_patterns import load_focus
    focus = load_focus(directory / "loss_focus.json")
    work = directory / ("minute_updates" if publish else "candidate_training")
    model = train(dataset, work, threshold, pattern_focus=focus)
    model = refit_for_deployment(dataset, model, work)
    # Atomic publication: an older process never sees partially fitted weights.
    if publish:
        write_json(directory / "minute_model.json", model)
    else:
        write_json(directory / "candidates" / (model["model_id"]+".json"), model)
    return model
