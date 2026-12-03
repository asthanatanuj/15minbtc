"""Descriptive reliability of the signals selected as cheap, by distinct market."""
from collections import defaultdict
import math


BINS = dict(confidence=(.7, .8, .9, 1.000001), ask=(0, .6, .75, .9, 1.000001),
            seconds_left=(0, 60, 180, 300, 600, 901),
            disagreement=(-1, 0, .05, .15, 1.000001), volatility_surge=(0, 1, 2, 1e12))


def selection_reliability(rows, cfg):
    """rows have causal issued/quote timestamps and official labels, not fills.

    Every cell uses the first matching observation per market. A market may be
    in multiple different cells; cell counts must never be summed as trials.
    """
    cells = defaultdict(dict)
    for r in sorted(rows, key=lambda x: x['observed']):
        if not (r['source_created'] <= r['quote_at'] <= r['received_at'] <= r['observed'] < r['close_time']):
            raise ValueError('Unpaired or noncausal prediction')
        if r['actual_yes'] not in (0, 1) or not math.isfinite(r['p_yes']) or not 0 <= r['p_yes'] <= 1:
            raise ValueError('Need a probability and an official binary outcome')
        side = 'yes' if r['p_yes'] >= .5 else 'no'
        p = max(r['p_yes'], 1-r['p_yes'])
        ask, bid = r[side+'_ask'], r[side+'_bid']
        if not 0 < bid <= ask < 1:
            raise ValueError('Invalid outcome quote')
        cost = ask+cfg.fee_per_contract+cfg.slippage_per_contract
        values = dict(confidence=p, ask=ask, seconds_left=r['close_time']-r['received_at'],
                      disagreement=p-(ask+bid)/2, volatility_surge=r.get('volatility_surge'))
        item = dict(confidence=p, correct=int((side == 'yes') == r['actual_yes']),
                    assumed_cost=cost, market_probability=(ask+bid)/2)
        cells['all'].setdefault(r['ticker'], item)
        if (p >= cfg.confidence_threshold and ask < cfg.max_entry_ask
                and ask-bid <= cfg.max_spread+1e-12 and p-cost >= cfg.minimum_edge-1e-12):
            cells['entry_candidates'].setdefault(r['ticker'], item)
        for feature, bounds in BINS.items():
            value = values[feature]
            if value is None or not math.isfinite(value):
                continue
            for lo, hi in zip(bounds, bounds[1:]):
                if lo <= value < hi:
                    cells[f'{feature}:{lo:g}..{hi:g}'].setdefault(r['ticker'], item)
                    break
    result = {}
    for name, group in sorted(cells.items()):
        g = list(group.values())
        n = len(g)
        accuracy = sum(r['correct'] for r in g)/n
        confidence = sum(r['confidence'] for r in g)/n
        result[name] = dict(markets=n, correct=sum(r['correct'] for r in g), accuracy=accuracy,
                            mean_forecast=confidence, forecast_minus_outcome=confidence-accuracy,
                            mean_market_probability=sum(r['market_probability'] for r in g)/n,
                            mean_assumed_cost=sum(r['assumed_cost'] for r in g)/n)
    return result
