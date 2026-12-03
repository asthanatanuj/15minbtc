"""Causal index-volatility research; separate from every frozen trading model."""
from collections import Counter
import argparse
import json
import math
from pathlib import Path
import time

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import expit, ndtr, stdtr

from .features import FEATURE_NAMES
from .index_queue import IndexQueueReader, score
from .model import model_hash, write_json
from .profitability import read_rows
from .settlement_research import average_moments

SCHEMA = 'btc15-index-uncertainty-v1'
FAMILIES = ('normal', 'student4', 'student8')
SIGMA_INDEX = FEATURE_NAMES.index('volatility_59_bps')


def volatility_statistics(series, end):
    """Five-second returns known by end+1, sampled on a fixed causal grid.

    series columns: event timestamp, receipt timestamp, index level. Receipt
    filtering happens before grid sampling, including for later corrections.
    """
    a = np.asarray(series, dtype=float)
    if a.ndim != 2 or a.shape[1] != 3 or not len(a):
        raise ValueError('Missing index history')
    a = a[(a[:, 0] <= end) & (a[:, 1] <= end+1)]
    if not len(a):
        raise ValueError('No causal index history')
    if not np.isfinite(a).all() or np.any(a[:, 2] <= 0) or np.any(np.diff(a[:, 0]) < 0):
        raise ValueError('Invalid or unsorted index history')
    grid = np.arange(end-3600, end+1, 5, dtype=float)
    ix = np.searchsorted(a[:, 0], grid, side='right')-1
    safe = np.maximum(ix, 0)
    good = (ix >= 0) & (grid-a[safe, 0] <= 2.1)
    paired = good[1:] & good[:-1]
    returns = np.diff(np.log(a[safe, 2]))*10000
    output = {}
    for minutes in (1, 5, 15, 60):
        n = minutes*12
        mask = paired[-n:]
        coverage = float(np.mean(mask))
        if coverage < .9:
            raise ValueError(f'Incomplete {minutes}-minute index history')
        output[f'coverage_{minutes}m'] = coverage
        # Quadratic variation includes large returns; they are never clipped.
        output[f'variance_{minutes}m'] = max(float(np.mean(returns[-n:][mask]**2)/5), 1e-8)
    # A long missing run cannot be hidden inside 90% overall coverage.
    missing = longest = 0
    for ok in paired:
        missing = 0 if ok else missing+1
        longest = max(longest, missing)
    if longest > 2:
        raise ValueError('Gap over ten seconds in index return coverage')
    v1, v5, v15, v60 = (output[f'variance_{m}m'] for m in (1, 5, 15, 60))
    output.update(adaptive_variance=max(.5*v5+.3*v15+.2*v60, .5*v1),
                  volatility_surge=v1/v60,
                  jump_score=float(np.max(np.abs(returns[paired]))/math.sqrt(5*v60)),
                  variance_end=float(end), variance_known_at=float(end+1),
                  latest_variance_event=float(a[safe[good], 0].max()),
                  latest_variance_receipt=float(a[safe[good], 1].max()))
    return output


class UncertaintyReader(IndexQueueReader):
    def __init__(self, path, *, historical=False):
        super().__init__(path)
        self.history = None
        self.cached_end = None
        self.cached_statistics = None
        if historical:
            self.history = np.asarray(self.db.execute("SELECT event_at,available_at,json_extract(payload,'$.value') "
                "FROM samples WHERE source='brti' ORDER BY event_at,available_at").fetchall(), dtype=float)

    def statistics(self, as_of):
        # Last completed five-second boundary plus a one-second receipt buffer.
        end = int(as_of//5)*5-5
        if self.cached_end != end:
            if self.history is None:
                rows = self.db.execute("SELECT event_at,available_at,json_extract(payload,'$.value') FROM samples "
                    "WHERE source='brti' AND event_at>=? AND event_at<=? AND available_at<=? "
                    'ORDER BY event_at,available_at', (end-3602, end, end+1)).fetchall()
                a = np.asarray(rows, dtype=float)
            else:
                lo = np.searchsorted(self.history[:, 0], end-3602)
                hi = np.searchsorted(self.history[:, 0], end, side='right')
                a = self.history[lo:hi]
            self.cached_statistics = volatility_statistics(a, end)
            self.cached_end = end
        return dict(self.cached_statistics)

    def snapshot(self, forecast, as_of):
        cutoff, close, created = (forecast[k] for k in ('forecast_cutoff', 'close_time', 'forecast_created_at'))
        if not cutoff <= created <= as_of < min(cutoff+60, close):
            raise ValueError('Need an already-issued current minute context')
        strike = float(forecast['target'])
        if not math.isfinite(strike) or strike <= 0:
            raise ValueError('Invalid settlement target')
        index = self.latest('brti', as_of)
        spot = float(index['payload']['value'])
        stats = self.statistics(as_of)
        remaining = close-as_of
        integral = self.integral(close-60, as_of) if remaining < 60 else None
        sigma = spot*math.sqrt(stats['adaptive_variance'])/10000
        mean, variance = average_moments(spot, sigma, remaining, observed_integral=integral)
        if variance <= 0:
            raise ValueError('No future settlement variance')
        hour_sigma = float(forecast['feature_snapshot'][SIGMA_INDEX])
        if not math.isfinite(hour_sigma) or hour_sigma <= 0:
            raise ValueError('Missing completed-hour reference volatility')
        _, hour_variance = average_moments(spot, spot*hour_sigma/10000/math.sqrt(60), remaining,
                                           observed_integral=integral)
        z = (mean-strike)/math.sqrt(variance)
        hour_p = float(np.clip(ndtr((mean-strike)/math.sqrt(hour_variance)), expit(-6), expit(6)))
        return dict(schema=SCHEMA, as_of=as_of, z=z, index_value=spot, strike=strike,
                    index_at=index['event_at'], index_available_at=index['available_at'],
                    partial_settlement_window=remaining < 60, seconds_remaining=remaining,
                    hour_gaussian_p=hour_p, **stats)


def probabilities(z, family, sd_scale):
    z = np.asarray(z, dtype=float)
    if family not in FAMILIES or not math.isfinite(sd_scale) or not .5 <= sd_scale <= 3 or not np.isfinite(z).all():
        raise ValueError('Invalid uncertainty distribution')
    standardized = z/sd_scale
    if family == 'normal':
        p = ndtr(standardized)
    else:
        df = int(family.removeprefix('student'))
        # Unit-variance Student t, not a different variance disguised as tails.
        p = stdtr(df, standardized*math.sqrt(df/(df-2)))
    return np.clip(p, 1e-6, 1-1e-6)


def predict(model, snapshot):
    if model.get('schema') != SCHEMA or snapshot.get('schema') != SCHEMA:
        raise ValueError('Uncertainty schema mismatch')
    return float(probabilities(snapshot['z'], model['family'], model['sd_scale']))


def metrics(rows, p):
    result = score(rows, p)
    counts = Counter(r['ticker'] for r in rows)
    y = np.array([r['actual_yes'] for r in rows])
    p = np.clip(p, 1e-6, 1-1e-6)
    losses = -y*np.log(p)-(1-y)*np.log1p(-p)
    result['equal_market_log_loss'] = float(sum(l/counts[r['ticker']] for l, r in zip(losses, rows))/len(counts))
    return result


def train(root, output):
    output.mkdir(parents=True, exist_ok=False)
    started = time.time()
    forecasts = [json.loads(r['details']) for r in read_rows(root/'data/paper.sqlite3',
                 'SELECT details FROM minute_forecasts ORDER BY cutoff')]
    labels = {r['ticker']: r for r in read_rows(root/'data/feedback.sqlite3', 'SELECT * FROM outcomes')
              if r['actual_yes'] in (0, 1) and r['close_time'] <= r['confirmed_at'] <= started}
    strikes = {r['ticker']: json.loads(r['raw']).get('floor_strike') for r in read_rows(root/'data/history.sqlite3',
                'SELECT ticker,raw FROM markets')}
    reader = UncertaintyReader(root/'data/research.sqlite3', historical=True)
    rows, rejected = [], Counter()
    try:
        for f in forecasts:
            label = labels.get(f['ticker'])
            if (not f['ticker'].startswith('KXBTC15M-') or not label
                    or label['close_time'] != f['close_time']):
                continue
            f.setdefault('target', strikes.get(f['ticker']))
            if not f.get('target'):
                f['target'] = strikes.get(f['ticker'])
            try:
                s = reader.snapshot(f, f['forecast_created_at'])
            except (ValueError, KeyError, TypeError) as exc:
                rejected[str(exc)] += 1
                continue
            rows.append(dict(ticker=f['ticker'], cutoff=f['forecast_cutoff'], created_at=f['forecast_created_at'],
                             close_time=f['close_time'], actual_yes=label['actual_yes'], snapshot=s,
                             baseline_p=f['p_yes'], baseline_model_id=f['model_id']))
            if len(rows) % 1000 == 0:
                print(f'Built {len(rows)} causal index uncertainty snapshots', flush=True)
    finally:
        reader.close()
    ends = {r['ticker']: r['close_time'] for r in rows}
    tickers = sorted(ends, key=ends.get)
    if len(tickers) < 100:
        raise ValueError('Need at least 100 distinct contracts with complete index history')
    cal_start, test_start = (ends[tickers[int(len(tickers)*f)]] for f in (.6, .8))
    cal_cutoff = min(r['cutoff'] for r in rows if r['close_time'] >= cal_start)
    test_cutoff = min(r['cutoff'] for r in rows if r['close_time'] >= test_start)
    groups = dict(fitting=[r for r in rows if r['close_time'] < cal_cutoff-3600],
                  calibration=[r for r in rows if cal_start <= r['close_time'] < test_cutoff-3600],
                  test=[r for r in rows if r['close_time'] >= test_start])
    if any(len({r['ticker'] for r in g}) < 10 for g in groups.values()):
        raise ValueError('Insufficient independent contracts after chronological embargoes')
    fitting = groups['fitting']
    z = np.array([r['snapshot']['z'] for r in fitting])
    y = np.array([r['actual_yes'] for r in fitting])
    counts = Counter(r['ticker'] for r in fitting)
    weights = np.array([1/counts[r['ticker']] for r in fitting])
    options = []
    for family in FAMILIES:
        def objective(log_scale):
            p = probabilities(z, family, math.exp(log_scale))
            return float(np.sum(weights*(-y*np.log(p)-(1-y)*np.log1p(-p)))+2*log_scale**2)
        fit = minimize_scalar(objective, bounds=(math.log(.5), math.log(3)), method='bounded')
        if not fit.success:
            raise ValueError('Variance scale fit failed')
        scale = math.exp(fit.x)
        cp = probabilities([r['snapshot']['z'] for r in groups['calibration']], family, scale)
        options.append(dict(family=family, sd_scale=scale, calibration=metrics(groups['calibration'], cp)))
    selected = min(options, key=lambda m: m['calibration']['equal_market_log_loss'])
    model = dict(kind='index_uncertainty', schema=SCHEMA, family=selected['family'], sd_scale=selected['sd_scale'],
                 created_at=time.time(), research_only=True, automatic_promotion=False,
                 maximum_feature_lookback_seconds=3600,
                 training_latest_settlement=max(r['close_time'] for r in fitting),
                 selection_latest_settlement=max(r['close_time'] for r in groups['calibration']),
                 variance_weights=dict(v5m=.5, v15m=.3, v60m=.2, v1m_floor=.5))
    model['model_id'] = model_hash(model)
    test = groups['test']
    test_predictions = [predict(model, r['snapshot']) for r in test]
    comparison = {o['family']: metrics(test, probabilities([r['snapshot']['z'] for r in test], o['family'], o['sd_scale']))
                  for o in options}
    comparison['hour_gaussian_control'] = metrics(test, [r['snapshot']['hour_gaussian_p'] for r in test])
    comparison['issued_model_mix'] = metrics(test, [r['baseline_p'] for r in test])
    report = dict(created_at=time.time(), data_cutoff=started, model_id=model['model_id'],
                  selected_family=model['family'], selected_sd_scale=model['sd_scale'], selection_options=options,
                  partitions={name: dict(markets=len({r['ticker'] for r in g}), snapshots=len(g),
                      first_decision=min(r['cutoff'] for r in g), last_settlement=max(r['close_time'] for r in g))
                      for name, g in groups.items()}, test=comparison, rejected=dict(rejected),
                  independent_prospective_evidence=False, promoted_to_main=False,
                  warning='Reused historical dates; family selected on calibration only. All test variants reported; no after-test reselection.')
    write_json(output/'model.json', model)
    write_json(output/'report.json', report)
    write_json(output/'test_predictions.json', [{**{k: r[k] for k in ('ticker', 'cutoff', 'created_at', 'close_time', 'actual_yes')},
               'p_yes': p, 'volatility_surge': r['snapshot']['volatility_surge'],
               'jump_score': r['snapshot']['jump_score']} for r, p in zip(test, test_predictions)])
    return model, report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    model, report = train(Path(__file__).resolve().parents[1], args.output)
    print(json.dumps(report, indent=2))
