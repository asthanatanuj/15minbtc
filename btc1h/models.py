"""Two-stage Regime-Gated 1-hour settlement, pure BTC-direction, and Kalshi-mispricing trainer."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time

import joblib
import numpy as np
from scipy.optimize import minimize, minimize_scalar
from scipy.special import expit, ndtr, stdtr
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, brier_score_loss, log_loss
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import FunctionTransformer, StandardScaler
from threadpoolctl import threadpool_limits

from . import ARTIFACT_DIR, DATA_DIR
from .features import (
    BTC_FEATURE_NAMES,
    MARKET_FEATURE_NAMES,
    REGIME_NAMES,
    REGIME_QUIET,
    REGIME_REVERT,
    REGIME_TREND,
    SPOT_DIRECTION_INDICES,
    HistoricalFeatureContext,
    _clip_prob,
    market_residual_vector,
)
from .history_loader import DB_PATH as HISTORY_DB_PATH, open_ro

CHECKPOINT_MINUTES = (59, 45, 30, 15, 10)
PURGE_SECONDS = 3 * 3600


def _logit(p: np.ndarray | float) -> np.ndarray | float:
    p_c = np.clip(p, 1e-6, 1.0 - 1e-6)
    return np.log(p_c / (1.0 - p_c))


def _event_weights(close_times: np.ndarray, y: np.ndarray | None = None) -> np.ndarray:
    counts = Counter(int(t) for t in close_times)
    w = np.array([1.0 / counts[int(t)] for t in close_times], dtype=float)
    if y is not None:
        # Balance total weight 50/50 between UP/YES and DOWN/NO so models cannot exploit macro bear/bull drift
        m1 = y == 1
        m0 = y == 0
        if m1.any() and m0.any():
            w1 = float(w[m1].sum())
            w0 = float(w[m0].sum())
            w = np.where(m1, w * (0.5 / max(w1, 1e-9)), w * (0.5 / max(w0, 1e-9)))
    return w * (len(w) / max(w.sum(), 1e-9))


def build_training_dataset(
    history_db: Path = HISTORY_DB_PATH,
    checkpoints: tuple[int, ...] = CHECKPOINT_MINUTES,
    max_rank_abs: int = 2,
) -> dict:
    """Build causal feature matrix aligned with KXBTCD markets and 1m candlesticks."""
    ctx = HistoricalFeatureContext(history_db=history_db)
    con = open_ro(history_db)
    mkts = con.execute(
        """
        SELECT ticker, event_ticker, close_time, strike, actual_yes, open_spot, strike_rank, volume, open_interest
        FROM kxbtcd_markets
        WHERE ABS(strike_rank) <= ?
        ORDER BY close_time ASC, strike_rank ASC
        """,
        (max_rank_abs,),
    ).fetchall()

    # Preload all candlesticks keyed by (ticker, end_ts)
    crows = con.execute(
        "SELECT ticker, end_ts, yes_bid, yes_ask, yes_low, yes_high, volume, open_interest FROM kxbtcd_candlesticks ORDER BY ticker, end_ts"
    ).fetchall()
    con.close()

    candles_by_tk: dict[str, dict[int, tuple[float, float, float, float, float, float]]] = {}
    for tk, ets, yb, ya, yl, yh, vol, oi in crows:
        if yb is None or ya is None:
            continue
        candles_by_tk.setdefault(tk, {})[int(ets)] = (
            float(yb),
            float(ya),
            float(yl) if yl is not None else float(yb),
            float(yh) if yh is not None else float(ya),
            float(vol or 0.0),
            float(oi or 0.0),
        )

    # Preload Coinbase 1m close map for pure BTC spot direction (BTC_close > BTC_now)
    cb_close_map = {int(t): float(c) for t, c in zip(ctx.cb_t, ctx.cb_c)}

    X_rows, y_settle, y_spot_up, meta = [], [], [], []
    # Cache btc_features per (close_time, rem_min, strike) -> note only strike changes within same hour!
    for r in mkts:
        tk = r["ticker"]
        ct = int(r["close_time"])
        strike = float(r["strike"])
        ay = int(r["actual_yes"])
        rank = int(r["strike_rank"])
        qmap = candles_by_tk.get(tk, {})
        cb_end = cb_close_map.get(ct - 60)
        if cb_end is None:
            continue

        for rem in checkpoints:
            decision_ts = ct - rem * 60
            vec = ctx.btc_features(decision_ts, strike, float(rem))
            if vec is None:
                continue
            cb_now = cb_close_map.get(decision_ts - 60)
            if cb_now is None or cb_end == cb_now:
                spot_up = -1
            else:
                spot_up = 1 if cb_end > cb_now else 0

            q0 = qmap.get(decision_ts)
            mid_1 = qmap.get(decision_ts - 60)
            mid_5 = qmap.get(decision_ts - 300)
            mid_15 = qmap.get(decision_ts - 900)
            # Check next 5 minutes of candlesticks for conservative maker-limit fill simulation
            future_bars = []
            for ft in range(decision_ts + 60, min(decision_ts + 360, ct), 60):
                fb = qmap.get(ft)
                if fb is not None:
                    future_bars.append((ft, fb[0], fb[1], fb[2], fb[3]))

            X_rows.append(vec)
            y_settle.append(ay)
            y_spot_up.append(spot_up)
            meta.append(
                {
                    "ticker": tk,
                    "close_time": ct,
                    "decision_at": decision_ts,
                    "remaining_min": rem,
                    "strike": strike,
                    "strike_rank": rank,
                    "actual_yes": ay,
                    "spot_up": spot_up,
                    "regime": int(vec[BTC_FEATURE_NAMES.index("regime_code")]),
                    "yb": q0[0] if q0 else None,
                    "ya": q0[1] if q0 else None,
                    "mid_prev1": 0.5 * (mid_1[0] + mid_1[1]) if mid_1 else None,
                    "mid_prev5": 0.5 * (mid_5[0] + mid_5[1]) if mid_5 else None,
                    "mid_prev15": 0.5 * (mid_15[0] + mid_15[1]) if mid_15 else None,
                    "k_vol": q0[4] if q0 else 0.0,
                    "k_oi": q0[5] if q0 else 0.0,
                    "future_bars": future_bars,
                }
            )

    X = np.asarray(X_rows, dtype=float)
    return {
        "X": X,
        "y_settle": np.array(y_settle, dtype=int),
        "y_spot_up": np.array(y_spot_up, dtype=int),
        "meta": meta,
        "feature_names": BTC_FEATURE_NAMES,
    }


def chronological_partitions(meta: list[dict]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Strict 60/20/20 split by unique close_time with 3-hour purged boundaries."""
    closes = np.array([m["close_time"] for m in meta], dtype=np.int64)
    dec = np.array([m["decision_at"] for m in meta], dtype=np.int64)
    uniq = np.array(sorted(set(closes.tolist())), dtype=np.int64)
    if len(uniq) < 60:
        raise ValueError(f"Need >=60 hourly events; found {len(uniq)}")
    t1 = int(uniq[int(len(uniq) * 0.60)])
    t2 = int(uniq[int(len(uniq) * 0.80)])
    tr = np.flatnonzero(closes < t1 - PURGE_SECONDS)
    va = np.flatnonzero((dec >= t1) & (closes < t2 - PURGE_SECONDS))
    te = np.flatnonzero(dec >= t2)
    return tr, va, te


def _fit_vol_scale(z_tr: np.ndarray, y_tr: np.ndarray, w_tr: np.ndarray) -> dict:
    """Fit analytical Student-t / Normal variance scale against settlement outcomes."""
    best = None
    for family in ("normal", "student6", "student4"):
        def loss_fn(log_s: float) -> float:
            s = math.exp(log_s)
            arg = z_tr / s
            if family == "normal":
                p = ndtr(arg)
            else:
                df = int(family.removeprefix("student"))
                p = stdtr(df, arg * math.sqrt(df / (df - 2.0)))
            p = np.clip(p, 1e-6, 1.0 - 1e-6)
            return float(np.sum(w_tr * (-y_tr * np.log(p) - (1.0 - y_tr) * np.log1p(-p))) + 1.0 * log_s * log_s)

        opt = minimize_scalar(loss_fn, bounds=(math.log(0.5), math.log(2.5)), method="bounded")
        scale = math.exp(float(opt.x))
        if best is None or opt.fun < best["loss"]:
            best = {"family": family, "sd_scale": scale, "loss": float(opt.fun)}
    return best


def eval_vol_baseline(z: np.ndarray, params: dict) -> np.ndarray:
    arg = np.asarray(z, dtype=float) / params["sd_scale"]
    if params["family"] == "normal":
        p = ndtr(arg)
    else:
        df = int(params["family"].removeprefix("student"))
        p = stdtr(df, arg * math.sqrt(df / (df - 2.0)))
    return np.clip(p, 1e-6, 1.0 - 1e-6)


def _fit_binary_blend(X_tr: np.ndarray, y_tr: np.ndarray, w_tr: np.ndarray, *, conservative: bool = False) -> tuple:
    with threadpool_limits(limits=2):
        c_val = 0.008 if conservative else 0.05
        log_pipe = make_pipeline(
            SimpleImputer(strategy="median"),
            StandardScaler(),
            FunctionTransformer(np.clip, kw_args={"a_min": -4.0, "a_max": 4.0}),
            LogisticRegression(C=c_val, max_iter=2000, random_state=17),
        )
        log_pipe.fit(X_tr, y_tr, logisticregression__sample_weight=w_tr)

        hgb = HistGradientBoostingClassifier(
            max_iter=60 if conservative else 150,
            learning_rate=0.03 if conservative else 0.04,
            max_depth=2 if conservative else 3,
            max_leaf_nodes=4 if conservative else 8,
            min_samples_leaf=140 if conservative else 80,
            l2_regularization=100.0 if conservative else 20.0,
            early_stopping=False,
            random_state=17,
        )
        hgb.fit(X_tr, y_tr, sample_weight=w_tr)
    return log_pipe, hgb


def _raw_blend_logits(pair: tuple, X: np.ndarray) -> np.ndarray:
    log_pipe, hgb = pair
    p1 = np.clip(log_pipe.predict_proba(X)[:, 1], 1e-6, 1.0 - 1e-6)
    p2 = np.clip(hgb.predict_proba(X)[:, 1], 1e-6, 1.0 - 1e-6)
    return 0.5 * _logit(p1) + 0.5 * _logit(p2)


def _fit_platt_by_group(
    scores: np.ndarray,
    y: np.ndarray,
    groups: np.ndarray,
    min_n: int = 80,
    c_reg: float = 1.0,
    sample_weight: np.ndarray | None = None,
) -> dict:
    """Fit bounded positive-slope Platt scaling globally and per group on Validation only."""
    g_lr = LogisticRegression(C=c_reg, max_iter=1000, random_state=17).fit(
        scores.reshape(-1, 1), y, sample_weight=sample_weight
    )
    global_cal = {"coef": max(float(g_lr.coef_[0, 0]), 0.0), "intercept": float(g_lr.intercept_[0])}
    per_group = {}
    for g in sorted(set(int(x) for x in groups)):
        m = groups == g
        if m.sum() >= min_n and len(set(y[m].tolist())) == 2:
            w_sub = None if sample_weight is None else sample_weight[m]
            lr = LogisticRegression(C=min(c_reg, 0.25), max_iter=1000, random_state=17).fit(
                scores[m].reshape(-1, 1), y[m], sample_weight=w_sub
            )
            if lr.coef_[0, 0] > 0:
                per_group[g] = {"coef": float(lr.coef_[0, 0]), "intercept": float(lr.intercept_[0])}
    return {"global": global_cal, "groups": per_group}


def apply_platt(scores: np.ndarray, groups: np.ndarray, cal: dict) -> np.ndarray:
    gcal = cal["global"]
    out = expit(scores * gcal["coef"] + gcal["intercept"])
    for g, sub in cal["groups"].items():
        m = groups == g
        if m.any():
            out[m] = expit(scores[m] * sub["coef"] + sub["intercept"])
    return np.clip(out, 1e-6, 1.0 - 1e-6)


def train_all_models(history_db: Path = HISTORY_DB_PATH, artifact_dir: Path = ARTIFACT_DIR) -> dict:
    """Train and evaluate all 5 improvements cleanly on purged chronological partitions."""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    ds = build_training_dataset(history_db=history_db)
    X, y_set, y_dir, meta = ds["X"], ds["y_settle"], ds["y_spot_up"], ds["meta"]
    tr, va, te = chronological_partitions(meta)

    closes = np.array([m["close_time"] for m in meta], dtype=np.int64)
    rems = np.array([m["remaining_min"] for m in meta], dtype=int)
    regs = np.array([m["regime"] for m in meta], dtype=int)
    ranks = np.array([m["strike_rank"] for m in meta], dtype=int)

    idx_dist_dvol = BTC_FEATURE_NAMES.index("dist_dvol")
    idx_dist_rvol = BTC_FEATURE_NAMES.index("dist_vol_1h")
    idx_dvol_av = BTC_FEATURE_NAMES.index("dvol_avail")

    # 1. Analytical Blended Vol Baseline (DVOL where available, else 1h RVol)
    z_blend = np.where(X[:, idx_dvol_av] > 0.5, 0.5 * X[:, idx_dist_dvol] + 0.5 * X[:, idx_dist_rvol], X[:, idx_dist_rvol])
    vol_params = _fit_vol_scale(z_blend[tr], y_set[tr], _event_weights(closes[tr]))
    p_vol_all = eval_vol_baseline(z_blend, vol_params)

    # 2. Dedicated 1-Hour Settlement Ensemble (balanced UP/DOWN weight to prevent macro bear/bull drift)
    set_blend = _fit_binary_blend(X[tr], y_set[tr], _event_weights(closes[tr], y_set[tr]))
    raw_set_all = _raw_blend_logits(set_blend, X)
    # Combine analytical baseline log-odds with ML score on validation
    blended_logit_all = 0.5 * _logit(p_vol_all) + 0.5 * raw_set_all
    settle_cal = _fit_platt_by_group(
        blended_logit_all[va], y_set[va], rems[va], min_n=100, sample_weight=_event_weights(closes[va], y_set[va])
    )
    p_settle_all = apply_platt(blended_logit_all, rems, settle_cal)

    # 3. Pure BTC Spot Direction Model + Regime Specialists (50/50 class-balanced so cannot just guess DOWN)
    X_dir = X[:, SPOT_DIRECTION_INDICES]
    dir_mask = (ranks == 0) & (y_dir != -1)
    tr_d = tr[dir_mask[tr]]
    va_d = va[dir_mask[va]]
    te_d = te[dir_mask[te]]

    dir_global = _fit_binary_blend(X_dir[tr_d], y_dir[tr_d], _event_weights(closes[tr_d], y_dir[tr_d]), conservative=True)
    dir_specialists = {}
    for reg_code in (REGIME_QUIET, REGIME_TREND, REGIME_REVERT):
        sub = tr_d[regs[tr_d] == reg_code]
        if len(sub) >= 120 and len(set(y_dir[sub].tolist())) == 2:
            dir_specialists[reg_code] = _fit_binary_blend(X_dir[sub], y_dir[sub], _event_weights(closes[sub], y_dir[sub]), conservative=True)

    def eval_spot_dir_logits(indices: np.ndarray) -> np.ndarray:
        g_l = _raw_blend_logits(dir_global, X_dir[indices])
        out = g_l.copy()
        for rc, sp in dir_specialists.items():
            m = regs[indices] == rc
            if m.any():
                out[m] = 0.5 * g_l[m] + 0.5 * _raw_blend_logits(sp, X_dir[indices[m]])
        return out

    spot_dir_scores_va = eval_spot_dir_logits(va_d)
    spot_dir_cal = _fit_platt_by_group(
        spot_dir_scores_va,
        y_dir[va_d],
        regs[va_d],
        min_n=100,
        c_reg=0.10,
        sample_weight=_event_weights(closes[va_d], y_dir[va_d]),
    )
    p_dir_te = apply_platt(eval_spot_dir_logits(te_d), regs[te_d], spot_dir_cal)

    # 4. Kalshi Market-Anchored Residual Mispricing Model (#5, strictly zero-intercept YES/NO symmetric)
    m_vecs, m_offs, m_idx = [], [], []
    for i, m in enumerate(meta):
        yb, ya = m["yb"], m["ya"]
        if yb is None or ya is None or not (0.01 <= yb <= ya <= 0.99):
            continue
        mid = 0.5 * (yb + ya)
        if not (0.02 <= mid <= 0.98):
            continue
        mv, moff = market_residual_vector(
            p_settle_all[i], yb, ya, m["mid_prev1"], m["mid_prev5"], m["mid_prev15"], m["k_vol"], m["k_oi"], float(m["remaining_min"])
        )
        m_vecs.append(mv); m_offs.append(moff); m_idx.append(i)

    m_idx = np.array(m_idx, dtype=int)
    m_X = np.asarray(m_vecs, dtype=float)
    m_off = np.asarray(m_offs, dtype=float)
    pos_map = {idx: pos for pos, idx in enumerate(m_idx)}
    tr_m = np.array([pos_map[i] for i in tr if i in pos_map], dtype=int)
    va_m = np.array([pos_map[i] for i in va if i in pos_map], dtype=int)
    te_m = np.array([pos_map[i] for i in te if i in pos_map], dtype=int)

    w_tr_m = _event_weights(closes[m_idx[tr_m]])
    # Zero mean subtraction & zero intercept -> zero directional YES/NO drift!
    m_scaler = StandardScaler(with_mean=False).fit(m_X[tr_m])
    Z_tr = np.clip(m_scaler.transform(m_X[tr_m]), -6.0, 6.0)
    y_tr_m = y_set[m_idx[tr_m]]

    def obj_fn(w: np.ndarray) -> tuple[float, np.ndarray]:
        sc = m_off[tr_m] + Z_tr @ w
        loss = float(np.sum(w_tr_m * (np.logaddexp(0.0, sc) - y_tr_m * sc)) + 25.0 * float(w @ w))
        grad = Z_tr.T @ (w_tr_m * (expit(sc) - y_tr_m)) + 50.0 * w
        return loss, grad

    opt = minimize(obj_fn, np.zeros(Z_tr.shape[1]), jac=True, method="L-BFGS-B")
    res_coef = opt.x
    res_int = 0.0

    def eval_res_prob(pos_indices: np.ndarray, strength: float) -> np.ndarray:
        z = np.clip(m_scaler.transform(m_X[pos_indices]), -6.0, 6.0)
        corr = np.clip(z @ res_coef + res_int, -1.5, 1.5)
        return expit(m_off[pos_indices] + strength * corr)

    w_va_m = _event_weights(closes[m_idx[va_m]])
    best_str = min(
        (0.0, 0.25, 0.5, 0.75, 1.0),
        key=lambda s: float(np.average((eval_res_prob(va_m, s) - y_set[m_idx[va_m]]) ** 2, weights=w_va_m)),
    )

    p_mkt_te = expit(m_off[te_m])
    p_res_te = eval_res_prob(te_m, best_str)

    # Summarize Held-Out Test Performance
    te_closes = closes[te]
    te_y = y_set[te]
    p_spot_baseline_te = (X[te, BTC_FEATURE_NAMES.index("strike_dist_bps")] >= 0).astype(float)

    settlement_report = {}
    for rem in CHECKPOINT_MINUTES:
        # ATM only vs ALL strikes
        for sub_name, mask_cond in [("ATM", ranks[te] == 0), ("ALL_STRIKES", np.ones(len(te), dtype=bool))]:
            m_r = (rems[te] == rem) & mask_cond
            if not m_r.any():
                continue
            y_sub = te_y[m_r]
            res_row = {
                "n": int(m_r.sum()),
                "spot_baseline_acc": float(accuracy_score(y_sub, p_spot_baseline_te[m_r] >= 0.5)),
                "vol_dvol_acc": float(accuracy_score(y_sub, p_vol_all[te[m_r]] >= 0.5)),
                "vol_dvol_brier": float(brier_score_loss(y_sub, p_vol_all[te[m_r]])),
                "ensemble_acc": float(accuracy_score(y_sub, p_settle_all[te[m_r]] >= 0.5)),
                "ensemble_brier": float(brier_score_loss(y_sub, p_settle_all[te[m_r]])),
                "ensemble_logloss": float(log_loss(y_sub, p_settle_all[te[m_r]], labels=[0, 1])),
            }
            # Include Kalshi mid comparator where quotes exist
            te_q_mask = np.isin(te[m_r], m_idx[te_m])
            if te_q_mask.any():
                q_positions = np.array([pos_map[idx] for idx in te[m_r][te_q_mask]], dtype=int)
                y_q = y_set[m_idx[q_positions]]
                pm_q = expit(m_off[q_positions])
                pr_q = eval_res_prob(q_positions, best_str)
                pe_q = p_settle_all[m_idx[q_positions]]
                res_row["quoted_n"] = int(len(y_q))
                res_row["kalshi_mid_acc"] = float(accuracy_score(y_q, pm_q >= 0.5))
                res_row["kalshi_mid_brier"] = float(brier_score_loss(y_q, pm_q))
                res_row["kalshi_mid_logloss"] = float(log_loss(y_q, pm_q, labels=[0, 1]))
                res_row["ensemble_quoted_brier"] = float(brier_score_loss(y_q, pe_q))
                res_row["residual_acc"] = float(accuracy_score(y_q, pr_q >= 0.5))
                res_row["residual_brier"] = float(brier_score_loss(y_q, pr_q))
                res_row["residual_logloss"] = float(log_loss(y_q, pr_q, labels=[0, 1]))
            settlement_report[f"{sub_name}_{rem}m"] = res_row

    # Summarize Pure BTC Direction (BTC_close > BTC_now) on Held-Out Test
    spot_dir_report = {}
    for rem in CHECKPOINT_MINUTES:
        m = rems[te_d] == rem
        if not m.any():
            continue
        p_s, y_s, rg_s = p_dir_te[m], y_dir[te_d[m]], regs[te_d[m]]
        conf_s = np.maximum(p_s, 1.0 - p_s)
        by_reg = {}
        for rc, rname in REGIME_NAMES.items():
            rm_mask = rg_s == rc
            if rm_mask.any():
                by_reg[rname] = {
                    "n": int(rm_mask.sum()),
                    "right": int(((p_s[rm_mask] >= 0.5) == y_s[rm_mask]).sum()),
                    "acc": float(accuracy_score(y_s[rm_mask], p_s[rm_mask] >= 0.5)),
                }
        hi55 = conf_s >= 0.55
        hi58 = conf_s >= 0.58
        spot_dir_report[f"{rem}m"] = {
            "n": int(m.sum()),
            "up_base_rate": float(y_s.mean()),
            "pred_up_rate": float((p_s >= 0.5).mean()),
            "right": int(((p_s >= 0.5) == y_s).sum()),
            "acc": float(accuracy_score(y_s, p_s >= 0.5)),
            "balanced_acc": float(0.5 * (
                float((p_s[y_s == 1] >= 0.5).mean()) if (y_s == 1).any() else 0.5
            ) + 0.5 * (
                float((p_s[y_s == 0] < 0.5).mean()) if (y_s == 0).any() else 0.5
            )),
            "brier": float(brier_score_loss(y_s, p_s)),
            "by_regime": by_reg,
            "conf_ge_55": {"n": int(hi55.sum()), "right": int(((p_s[hi55] >= 0.5) == y_s[hi55]).sum()), "acc": float(accuracy_score(y_s[hi55], p_s[hi55] >= 0.5)) if hi55.any() else None},
            "conf_ge_58": {"n": int(hi58.sum()), "right": int(((p_s[hi58] >= 0.5) == y_s[hi58]).sum()), "acc": float(accuracy_score(y_s[hi58], p_s[hi58] >= 0.5)) if hi58.any() else None},
        }

    bundle = {
        "schema": "btc1h-regime-v1",
        "created_at": time.time(),
        "feature_names": list(BTC_FEATURE_NAMES),
        "spot_direction_indices": list(SPOT_DIRECTION_INDICES),
        "market_feature_names": list(MARKET_FEATURE_NAMES),
        "vol_params": vol_params,
        "settle_blend": set_blend,
        "settle_cal": settle_cal,
        "dir_global": dir_global,
        "dir_specialists": dir_specialists,
        "spot_dir_cal": spot_dir_cal,
        "residual_model": {
            "mean": [0.0] * len(MARKET_FEATURE_NAMES),
            "scale": m_scaler.scale_.tolist(),
            "coef": res_coef.tolist(),
            "intercept": res_int,
            "strength": best_str,
        },
        "partitions": {
            "train_hours": len(set(closes[tr].tolist())),
            "val_hours": len(set(closes[va].tolist())),
            "test_hours": len(set(closes[te].tolist())),
            "test_start_utc": datetime.fromtimestamp(int(closes[te].min()), tz=timezone.utc).isoformat(),
            "test_end_utc": datetime.fromtimestamp(int(closes[te].max()), tz=timezone.utc).isoformat(),
        },
    }
    joblib.dump(bundle, artifact_dir / "model_bundle.joblib", compress=3)

    report = {
        "partitions": bundle["partitions"],
        "vol_params": vol_params,
        "residual_strength_selected": best_str,
        "settlement_held_out": settlement_report,
        "pure_btc_direction_held_out": spot_dir_report,
    }
    (artifact_dir / "training_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    # Save held-out test slice predictions cleanly for backtest.py
    te_eval = {
        "meta": [meta[i] for i in te],
        "p_vol": p_vol_all[te],
        "p_settle": p_settle_all[te],
        "p_dir_all": apply_platt(eval_spot_dir_logits(te), regs[te], spot_dir_cal),
        "regimes": regs[te],
        "p_kalshi_mid": np.array([0.5 * (meta[i]["yb"] + meta[i]["ya"]) if (meta[i]["yb"] is not None and meta[i]["ya"] is not None) else np.nan for i in te]),
        "p_residual": np.array([
            float(eval_res_prob(np.array([pos_map[i]]), best_str)[0]) if i in pos_map else np.nan
            for i in te
        ]),
    }
    joblib.dump(te_eval, artifact_dir / "held_out_eval.joblib", compress=3)
    print(json.dumps(report, indent=2), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", type=Path, default=HISTORY_DB_PATH)
    parser.add_argument("--out-dir", type=Path, default=ARTIFACT_DIR)
    args = parser.parse_args()
    train_all_models(history_db=args.history_db, artifact_dir=args.out_dir)


if __name__ == "__main__":
    main()
