"""Causal rolling context and completed UTC-aligned candles from one price feed."""

from __future__ import annotations

import numpy as np

ROLLING_MINUTES = (15, 60, 180, 360, 720, 1440)
BAR_MINUTES = (5, 15, 60, 180)
ROLLING_STATS = ("return_bps", "volatility_bps", "trend_strength", "range_position",
                 "volume_ratio", "vwap_distance_bps", "up_fraction")
BAR_STATS = ("return_1_bps", "return_2_bps", "return_3_bps", "return_4_bars_bps",
             "body_fraction", "upper_wick", "lower_wick", "range_position",
             "volume_ratio", "rsi", "mean_3_vs_8_bps", "partial_return_bps")
CONTEXT_NAMES = tuple(f"rolling_{n}m_{stat}" for n in ROLLING_MINUTES for stat in ROLLING_STATS)
CONTEXT_NAMES += tuple(f"bars_{n}m_{stat}" for n in BAR_MINUTES for stat in BAR_STATS)
CONTEXT_NAMES += ("distance_in_vol_5", "distance_in_vol_15", "distance_in_vol_60",
                  "distance_in_vol_180", "distance_in_vol_1440", "week_sin", "week_cos")
LOOKBACK_SECONDS = 27 * 3600


class FeatureFrame:
    """Validate the cache once; historical examples then slice shared arrays."""

    def __init__(self, candles):
        keys = sorted(candles)
        self.times = np.asarray(keys, dtype=np.int64)
        self.values = np.asarray([[candles[t].open, candles[t].high, candles[t].low,
                                   candles[t].close, candles[t].volume] for t in keys], dtype=float)
        if not keys or self.values.shape != (len(keys), 5):
            raise ValueError("No minute candles")
        valid = (np.isfinite(self.values).all(axis=1) & (self.values[:, :4] > 0).all(axis=1)
                 & (self.values[:, 4] >= 0) & (self.times % 60 == 0)
                 & (self.values[:, 2] <= self.values[:, :4].min(axis=1))
                 & (self.values[:, 1] >= self.values[:, :4].max(axis=1)))
        valid &= np.asarray([candles[t].time == t for t in keys])
        # Prefix sums let each example check gaps/invalid rows in constant time.
        self.invalid = np.r_[0, np.cumsum(~valid)]
        self.gaps = np.r_[0, np.cumsum(np.diff(self.times) != 60)]

    def before(self, cutoff, lookback_seconds=LOOKBACK_SECONDS):
        end = int(np.searchsorted(self.times, cutoff))
        start = end - lookback_seconds // 60
        if (start < 0 or end == 0 or self.times[start] != cutoff - lookback_seconds
                or self.times[end - 1] != cutoff - 60
                or self.gaps[end - 1] != self.gaps[start]):
            raise ValueError("Missing completed minute candles in the 27-hour context")
        if self.invalid[end] != self.invalid[start]:
            raise ValueError("Invalid candle in feature context")
        return self.values[start:end]


def context_features(values, cutoff, strike, remaining_seconds):
    opens, highs, lows, closes, volumes = values.T
    returns = np.diff(np.log(closes))
    latest = closes[-1]
    distance = np.log(latest / strike)
    daily_volume = max(volumes[-1440:].sum(), 1e-12)
    result = []
    for n in ROLLING_MINUTES:
        ret = np.log(latest / opens[-n])
        vol = max(float(returns[-n:].std()), 1e-6)
        hi, lo = highs[-n:].max(), lows[-n:].min()
        weight = volumes[-n:]
        typical = (highs[-n:] + lows[-n:] + closes[-n:]) / 3
        vwap = (float(typical @ weight / weight.sum()) if weight.sum() else float(typical.mean()))
        result.extend((ret * 10000, vol * 10000, ret / (vol * np.sqrt(n)),
                       (latest - lo) / max(hi - lo, 1e-9),
                       float(weight.sum() / (daily_volume * n / 1440)),
                       float(np.log(latest / vwap) * 10000), float((returns[-n:] > 0).mean())))
    for n in BAR_MINUTES:
        # Exclude the current partially formed higher-timeframe candle.
        aligned_end = cutoff // (n * 60) * (n * 60)
        lag = (cutoff - aligned_end) // 60
        end = len(values) - lag
        bars = values[end - 8 * n:end].reshape(8, n, 5)
        op = bars[:, 0, 0]
        hi, lo, cl, volume = bars[:, :, 1].max(axis=1), bars[:, :, 2].min(axis=1), bars[:, -1, 3], bars[:, :, 4].sum(axis=1)
        bar_returns = np.log(cl / op)
        span = max(float(hi[-1] - lo[-1]), 1e-9)
        changes = np.diff(cl)
        gain, loss = np.maximum(changes, 0).sum(), np.maximum(-changes, 0).sum()
        result.extend((bar_returns[-1] * 10000, bar_returns[-2] * 10000, bar_returns[-3] * 10000,
                       np.log(cl[-1] / op[-4]) * 10000,
                       (cl[-1] - op[-1]) / span, (hi[-1] - max(cl[-1], op[-1])) / span,
                       (min(cl[-1], op[-1]) - lo[-1]) / span,
                       (cl[-1] - lo.min()) / max(float(hi.max() - lo.min()), 1e-9),
                       volume[-1] / max(float(volume.mean()), 1e-12),
                       gain / (gain + loss) if gain + loss else .5,
                       np.log(cl[-3:].mean() / cl.mean()) * 10000,
                       np.log(latest / cl[-1]) * 10000))
    for n in (5, 15, 60, 180, 1440):
        result.append(distance / (max(float(returns[-n:].std()), 1e-6) * np.sqrt(remaining_seconds / 60)))
    phase = 2 * np.pi * (cutoff % (7 * 86400)) / (7 * 86400)
    result.extend((np.sin(phase), np.cos(phase)))
    return np.asarray(result, dtype=float)
