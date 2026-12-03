"""Completed-minute features from independent Coinbase and Bitstamp prices."""

import numpy as np

SECONDARY_LOOKBACK_SECONDS = 3 * 3600
CROSS_NAMES = ("bitstamp_distance_bps", "two_venue_mean_distance_bps", "bitstamp_basis_bps",
               "basis_mean_5m", "basis_std_15m", "basis_change_1m", "basis_change_5m",
               "basis_change_15m", "basis_change_60m")
CROSS_NAMES += tuple(f"bitstamp_return_{n}m_bps" for n in (1, 3, 5, 15, 60))
CROSS_NAMES += tuple(f"relative_return_{n}m_bps" for n in (1, 3, 5, 15, 60))
CROSS_NAMES += ("bitstamp_volatility_15m", "bitstamp_distance_in_vol_units", "bitstamp_volume_ratio",
                "bitstamp_leads_coinbase_corr", "coinbase_leads_bitstamp_corr")


def correlation(a, b):
    scale = float(a.std() * b.std())
    return float(np.mean((a - a.mean()) * (b - b.mean())) / scale) if scale > 1e-16 else 0.


def cross_features(coinbase, bitstamp, strike, remaining_seconds):
    cb, bs = coinbase[-180:, 3], bitstamp[:, 3]
    basis = np.log(bs / cb) * 10000
    r_cb, r_bs = np.diff(np.log(cb)), np.diff(np.log(bs))
    sigma = max(float(r_bs[-15:].std()), 1e-6)
    result = [np.log(bs[-1] / strike) * 10000, np.log((bs[-1] + cb[-1]) / (2 * strike)) * 10000,
              basis[-1], basis[-5:].mean(), basis[-15:].std()]
    result += [basis[-1] - basis[-1 - n] for n in (1, 5, 15, 60)]
    result += [np.log(bs[-1] / bs[-1 - n]) * 10000 for n in (1, 3, 5, 15, 60)]
    result += [(np.log(bs[-1] / bs[-1 - n]) - np.log(cb[-1] / cb[-1 - n])) * 10000
               for n in (1, 3, 5, 15, 60)]
    result += [sigma * 10000, np.log(bs[-1] / strike) / (sigma * np.sqrt(remaining_seconds / 60)),
               bitstamp[-5:, 4].sum() / max(float(bitstamp[-60:, 4].sum() / 12), 1e-12),
               correlation(r_bs[-61:-1], r_cb[-60:]), correlation(r_cb[-61:-1], r_bs[-60:])]
    values = np.asarray(result, dtype=float)
    if len(values) != len(CROSS_NAMES) or not np.isfinite(values).all():
        raise ValueError("Invalid cross-exchange features")
    return values
