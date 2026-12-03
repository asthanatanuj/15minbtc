"""Settlement-aware research and a chronological 500-market recalibration study.

Arithmetic Brownian motion is an inspectable baseline, not an assertion about
Bitcoin dynamics. Historical candles are a proxy for BRTI. No order is submitted.
"""
import argparse
import json
import math
from pathlib import Path
import time

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, ndtr
from threadpoolctl import threadpool_limits

from .features import FEATURE_NAMES, LOOKBACK_SECONDS
from .loss_analysis import load_dataset
from .model import write_json, wilson
from .forecast_validation import write_csv


def average_moments(spot, sigma_per_sqrt_second, remaining_seconds, *, window_seconds=60,
                    drift_per_second=0., observed_integral=None):
    """Conditional moments of the fixed final averaging window under dS=mu dt+sigma dW.

    Inside that window, observed_integral must be the already observed integral
    FROM THE START OF THE SETTLEMENT WINDOW, not a moving trailing average.
    """
    numbers = (spot, sigma_per_sqrt_second, remaining_seconds, window_seconds, drift_per_second)
    if (not all(math.isfinite(v) for v in numbers) or spot <= 0 or sigma_per_sqrt_second < 0
            or remaining_seconds < 0 or window_seconds <= 0):
        raise ValueError("Invalid price, volatility, or settlement timing")
    tau, h, sigma, mu = remaining_seconds, window_seconds, sigma_per_sqrt_second, drift_per_second
    if tau >= h:
        return spot+mu*(tau-h/2), sigma*sigma*(tau-2*h/3)
    if observed_integral is None or not math.isfinite(observed_integral) or observed_integral < 0:
        raise ValueError("Partial settlement window requires its causal observed integral")
    return ((observed_integral+spot*tau+mu*tau*tau/2)/h, sigma*sigma*tau**3/(3*h*h))


def baseline_probabilities(X):
    """Minute-boundary proxy baseline; calibration uses official binary outcomes."""
    X = np.atleast_2d(X)
    distance = X[:, FEATURE_NAMES.index("distance_to_target_bps")]
    sigma = X[:, FEATURE_NAMES.index("volatility_59_bps")]
    minutes = X[:, FEATURE_NAMES.index("minutes_remaining")]
    if not np.isfinite(X).all() or np.any(sigma <= 0) or np.any(minutes < 1):
        raise ValueError("Need complete minute-boundary inputs; no guessed partial average")
    # (S-K)/S, with local dollar sigma approximated by S * minute-log-return sigma.
    normalized_distance = -np.expm1(-distance/10000)*10000/sigma
    z = normalized_distance/np.sqrt(minutes-2/3)
    return np.clip(ndtr(z), 1e-6, 1-1e-6)


def beta_design(p):
    p = np.clip(np.asarray(p), 1e-6, 1-1e-6)
    return np.column_stack([np.log(p), -np.log1p(-p), np.ones(len(p))])


def fit_beta(p, y, penalty=20.):
    """Monotone beta calibration, regularized toward the identity map."""
    design, y, prior = beta_design(p), np.asarray(y), np.array([1., 1., 0.])
    if len(y) < 50 or len(np.unique(y)) < 2:
        return prior.tolist()
    def objective(weights):
        z = design@weights
        delta = weights-prior
        return (float(np.sum(np.logaddexp(0,z)-y*z)+.5*penalty*(delta@delta)),
                design.T@(expit(z)-y)+penalty*delta)
    with threadpool_limits(limits=2):
        result = minimize(objective, prior, jac=True, method="L-BFGS-B",
                          bounds=[(0,10),(0,10),(-5,5)])
    if not result.success:
        raise ValueError("Beta calibration did not converge")
    return result.x.tolist()


def calibrations(raw, y, horizons, indices):
    return {str(h):fit_beta(raw[indices[horizons[indices] == h]], y[indices[horizons[indices] == h]])
            for h in range(1,16)}


def apply_calibration(raw, horizons, params):
    result = np.empty(len(raw))
    for h in np.unique(horizons):
        mask = horizons == h
        result[mask] = expit(beta_design(raw[mask])@params[str(h)])
    return np.clip(result,1e-6,1-1e-6)


def metrics(p, y, tickers):
    first = {}
    for prob, actual, ticker in zip(p,y,tickers):
        if max(prob,1-prob) >= .8:
            first.setdefault(ticker, (int((prob>=.5)==bool(actual)), max(prob,1-prob)))
    wins = sum(x[0] for x in first.values())
    return {"forecasts":len(y),"markets":len(set(tickers)),"brier":float(np.mean((p-y)**2)),
        "log_loss":float(np.mean(-y*np.log(p)-(1-y)*np.log1p(-p))),
        "minute_accuracy":float(np.mean((p>=.5)==y)),"first_80_markets":len(first),
        "first_80_accuracy":wins/len(first) if first else None,
        "first_80_mean_confidence":sum(x[1] for x in first.values())/len(first) if first else None,
        "first_80_wilson_descriptive":wilson(wins,len(first))}


def run(root, output, block_markets=500, blocks=14):
    if type(block_markets) is not int or type(blocks) is not int or min(block_markets,blocks) <= 0:
        raise ValueError("Evaluation blocks and market counts must be positive integers")
    output.mkdir(parents=True, exist_ok=True)
    ds = load_dataset(root)
    markets = list(dict.fromkeys(ds.tickers))
    count = block_markets*blocks
    if len(markets) < count+2000:
        raise ValueError("Need a substantial earlier calibration period plus full evaluation blocks")
    evaluation_markets = markets[-count:]
    ix_by_market = {ticker:i for i,ticker in enumerate(markets)}
    group = np.array([ix_by_market[t] for t in ds.tickers])
    horizons = np.rint(ds.X[:,-1]).astype(int)
    raw = baseline_probabilities(ds.X)
    plan = {"created_at":time.time(),"evaluation_markets":count,"blocks":blocks,"markets_per_block":block_markets,
        "models":["gaussian_average","frozen_beta","rolling60d_beta_500","expanding_beta_500"],
        "features":["distance_to_target_bps","volatility_59_bps","minutes_remaining"],
        "assumptions":"Zero-drift local arithmetic Brownian price approximation; fixed final 60-second average. Spot candles proxy for BRTI.",
        "beta_prior":[1,1,0],"beta_penalty":20,"purge_seconds":LOOKBACK_SECONDS,
        "selection":"Prespecified comparison, no live publication and no adaptive search against test blocks",
        "historical_reuse":True,"independent_prospective_evidence":False,"profitability_test":False}
    write_json(output/"plan.json",plan)
    frozen = None
    results, saved, pooled = [], [], {name:[] for name in plan["models"]}
    all_indices = []
    for block in range(blocks):
        first_market = len(markets)-count+block*block_markets
        te = np.flatnonzero((group>=first_market)&(group<first_market+block_markets))
        cutoff = int(ds.cutoffs[te[0]])
        expanding = np.flatnonzero(ds.ends < cutoff-LOOKBACK_SECONDS)
        rolling = expanding[ds.ends[expanding] >= cutoff-LOOKBACK_SECONDS-60*86400]
        if frozen is None:
            frozen = calibrations(raw,ds.y,horizons,rolling)
        roll = calibrations(raw,ds.y,horizons,rolling)
        expand = calibrations(raw,ds.y,horizons,expanding)
        params = {"frozen_beta":frozen,"rolling60d_beta_500":roll,"expanding_beta_500":expand}
        predictions = {"gaussian_average":raw[te]}
        predictions.update({name:apply_calibration(raw[te],horizons[te],p) for name,p in params.items()})
        block_result = {"block":block+1,"first_cutoff":cutoff,"last_settlement":int(ds.ends[te[-1]]),
            "training_last_settlement":int(ds.ends[expanding[-1]]),"models":{}}
        for name,p in predictions.items():
            pooled[name].append(p)
            block_result["models"][name] = metrics(p,ds.y[te],[ds.tickers[i] for i in te])
        results.append(block_result)
        all_indices.extend(te.tolist())
        write_json(output/f"block_{block+1:02}.json",{**block_result,"calibration_parameters":params})
        for j,i in enumerate(te):
            saved.append({"ticker":ds.tickers[i],"cutoff":int(ds.cutoffs[i]),"close_time":int(ds.ends[i]),
                          "actual_yes":int(ds.y[i]),"block":block+1,
                          **{name:float(p[j]) for name,p in predictions.items()}})
        print(f"Block {block+1}/{blocks}: {len(te)} predictions on {len(set(ds.tickers[i] for i in te))} markets",flush=True)
    ix = np.array(all_indices)
    summary = {name:metrics(np.concatenate(p),ds.y[ix],[ds.tickers[i] for i in ix]) for name,p in pooled.items()}
    report = {"plan":plan,"summary":summary,"block_summaries":results,"promoted":False,
        "conclusion":"Probability research only. Candle history has no executable RH prices or fill information; these results cannot establish profitability."}
    write_json(output/"report.json",report)
    write_csv(output/"predictions.csv",saved)
    print(json.dumps(summary,indent=2),flush=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--blocks",type=int,default=14)
    args = parser.parse_args()
    run(Path(__file__).resolve().parents[1],args.output,blocks=args.blocks)
