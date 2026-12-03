"""A market-anchored residual challenger. It may correctly choose to make no trade."""
from collections import Counter
import json
import math
from pathlib import Path
import time

import numpy as np
from scipy.optimize import minimize
from threadpoolctl import threadpool_limits

from .estimators import sigmoid
from .lead_features import LEAD_NAMES
from .lead_store import LeadStore
from .model import model_hash, write_json

NAMES = LEAD_NAMES+("market_logit", "model_minus_market_logit", "yes_spread", "no_spread")


def features(row):
    values = row["features"]
    values = json.loads(values) if isinstance(values, str) else values
    if len(values) != len(LEAD_NAMES) or not np.isfinite(values).all():
        raise ValueError("Incorrect causal feature vector")
    yb, ya, nb, na = [row[k] for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")]
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (yb, ya, nb, na)):
        raise ValueError("Market-anchored predictions need a verified quote")
    if not (0 < yb <= ya < 1 and 0 < nb <= na < 1
            and row["created_at"] <= row["quote_at"] <= row["received_at"] < row["close_time"]
            and 0 <= row["received_at"]-row["quote_at"] <= 5
            and row["received_at"]-row["created_at"] <= 10):
        raise ValueError("Quote is stale, unavailable at dispatch, or outside the market")
    mid = (yb+ya+1-nb+1-na)/4
    logit = math.log(mid/(1-mid))
    result = np.array(list(values)+[logit, values[0]-logit, ya-yb, na-nb])
    return result, logit


def predict(model, X, offsets):
    X = np.atleast_2d(X)
    z = np.clip((X-model["mean"])/model["scale"], -8, 8)
    correction = np.clip(z@model["coefficients"]+model["intercept"], -2, 2)
    return sigmoid(np.asarray(offsets)+model["strength"]*correction)


def fit(rows, now):
    eligible, vectors, offsets = [], [], []
    for row in sorted(rows, key=lambda r: r["created_at"]):
        if row["confirmed_at"] > now:
            continue
        try:
            vector, offset = features(row)
        except (KeyError, ValueError, TypeError):
            continue
        eligible.append(row); vectors.append(vector); offsets.append(offset)
    ends = {r["ticker"]: r["close_time"] for r in eligible}
    markets = sorted(ends, key=ends.get)
    if len(markets) < 200:
        return None, {"state": "collecting", "eligible_markets": len(markets)}
    first, second = [ends[markets[int(len(markets)*fraction)]] for fraction in (.6, .8)]
    times = np.array([r["close_time"] for r in eligible])
    tr = np.flatnonzero(times < first-3600)
    ca = np.flatnonzero((times >= first) & (times < second-3600))
    te = np.flatnonzero(times >= second)
    X, offset = np.array(vectors), np.array(offsets)
    y = np.array([r["actual_yes"] for r in eligible])
    if any(len(ix) < 50 or len(np.unique(y[ix])) != 2 for ix in (tr, ca, te)):
        return None, {"state": "collecting", "reason": "Insufficient purged partitions"}
    counts = Counter(eligible[i]["ticker"] for i in tr)
    weights = np.array([1/counts[eligible[i]["ticker"]] for i in tr])
    mean = np.average(X[tr], axis=0, weights=weights)
    variance = np.average((X[tr]-mean)**2, axis=0, weights=weights)
    scale = np.where(variance > 1e-12, np.sqrt(variance), 1.)
    z = np.column_stack([np.clip((X[tr]-mean)/scale, -8, 8), np.ones(len(tr))])
    def objective(w):
        scores = offset[tr]+z@w
        loss = np.sum(weights*(np.logaddexp(0, scores)-y[tr]*scores))+10*(w@w)
        gradient = z.T@(weights*(sigmoid(scores)-y[tr]))+20*w
        return float(loss), gradient
    with threadpool_limits(limits=2):
        solution = minimize(objective, np.zeros(z.shape[1]), jac=True, method="L-BFGS-B")
    if not solution.success:
        return None, {"state": "rejected", "reason": "Residual fit did not converge"}
    model = {"kind": "market_anchored_residual", "schema": "btc15-market-residual-v1", "feature_names": list(NAMES),
        "mean": mean.tolist(), "scale": scale.tolist(), "coefficients": solution.x[:-1].tolist(),
        "intercept": float(solution.x[-1]), "strength": 0., "created_at": now,
        "latest_label_confirmation": max(r["confirmed_at"] for r in eligible),
        "latest_training_settlement": int(times[tr].max()), "latest_calibration_settlement": int(times[ca].max())}
    counts_ca = Counter(eligible[i]["ticker"] for i in ca)
    cw = np.array([1/counts_ca[eligible[i]["ticker"]] for i in ca])
    options = [{"strength": v, "brier": float(np.average((predict({**model, "strength": v}, X[ca], offset[ca])-y[ca])**2, weights=cw))}
               for v in (0., .25, .5, 1.)]
    model["strength"] = min(options, key=lambda r: (r["brier"], r["strength"]))["strength"]
    p = predict(model, X[te], offset[te])
    market_p = sigmoid(offset[te])
    issued = np.array([eligible[i]["baseline_p"] for i in te])
    counts_te = Counter(eligible[i]["ticker"] for i in te)
    tw = np.array([1/counts_te[eligible[i]["ticker"]] for i in te])
    report = {"state": "frozen_shadow", "eligible_markets": len(markets), "test_markets": len(counts_te),
        "test_brier": float(np.average((p-y[te])**2, weights=tw)),
        "market_mid_brier": float(np.average((market_p-y[te])**2, weights=tw)),
        "issued_brier": float(np.average((issued-y[te])**2, weights=tw)),
        "test_first_settlement": int(times[te].min()), "strength_options_on_calibration": options,
        "release_approved": False, "independent_validation": False,
        "note": "Market prices are inputs known at dispatch, never settlement labels. One total weight per market; one-hour purges. No forced 80% confidence."}
    model["report"] = report
    model["model_id"] = model_hash(model)
    return model, report


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    store = LeadStore(root/"data/lead.sqlite3")
    try:
        rows = store.examples(time.time(), since=time.time()-21*86400)
    finally:
        store.db.close()
    model, report = fit(rows, time.time())
    output = root/"data/reports/profitability-2026-11-29/auxiliary"
    write_json(output/"market_trial.json", report)
    if model:
        write_json(output/"market_candidate.json", model)
    print(json.dumps(report, indent=2))
