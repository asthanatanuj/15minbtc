"""Causal, shared candle features for settlement research and paper decisions."""
import math

import numpy as np
from scipy.special import expit

SCHEMA = 'settlement-candles-v1'
BASE = ['settlement_z', 'distance_bps', 'volatility_bps', 'remaining_minutes', 'prior_candle']
CANDLES = ['body_fraction', 'upper_wick_fraction', 'lower_wick_fraction',
           'reclaim_up', 'reclaim_down']


def completed_minutes(bars, at, seconds, *, count=21):
    """Require every constituent bar and exclude the current incomplete minute."""
    if type(seconds) is not int or seconds <= 0 or 60 % seconds or type(count) is not int or count <= 0:
        raise ValueError('invalid_bar_interval')
    cutoff = int(at)//60*60
    indexed = {int(b['ts']): b for b in bars if b['close_ts'] <= cutoff
               and b['close_ts']-b['ts'] == seconds}
    result = []
    for start in range(cutoff-count*60, cutoff, 60):
        parts = [indexed.get(t) for t in range(start, start+60, seconds)]
        if any(b is None for b in parts):
            continue
        result.append(dict(ts=start, close_ts=start+60, open=parts[0]['open'],
                           high=max(b['high'] for b in parts), low=min(b['low'] for b in parts),
                           close=parts[-1]['close']))
    return result


def features(minutes, at, spot, strike, close_time):
    cutoff = int(at)//60*60
    rows = {b['ts']: b for b in minutes if b['close_ts'] <= cutoff}
    expected = list(range(cutoff-21*60, cutoff, 60))
    if any(t not in rows for t in expected):
        raise ValueError('incomplete_21_minute_history')
    bars = [rows[t] for t in expected]
    for b in bars:
        values = [b[k] for k in ('open', 'high', 'low', 'close')]
        if (not all(math.isfinite(v) and v > 0 for v in values)
                or b['low'] > min(b['open'], b['close'])
                or b['high'] < max(b['open'], b['close']) or b['high'] < b['low']):
            raise ValueError('invalid_ohlc')
    remaining = close_time-at
    if not all(math.isfinite(v) and v > 0 for v in (spot, strike, remaining)) or not 60 <= remaining <= 900:
        raise ValueError('unsupported_time_or_price')
    sigma = float(np.std(np.diff(np.log([b['close'] for b in bars])), ddof=1)*10000)
    if sigma <= 0:
        raise ValueError('zero_volatility')
    b = bars[-1]
    extent = b['high']-b['low']
    if extent <= 0:
        raise ValueError('zero_candle_range')
    distance = math.log(spot/strike)*10000
    z = (spot-strike)/spot*10000/sigma/math.sqrt(remaining/60-2/3)
    inside = b['ts'] >= close_time-900
    values = [max(-10, min(10, z)), distance, sigma, remaining/60, float(not inside),
              (b['close']-b['open'])/extent,
              (b['high']-max(b['open'], b['close']))/extent,
              (min(b['open'], b['close'])-b['low'])/extent,
              float(inside and b['low'] < strike < b['close']),
              float(inside and b['high'] > strike > b['close'])]
    return dict(schema=SCHEMA, values=values, at=at, candle=b, minutes=bars,
                source='Coinbase BTC-USD closed OHLC', spot=spot, strike=strike, close_time=close_time)


def probability(model, vector):
    x = np.asarray(vector[:len(model['mean'])], dtype=float)
    if not np.isfinite(x).all():
        raise ValueError('invalid_feature_vector')
    score = float(((x-model['mean'])/model['scale'])@model['coef']+model['intercept'])
    return float(expit(score*model['calibration'][0]+model['calibration'][1]))
