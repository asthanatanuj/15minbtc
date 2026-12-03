"""Causal sub-minute inputs; Robinhood prices are evaluation data, not features."""

import math

import numpy as np

from .context import AUX_NAMES, AUX_SCHEMA
from .features import FEATURE_NAMES, SCHEMA

LEAD_SCHEMA = "btc15-fast-lead-v1"
LEAD_NAMES = ("incumbent_logit", "minutes_remaining", "minute_age", "live_distance_vol",
              "change_since_candle_vol", "candle_distance_vol", "volatility_15m_24h", "volatility_acceleration")
LEAD_NAMES += tuple(f"{field}_{n}s" for n in (10,30,60) for field in ("return_vol", "flow", "log_trades"))
LEAD_NAMES += ("book_imbalance", "spread_vol", "microprice_vol", "venue_count", "venue_available",
               "venue_dispersion_vol", "venue_median_distance_vol", "brti_available", "brti_distance_vol",
               "brti_average_available", "brti_average_distance_vol", "return_60m_vol", "return_180m_vol")
LEAD_NAMES += tuple(f"regime_{r}" for r in range(4))


def lead_features(forecast, context, now):
    cutoff, end = forecast['forecast_cutoff'], forecast['close_time']
    if (forecast.get('feature_schema') != SCHEMA or not cutoff <= forecast['forecast_created_at'] <= now < cutoff+60
            or now >= end or context.get('schema') != AUX_SCHEMA or not forecast['forecast_created_at'] <= context['as_of'] <= now):
        raise ValueError('A current, already-issued minute forecast and causal context are required')
    x=np.asarray(forecast['feature_snapshot'],dtype=float)
    a=np.asarray(context['values'],dtype=float)
    if x.shape!=(len(FEATURE_NAMES),) or a.shape!=(len(AUX_NAMES),) or not np.isfinite(x).all() or not np.isfinite(a).all():
        raise ValueError('Invalid fast-model features')
    aux=dict(zip(AUX_NAMES,a)); features=dict(zip(FEATURE_NAMES,x))
    observed=context.get('micro_observed_at')
    available=context.get('micro_available_at',context['as_of'])
    if (not aux['micro_available'] or aux['coverage_60s']!=1 or observed is None
            or not now-5 <= observed <= context['as_of'] or available>context['as_of']):
        raise ValueError('Complete, fresh observed microstructure is required')
    p=float(forecast['p_yes'])
    if not 0<=p<=1: raise ValueError('Invalid incumbent probability')
    p=float(np.clip(p,1e-6,1-1e-6))
    minutes=(end-now)/60
    sigma=max(features['volatility_59_bps'],.01)
    terminal_sigma=sigma*math.sqrt(max(minutes,1/60))
    distance=aux['micro_distance_bps']
    result=[math.log(p/(1-p)),minutes,(now-cutoff)/60,distance/terminal_sigma,
            (distance-features['distance_to_target_bps'])/sigma,features['distance_in_vol_units'],
            features['relative_volatility_15m_24h'],features['volatility_acceleration_5m_60m']]
    for n in (10,30,60):
        result.extend([aux[f'return_{n}s_bps']/sigma,aux[f'flow_imbalance_{n}s'],math.log1p(aux[f'trade_count_{n}s'])])
    venues=aux['fresh_venue_count']>=2
    result.extend([aux['book_imbalance_10'],aux['spread_bps']/sigma,aux['microprice_offset_bps']/sigma,
                   aux['fresh_venue_count']/4,float(venues),aux['venue_dispersion_bps']/sigma,
                   aux['venue_median_distance_bps']/terminal_sigma if venues else 0.,
                   aux['brti_available'],aux['brti_distance_bps']/terminal_sigma,
                   aux['brti_average_available'],aux['brti_average_distance_bps']/terminal_sigma,
                   features['rolling_60m_return_bps']/(sigma*math.sqrt(60)),
                   features['rolling_180m_return_bps']/(sigma*math.sqrt(180))])
    result.extend(float(aux['regime_code']==r) for r in range(4))
    if len(result)!=len(LEAD_NAMES) or not np.isfinite(result).all(): raise ValueError('Invalid fast-model output features')
    # Flags prevent a new feed configuration from silently changing the model's domain.
    feeds=context.get('feeds',{})
    mode=f"{int(aux['brti_available'])}{int(aux['brti_average_available'])}{int(venues)}:"+''.join(
        str(int(bool(feeds.get(source)))) for source in ('bitstamp_quote','bitfinex_quote','kraken_quote'))
    return np.clip(result,-40,40),mode


def early_policy(incumbent, candidate, threshold=.8):
    """Retain every incumbent >=80% signal; only test additional earlier signals."""
    if candidate is None or max(incumbent,1-incumbent)>=threshold:
        return incumbent
    return float(candidate)
