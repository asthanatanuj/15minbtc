"""Market-conditioned settlement probabilities for the archived November 27 BTC model."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, logit

from btc15.estimators import probabilities
from btc15.features import FEATURE_NAMES


PARENT = '991cec9fa179d701'
SCHEMA = 'btc15-settlement-pricing-v1'
TERMS = ('parent_minus_book', 'early_parent_minus_book', 'book_log_odds',
         'early_book_log_odds', 'standardized_strike_distance', 'near_strike_3m_return',
         'conflicting_3m_15m_parent_minus_book')
# One effective training observation per contract. Shrink toward a 25/75
# parent/book blend when data provide little evidence for a correction.
PRIOR = np.array([.25, 0., 0., 0., 0., 0., 0.])
PENALTY = 16.
INDEX = {name: i for i, name in enumerate(FEATURE_NAMES)}


def content_id(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def book_mid(book):
    """Require a two-sided, coherent binary book as actually observed."""
    try:
        yb, ya, nb, na = (float(book[k]) for k in ('yes_bid', 'yes_ask', 'no_bid', 'no_ask'))
    except (KeyError, ValueError, TypeError):
        return None
    if not (0 <= yb <= ya <= 1 and 0 <= nb <= na <= 1):
        return None
    bid, ask = max(yb, 1-na), min(ya, 1-nb)
    if bid > ask + 1e-7:
        return None
    return .5 * (bid + ask)


def design(parent, features, mids, minutes_left):
    x = np.atleast_2d(np.asarray(features, dtype=float))
    mid = np.atleast_1d(np.asarray(mids, dtype=float))
    left = np.atleast_1d(np.asarray(minutes_left, dtype=float))
    if (x.shape != (len(mid), len(FEATURE_NAMES)) or mid.shape != left.shape
            or not np.isfinite(x).all() or not np.all((mid >= 0) & (mid <= 1))
            or not np.all((left > 0) & (left <= 15))):
        raise ValueError('Invalid BTC feature, book probability or horizon')
    p = probabilities(parent, x)
    anchor = logit(np.clip(mid, .005, .995))
    difference = np.clip(logit(np.clip(p, .005, .995)) - anchor, -5, 5)
    early = left / 15
    sigma = np.maximum(x[:, INDEX['volatility_59_bps']], .5)
    z = x[:, INDEX['distance_to_target_bps']] / (sigma * np.sqrt(np.maximum(left - 2/3, 1/3)))
    fast = x[:, INDEX['return_3_bps']] / (sigma * np.sqrt(3))
    conflicting = x[:, INDEX['return_3_bps']] * x[:, INDEX['rolling_15m_return_bps']] < 0
    terms = np.column_stack((difference, early * difference, anchor, early * anchor,
                             np.clip(z, -4, 4), np.clip(fast, -3, 3) / (1 + np.abs(z)),
                             conflicting * difference))
    return p, anchor, terms


def market_weights(tickers):
    _, inverse, counts = np.unique(tickers, return_inverse=True, return_counts=True)
    return 1. / counts[inverse]


def fit_output(anchor, terms, outcomes, tickers):
    weights = market_weights(tickers)
    y = np.asarray(outcomes, dtype=float)
    if len(np.unique(y)) != 2 or not np.isin(y, [0, 1]).all():
        raise ValueError('Both official settlement outcomes are required')

    def objective(coef):
        scores = anchor + terms @ coef
        change = coef - PRIOR
        loss = weights @ (np.logaddexp(0., scores) - y * scores) + .5 * PENALTY * (change @ change)
        grad = terms.T @ (weights * (expit(scores) - y)) + PENALTY * change
        return loss, grad

    fitted = minimize(objective, PRIOR, jac=True, method='L-BFGS-B',
                      options={'ftol': 1e-13, 'gtol': 1e-8, 'maxiter': 400})
    if not fitted.success or not np.isfinite(fitted.x).all():
        raise RuntimeError(f'Output-layer fit failed: {fitted.message}')
    return fitted.x


def load(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if (data.get('schema') != SCHEMA or data.get('terms') != list(TERMS)
            or data['parent']['model_id'] != PARENT
            or data['parent']['feature_names'] != list(FEATURE_NAMES)
            or data['id'] != content_id({k: v for k, v in data.items() if k != 'id'})
            or len(data['coefficients']) != len(TERMS) or not np.isfinite(data['coefficients']).all()):
        raise ValueError('Settlement pricing artifact failed integrity checks')
    return data


def predict(model, features, midpoint, minutes_left):
    """Caller supplies completed parent features, verified Bitstamp availability and a fresh book."""
    parent, anchor, terms = design(model['parent'], features, midpoint, minutes_left)
    return parent, expit(anchor + terms @ model['coefficients'])
