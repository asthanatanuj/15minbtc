"""Directional settlement model with bounded calibration and explicit trends."""
from collections import Counter
import hashlib
import json
import math

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import expit
from sklearn.linear_model import LogisticRegression

from .candle_backtest import admission
from .settlement_features import features as settlement_features, probability

SCHEMA = 'btc15-trend-settlement-v1'
NAMES = ['settlement_z', 'distance_bps', 'return_3m_z', 'return_15m_z',
         'return_60m_z', 'body_fraction', 'wick_balance', 'strike_reclaim']
RULES = dict(schema=SCHEMA, lookback_minutes=61, volatility_returns=20,
             logistic_C=1., fit_intercept=False, scale='Weighted RMS about zero',
             calibration_penalty=20., calibration_blend=.25, calibration_max_shift=.02,
             calibration_intercept=0., calibration_can_create_entry=False,
             budget_including_fees=10., maximum_ask=.85, price_stress=.01,
             maximum_entries_per_ticker=1, exits='official_settlement',
             parameter_selection='Fixed before replay; no parameter search on reviewed losses')


def inputs(minutes, at, spot, strike, close_time):
    cutoff = int(at)//60*60
    indexed = {int(b['ts']): b for b in minutes if b['close_ts'] <= cutoff}
    expected = list(range(cutoff-61*60, cutoff, 60))
    if any(t not in indexed for t in expected):
        raise ValueError('incomplete_61_minute_history')
    bars = [indexed[t] for t in expected]
    for b in bars:
        prices = [b[k] for k in ('open','high','low','close')]
        if (b['close_ts'] != b['ts']+60 or not all(math.isfinite(v) and v > 0 for v in prices)
                or b['low'] > min(b['open'],b['close']) or b['high'] < max(b['open'],b['close'])):
            raise ValueError('invalid_ohlc')
    previous = settlement_features(bars[-21:],at,spot,strike,close_time)
    sigma = previous['values'][2]
    returns = [math.log(bars[-1]['close']/bars[-1-h]['close'])*10000 for h in (3,15,60)]
    normalized = [max(-10.,min(10.,value/(sigma*math.sqrt(h)))) for value,h in zip(returns,(3,15,60))]
    v = previous['values']
    vector = [v[0],v[1],*normalized,v[5],v[7]-v[6],v[8]-v[9]]
    return dict(schema=SCHEMA,values=vector,at=at,spot=spot,strike=strike,close_time=close_time,
                minutes=bars, candle=bars[-1], volatility_bps=sigma,
                returns_bps=dict(zip(('3m','15m','60m'),returns)),
                source='Coinbase BTC-USD complete one-minute candles',
                control_values=previous['values'])


def market_weights(rows):
    counts = Counter(r['ticker'] for r in rows)
    return np.array([1./counts[r['ticker']] for r in rows])


def fit(train, calibration):
    if len({r['ticker'] for r in train}) < 50 or len({r['ticker'] for r in calibration}) < 20:
        raise ValueError('Insufficient markets for trend training/calibration')
    if max(r['close_time'] for r in train) >= min(r['at'] for r in calibration):
        raise ValueError('Training labels overlap calibration decisions')
    x = np.array([r['trend_inputs']['values'] for r in train])
    weights = market_weights(train)
    scale = np.sqrt(np.average(x*x,axis=0,weights=weights))
    scale[scale < 1e-9] = 1.
    # Zero-centered signed inputs and no intercept enforce p(-x)=1-p(x).
    estimator = LogisticRegression(C=RULES['logistic_C'],fit_intercept=False,max_iter=2000)
    estimator.fit(x/scale,[r['actual_yes'] for r in train],sample_weight=weights)
    cx = np.array([r['trend_inputs']['values'] for r in calibration])
    scores = estimator.decision_function(cx/scale)
    y = np.array([r['actual_yes'] for r in calibration])
    cw = market_weights(calibration)
    def objective(slope):
        z = slope*scores
        return float(np.sum(cw*(np.logaddexp(0,z)-y*z))+.5*RULES['calibration_penalty']*(slope-1)**2)
    calibrated = minimize_scalar(objective,bounds=(.25,4.),method='bounded')
    if not calibrated.success or not np.isfinite(calibrated.fun):
        raise ValueError('Temperature calibration failed')
    return dict(names=NAMES,scale=scale.tolist(),coef=estimator.coef_[0].tolist(),
                temperature_slope=float(calibrated.x),rules=RULES)


def probabilities(model, values):
    if model['names'] != NAMES or len(values) != len(NAMES):
        raise ValueError('Trend feature schema mismatch')
    vector = np.asarray(values,dtype=float)
    if not np.isfinite(vector).all():
        raise ValueError('Invalid trend features')
    score = float((vector/model['scale'])@model['coef'])
    raw = float(expit(score))
    calibrated = float(expit(score*model['temperature_slope']))
    change = model['rules']['calibration_blend']*(calibrated-raw)
    bound = model['rules']['calibration_max_shift']
    return dict(raw_yes=raw,calibrated_yes=raw+max(-bound,min(bound,change)))


def entry_reason(bundle, arm, frozen, side, price):
    if not frozen or frozen.get('schema') != SCHEMA:
        return 'missing_trend_features'
    if arm == 'control':
        yes = probability(bundle['control'],frozen['control_values'])
        return None if admission(price,side,yes) else 'nonpositive_stressed_edge'
    if arm != 'trend':
        raise ValueError('Unknown trend study arm')
    estimates = probabilities(bundle['model'],frozen['values'])
    if not admission(price,side,estimates['raw_yes']):
        return 'raw_probability_insufficient'
    if not admission(price,side,estimates['calibrated_yes']):
        return 'calibrated_probability_insufficient'
    return None


def bundle_id(bundle):
    encoded = {k:v for k,v in bundle.items() if k != 'id'}
    return hashlib.sha256(json.dumps(encoded,sort_keys=True).encode()).hexdigest()[:16]


def load_bundle(path):
    bundle = json.loads(path.read_text())
    if bundle.get('schema') != SCHEMA or bundle_id(bundle) != bundle.get('id') or bundle['rules'] != RULES:
        raise ValueError('Frozen trend model integrity/rule check failed')
    if bundle['model']['rules'] != RULES:
        raise ValueError('Model probability rules differ from registered rules')
    return bundle
