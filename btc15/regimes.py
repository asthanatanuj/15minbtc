"""Past-only market regimes and third-venue observations, with explicit gaps."""

import numpy as np

REGIME_NAMES = ("regime_code", "relative_volatility_15m_24h", "trend_efficiency_60m",
                "trend_efficiency_180m", "reversal_strength_5m", "volatility_acceleration_5m_60m",
                "quiet_regime", "trend_regime", "reversal_regime")
THIRD_NAMES = ("bitfinex_available", "bitfinex_age_minutes", "bitfinex_coverage_180m",
               "bitfinex_basis_bps", "bitfinex_distance_bps", "three_venue_disagreement_bps",
               "three_venue_direction_agreement")
THIRD_NAMES += tuple(f"bitfinex_return_{n}m_bps" for n in (1, 5, 15, 60))
THIRD_NAMES += tuple(f"bitfinex_return_{n}m_available" for n in (1, 5, 15, 60))
ENRICH_NAMES = REGIME_NAMES + THIRD_NAMES


def regime_features(values):
    prices = values[:, 3]
    returns = np.diff(np.log(prices))
    sigma = {n: max(float(returns[-n:].std()), 1e-6) for n in (5, 15, 60, 1440)}
    efficiency = {n: float(abs(returns[-n:].sum()) / max(abs(returns[-n:]).sum(), 1e-12)) for n in (60, 180)}
    r5, r60 = float(returns[-5:].sum()), float(returns[-60:].sum())
    reversal = float(np.sign(-r60) * r5 / (sigma[60] * np.sqrt(5)))
    quiet = sigma[15] / sigma[1440] < .65
    trending = efficiency[60] > .3 and abs(r60) > sigma[60] * np.sqrt(60)
    reversing = reversal > 1.5
    code = 3 if reversing else 1 if quiet else 2 if trending else 0
    return np.array([code, sigma[15] / sigma[1440], efficiency[60], efficiency[180], reversal,
                     sigma[5] / sigma[60], float(quiet), float(trending), float(reversing)])


class ThirdVenueFrame:
    def __init__(self, candles):
        keys = sorted(candles)
        for key in keys:
            candles[key].validate()
            if candles[key].time != key:
                raise ValueError("Third-venue timestamp mismatch")
        self.times = np.asarray(keys, dtype=np.int64)
        self.prices = np.array([candles[k].close for k in keys], dtype=float)

    def features(self, cutoff, primary, secondary, strike):
        result = np.zeros(len(THIRD_NAMES))
        end = int(np.searchsorted(self.times, cutoff))
        if not end:
            result[1] = 180
            return result
        age = (cutoff - 60 - self.times[end - 1]) / 60
        start = int(np.searchsorted(self.times, cutoff - 180 * 60))
        result[1:3] = [min(age, 180), (end - start) / 180]
        if age != 0:
            return result  # No made-up candles or silently forward-filled prices.
        latest = self.prices[end - 1]
        result[0] = 1
        result[3:5] = [np.log(latest / primary) * 10000, np.log(latest / strike) * 10000]
        venues = [primary, latest] + ([secondary] if secondary is not None else [])
        result[5] = np.log(max(venues) / min(venues)) * 10000
        result[6] = max(sum(v >= strike for v in venues), sum(v < strike for v in venues)) / len(venues)
        for i, n in enumerate((1, 5, 15, 60)):
            required = cutoff - 60 - n * 60
            j = int(np.searchsorted(self.times, required))
            if j < end and self.times[j] == required:
                result[7 + i] = np.log(latest / self.prices[j]) * 10000
                result[11 + i] = 1
        return result
