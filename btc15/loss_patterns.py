"""Bounded emphasis on historical states resembling verified live mistakes.

Similarity never consults the historical outcome. Both successful and failed
analogues receive the same weight; probability calibration stays unweighted.
"""

import json
from pathlib import Path

import numpy as np

from .features import FEATURE_NAMES

FOCUS_SCHEMA = "btc15-loss-focus-v1"
PATTERN_NAMES = ("distance_in_vol_units", "distance_in_vol_60", "return_1_bps",
                 "return_5_bps", "rolling_60m_return_bps", "rolling_180m_return_bps",
                 "relative_volatility_15m_24h", "volatility_acceleration_5m_60m",
                 "three_venue_disagreement_bps", "minutes_remaining")


def pattern_values(X):
    X = np.atleast_2d(np.asarray(X, dtype=float))
    if X.shape[1] != len(FEATURE_NAMES) or not np.isfinite(X).all():
        raise ValueError("Invalid loss-pattern feature matrix")
    ix = {name: i for i, name in enumerate(FEATURE_NAMES)}
    direction = np.where(X[:, ix["distance_to_target_bps"]] >= 0, 1., -1.)
    vol = np.maximum(X[:, ix["volatility_59_bps"]], .01)
    result = X[:, [ix[k] for k in PATTERN_NAMES]].copy()
    result[:, :2] = np.abs(result[:, :2])
    for col, minutes in ((2, 1), (3, 5), (4, 60), (5, 180)):
        result[:, col] *= direction / (vol * np.sqrt(minutes))
    result[:, 8] /= vol
    result[:, 9] /= 5
    return np.clip(result, -12, 12)


def make_focus(X, seed_features, metadata):
    patterns = pattern_values(X)
    median = np.median(patterns, axis=0)
    scale = np.maximum(np.quantile(patterns, .75, axis=0) - np.quantile(patterns, .25, axis=0), .25)
    return {"schema": FOCUS_SCHEMA, "pattern_names": list(PATTERN_NAMES),
            "median": median.tolist(), "scale": scale.tolist(),
            "anchors": pattern_values(seed_features).tolist(), "metadata": metadata,
            "maximum_multiplier": 3., "bandwidth": .65,
            "calibration_weighting": "Unweighted natural outcome frequencies",
            "research_limitation": "Focus chosen after observing these losses; historical reuse is retrospective, not independent validation"}


def similarities(focus, X):
    if (focus.get("schema") != FOCUS_SCHEMA or focus.get("pattern_names") != list(PATTERN_NAMES)
            or not .1 <= focus["bandwidth"] <= 3):
        raise ValueError("Unrecognized loss focus")
    scale = np.asarray(focus["scale"], dtype=float)
    anchors = np.asarray(focus["anchors"], dtype=float)
    if scale.shape != (len(PATTERN_NAMES),) or np.any(scale <= 0) or not np.isfinite(scale).all():
        raise ValueError("Invalid loss-pattern scaling")
    if anchors.ndim != 2 or anchors.shape[1] != len(PATTERN_NAMES) or not len(anchors) or not np.isfinite(anchors).all():
        raise ValueError("Invalid loss-pattern anchors")
    values = pattern_values(X)
    distance = np.full(len(values), np.inf)
    for anchor in anchors:
        distance = np.minimum(distance, np.mean(((values - anchor) / scale) ** 2, axis=1))
    return np.exp(-distance / (2 * focus["bandwidth"] ** 2))


def emphasis_weights(focus, X):
    maximum = float(focus["maximum_multiplier"])
    if not 1 <= maximum <= 4:
        raise ValueError("Loss emphasis must be bounded between 1 and 4")
    return 1 + (maximum - 1) * similarities(focus, X)


def load_focus(path):
    path = Path(path)
    if not path.exists():
        return None
    focus = json.loads(path.read_text(encoding="utf-8"))
    # Exercise validation even before the first fit.
    emphasis_weights(focus, np.zeros((1, len(FEATURE_NAMES))))
    return focus
