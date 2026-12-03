"""Identical causal features for historical training and live observation."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .data import Candle, market_window
from .timing import DEFAULT_SECONDS, validate_horizon
from .multiscale import FeatureFrame, CONTEXT_NAMES, LOOKBACK_SECONDS, context_features
from .crossvenue import CROSS_NAMES, SECONDARY_LOOKBACK_SECONDS, cross_features
from .regimes import ENRICH_NAMES, ThirdVenueFrame, regime_features

SCHEMA = "btc15-regime-multivenue-v6"
LEGACY_FEATURE_NAMES = (
    "distance_to_target_bps", "distance_in_vol_units", "last_minute_mean_distance_bps",
    "return_1_bps", "return_3_bps", "return_5_bps", "return_10_bps", "return_30_bps",
    "volatility_10_bps", "volatility_30_bps", "volatility_59_bps", "volatility_ratio",
    "range_10_bps", "range_60_bps", "rsi_14", "recent_volume_ratio",
    "hour_sin", "hour_cos",
)
BASE_FEATURE_NAMES = LEGACY_FEATURE_NAMES + CONTEXT_NAMES
FEATURE_NAMES = BASE_FEATURE_NAMES + CROSS_NAMES + ENRICH_NAMES + ("minutes_remaining",)


def make_features(candles: dict[int, Candle], cutoff: int, strike: float,
                  remaining_seconds: int = DEFAULT_SECONDS, secondary_candles=None, third_candles=None) -> np.ndarray:
    """Only completed data before the decision; includes 27 hours of context."""
    validate_horizon(remaining_seconds)
    if cutoff % 60 or not math.isfinite(strike) or strike <= 0:
        raise ValueError("Invalid feature cutoff or target")
    frame = candles if isinstance(candles, FeatureFrame) else FeatureFrame(candles)
    context = frame.before(cutoff)
    hour = context[-60:]
    opens, highs, lows, closes, volume = hour.T
    returns = np.diff(np.log(closes))
    sig10, sig30, sig59 = [max(float(np.std(returns[-n:])), 1e-6) for n in (10, 30, 59)]
    distance = math.log(closes[-1] / strike)
    last_mean = float(hour[-1, :4].mean())
    changes = np.diff(closes[-15:])
    gain, loss = np.maximum(changes, 0).mean(), np.maximum(-changes, 0).mean()
    rsi = float(gain / (gain + loss)) if gain + loss else 0.5
    recent_volume = float(volume[-10:].sum() / max(volume.sum() / 6, 1e-9))
    phase = 2 * math.pi * (cutoff % 86400) / 86400

    def price_range(n: int) -> float:
        return math.log(float(highs[-n:].max() / lows[-n:].min())) * 10000

    values = [distance * 10000, distance / (sig30 * math.sqrt(remaining_seconds / 60)),
              math.log(last_mean / strike) * 10000]
    values += [math.log(closes[-1] / closes[-1 - n]) * 10000 for n in (1, 3, 5, 10, 30)]
    values += [sig10 * 10000, sig30 * 10000, sig59 * 10000, sig10 / sig59,
               price_range(10), price_range(60), rsi, recent_volume,
               math.sin(phase), math.cos(phase)]
    extra = np.zeros(len(CROSS_NAMES))
    if secondary_candles is not None:
        secondary = secondary_candles if isinstance(secondary_candles, FeatureFrame) else FeatureFrame(secondary_candles)
        extra = cross_features(context, secondary.before(cutoff, SECONDARY_LOOKBACK_SECONDS), strike, remaining_seconds)
    third = third_candles if isinstance(third_candles, ThirdVenueFrame) else ThirdVenueFrame(third_candles or {})
    third_values = third.features(cutoff, context[-1, 3],
                                  strike * np.exp(extra[0] / 10000) if secondary_candles is not None else None, strike)
    result = np.r_[values, context_features(context, cutoff, strike, remaining_seconds), extra,
                   regime_features(context), third_values, remaining_seconds / 60]
    if len(result) != len(FEATURE_NAMES) or not np.isfinite(result).all():
        raise ValueError("Invalid feature vector")
    return result


@dataclass
class Dataset:
    X: np.ndarray
    y: np.ndarray
    cutoffs: np.ndarray
    ends: np.ndarray
    tickers: list[str]
    skipped: int = 0
    remaining_seconds: int = DEFAULT_SECONDS


def build_dataset(markets: list[dict], candles: dict[int, Candle],
                  remaining_seconds: int = DEFAULT_SECONDS, secondary_candles=None, third_candles=None) -> Dataset:
    validate_horizon(remaining_seconds)
    frame = candles if isinstance(candles, FeatureFrame) else FeatureFrame(candles)
    secondary = (None if secondary_candles is None else secondary_candles if isinstance(secondary_candles, FeatureFrame)
                 else FeatureFrame(secondary_candles))
    third = third_candles if isinstance(third_candles, ThirdVenueFrame) else ThirdVenueFrame(third_candles or {})
    rows = []
    skipped = 0
    seen = set()
    for market in markets:
        try:
            _, end, strike = market_window(market)
            if (market.get("result") not in ("yes", "no") or market.get("is_provisional", False)
                    or market.get("status") not in ("finalized", "settled")):
                raise ValueError("Not a final binary settlement")
            if end in seen:
                raise ValueError("Duplicate market window")
            cutoff = end - remaining_seconds
            values = make_features(frame, cutoff, strike, remaining_seconds, secondary, third)
            rows.append((cutoff, end, market["ticker"], values, int(market["result"] == "yes")))
            seen.add(end)
        except (KeyError, TypeError, ValueError):
            skipped += 1
    rows.sort(key=lambda row: row[0])
    if not rows:
        raise ValueError("No complete examples with verified outcomes and one-minute data")
    return Dataset(np.stack([r[3] for r in rows]), np.array([r[4] for r in rows]),
                   np.array([r[0] for r in rows]), np.array([r[1] for r in rows]),
                   [r[2] for r in rows], skipped, remaining_seconds)
