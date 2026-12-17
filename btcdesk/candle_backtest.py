"""Frozen chronological settlement/candle model comparison and quote replay."""
import argparse
from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, timezone
import hashlib
import html
import io
import json
from pathlib import Path
import sqlite3
import time

import numpy as np
import requests
from sklearn.linear_model import LogisticRegression

from btc15.data import market_window
from .bucko_tracker import write_text
from .combo_paper import UNITS, fee, public_market
from .combo_settlement import entry_quote, quantity_for_budget
from .settlement_features import BASE, CANDLES, SCHEMA, completed_minutes, features, probability


def readonly(path):
    db = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def write_csv(path, rows):
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(rows[0]) if rows else ['empty'])
    writer.writeheader()
    writer.writerows(rows)
    write_text(path, output.getvalue())


def archive_cases(root):
    markets = {}
    with closing(readonly(root/'data/history.sqlite3')) as db:
        for row in db.execute("SELECT raw FROM markets WHERE ticker LIKE 'KXBTC15M-%'"):
            m = json.loads(row['raw'])
            if m.get('result') not in ('yes', 'no') or m.get('status') not in ('settled', 'finalized'):
                continue
            try:
                _, close, strike = market_window(m)
            except (ValueError, KeyError, TypeError):
                continue
            markets[close, round(strike, 6)] = m
    with np.load(root/'artifacts/scalp_runs/20261214-exit-coverage-v2/coinbase_5s.npz') as raw:
        bars = [dict(ts=int(at)-5, close_ts=int(at), open=float(b[0]), high=float(b[1]),
                     low=float(b[2]), close=float(b[3])) for at, b in zip(raw['known_at'], raw['bars'])]
    times = np.array([b['close_ts'] for b in bars])
    cases, excluded = [], Counter()
    with (root/'data/reports/combo-historical/calls.csv').open() as f:
        for row in csv.DictReader(f):
            if row['combo'] != '1':
                continue
            at, close, strike = (float(row[k]) for k in ('at', 'close', 'strike'))
            m = markets.get((close, round(strike, 6)))
            if m is None:
                excluded['missing_official_result'] += 1
                continue
            i = int(np.searchsorted(times, int(at)//60*60, side='right'))
            try:
                inputs = features(completed_minutes(bars[max(0, i-270):i], at, 5), at,
                                  float(row['spot']), strike, close)
            except ValueError as exc:
                excluded[str(exc)] += 1
                continue
            cases.append(dict(ticker=m['ticker'], at=at, close_time=close, actual_yes=int(m['result']=='yes'),
                              side='UP' if row['up']=='1' else 'DOWN', inputs=inputs))
    return sorted(cases, key=lambda r: (r['close_time'], r['at'])), dict(excluded)


def fit_models(train, calibration):
    result = {}
    for arm, names in [('settlement', BASE), ('candles', BASE+CANDLES)]:
        x = np.array([r['inputs']['values'][:len(names)] for r in train])
        y = np.array([r['actual_yes'] for r in train])
        counts = Counter(r['ticker'] for r in train)
        weights = np.array([1/counts[r['ticker']] for r in train])
        weights *= len(weights)/weights.sum()
        mean = np.average(x, axis=0, weights=weights)
        scale = np.sqrt(np.average((x-mean)**2, axis=0, weights=weights))
        scale[scale < 1e-9] = 1
        estimator = LogisticRegression(C=1., max_iter=2000, solver='lbfgs')
        estimator.fit((x-mean)/scale, y, sample_weight=weights)
        cx = np.array([r['inputs']['values'][:len(names)] for r in calibration])
        scores = estimator.decision_function((cx-mean)/scale).reshape(-1, 1)
        counts = Counter(r['ticker'] for r in calibration)
        weights = np.array([1/counts[r['ticker']] for r in calibration])
        weights *= len(weights)/weights.sum()
        calibrator = LogisticRegression(C=.1, max_iter=2000)
        calibrator.fit(scores, [r['actual_yes'] for r in calibration], sample_weight=weights)
        result[arm] = dict(names=names, mean=mean.tolist(), scale=scale.tolist(),
                           coef=estimator.coef_[0].tolist(), intercept=float(estimator.intercept_[0]),
                           calibration=[float(calibrator.coef_[0, 0]), float(calibrator.intercept_[0])])
    return result


def prediction_metrics(cases, models):
    # One forecast per market prevents repeated calls from inflating precision.
    first = {}
    for r in cases:
        first.setdefault(r['ticker'], r)
    rows = list(first.values())
    result = {}
    for name, model in models.items():
        probs = np.array([probability(model, r['inputs']['values']) for r in rows])
        y = np.array([r['actual_yes'] for r in rows])
        result[name] = dict(markets=len(rows), brier=float(np.mean((probs-y)**2)),
                            accuracy=float(np.mean((probs >= .5)==y)),
                            mean_yes_probability=float(probs.mean()), yes_rate=float(y.mean()))
    return result


def minute_history(start, end, path):
    """Bounded historical download, isolated from the stopped raw collector."""
    if path.exists():
        cached = json.loads(path.read_text())
        if cached['start'] <= start and cached['end'] >= end:
            return cached['bars']
    indexed = {}
    with requests.Session() as session:
        for at in range(int(start)//60*60, int(end)+60, 290*60):
            finish = min(at+290*60, int(end)+60)
            params = dict(granularity=60,
                          start=datetime.fromtimestamp(at, timezone.utc).isoformat(),
                          end=datetime.fromtimestamp(finish, timezone.utc).isoformat())
            for attempt in range(3):
                try:
                    response = session.get('https://api.exchange.coinbase.com/products/BTC-USD/candles',
                                           params=params, timeout=15)
                    response.raise_for_status()
                    for t, low, high, opened, closed, volume in response.json():
                        if start-60 <= t <= end:
                            indexed[t] = dict(ts=t, close_ts=t+60, open=opened, high=high, low=low, close=closed)
                    break
                except (requests.RequestException, ValueError):
                    if attempt == 2:
                        raise
                    time.sleep(1)
            time.sleep(.15)
    bars = [indexed[t] for t in sorted(indexed)]
    write_text(path, json.dumps(dict(start=start, end=end, bars=bars)))
    return bars


def recent_cases(root, state, output):
    with closing(readonly(state/'combo-settlement.sqlite3')) as db:
        cutoff = time.time()-60
        rows = [dict(r) for r in db.execute('''SELECT t.*,s.snapshot_json FROM trades t
            JOIN signals s ON s.run_id=t.run_id AND s.source_id=t.source_id
            WHERE t.close_time<? AND t.attempted_at IS NOT NULL ORDER BY t.created_at,t.id''', (cutoff,))]
        source_coverage = dict(db.execute('SELECT state,COUNT(*) FROM trades WHERE close_time<? GROUP BY state', (cutoff,)))
    outcomes = {}
    for row in rows:
        if row['settlement_json']:
            outcomes[row['ticker']] = json.loads(row['settlement_json'])
    for ticker in sorted({r['ticker'] for r in rows}-outcomes.keys()):
        market = public_market(ticker)
        if market.get('result') in ('yes', 'no') and market.get('status') in ('settled', 'finalized'):
            outcomes[ticker] = market
    first = min(r['created_at'] for r in rows)
    last = max(r['created_at'] for r in rows)
    bars = minute_history(int(first)//60*60-21*60, int(last)//60*60, output/'recent-minute-candles.json')
    times = np.array([b['close_ts'] for b in bars])
    cases, excluded = [], Counter()
    for r in rows:
        market = outcomes.get(r['ticker'])
        if market is None:
            excluded['unresolved_official_result'] += 1
            continue
        saved = json.loads(r['snapshot_json'])
        at = r['created_at']
        i = int(np.searchsorted(times, int(at)//60*60, side='right'))
        try:
            inputs = features(bars[max(0, i-21):i], at, saved['model_call']['spot'], r['strike'], r['close_time'])
        except ValueError as exc:
            excluded[str(exc)] += 1
            continue
        cases.append(dict(ticker=r['ticker'], at=at, close_time=r['close_time'], side=r['side'],
                          source_id=r['source_id'], actual_yes=int(market['result']=='yes'), inputs=inputs,
                          quote=json.loads(r['entry_quote_json'] or '{}'), intent_at=r['intent_at'],
                          attempted_at=r['attempted_at'], settlement_at=r['settlement_at'] or r['close_time']+60,
                          strike=r['strike']))
    return cases, dict(excluded), source_coverage


def admission(price, side, probability_yes):
    """Require positive expected dollars at an ask one cent worse, within 85c."""
    stressed = price+100
    qty = quantity_for_budget(stressed)
    if stressed > 8500 or qty < 1:
        return False
    called = probability_yes if side == 'UP' else 1-probability_yes
    return called*qty*UNITS > stressed*qty+fee(stressed, qty)


def replay(cases, models, stress=0):
    markets = sorted({r['ticker'] for r in cases}, key=lambda t: min(r['close_time'] for r in cases if r['ticker']==t))
    decisions, totals, per_market = [], {}, {}
    for arm in ('one_entry', 'settlement', 'candles'):
        taken, pending, cash, profits = set(), [], 300*UNITS, dict.fromkeys(markets, 0.)
        costs, wins, fees = [], 0, 0
        for row in cases:
            still_pending = []
            for settled_at, payout in pending:
                if settled_at <= row['attempted_at']:
                    cash += payout
                else:
                    still_pending.append((settled_at, payout))
            pending = still_pending
            reason, fill = 'market_already_filled', None
            quote = dict(row['quote'])
            if row['ticker'] not in taken:
                side = 'yes' if row['side']=='UP' else 'no'
                if quote.get(side+'_ask') is not None:
                    quote[side+'_ask'] = round(quote[side+'_ask']+stress, 4)
                fill, reason = entry_quote(quote, row, row['attempted_at'])
            prob = probability(models['candles' if arm=='candles' else 'settlement'], row['inputs']['values'])
            cost = 0
            if fill is not None and reason is None:
                qty, price = fill['quantity'], fill['price']
                if arm != 'one_entry' and not admission(price, row['side'], prob):
                    reason = 'nonpositive_stressed_edge'
                cost = qty*price+fee(price, qty)
                if reason is None and cost > cash:
                    reason = 'insufficient_virtual_cash'
                if reason is None:
                    taken.add(row['ticker'])
                    won = (row['side']=='UP') == bool(row['actual_yes'])
                    payout = qty*UNITS if won else 0
                    pending.append((row['settlement_at'], payout))
                    cash -= cost
                    costs.append(cost/UNITS)
                    wins += won
                    fees += fee(price, qty)
                    profits[row['ticker']] = (payout-cost)/UNITS
            decisions.append(dict(arm=arm, stress=stress, ticker=row['ticker'], at=row['at'],
                                  side=row['side'], probability_yes=prob,
                                  reason=reason or 'filled', cost=cost/UNITS if reason is None else 0,
                                  actual_yes=row['actual_yes']))
        curve = np.cumsum(list(profits.values()))
        peak = np.maximum.accumulate(np.r_[0., curve])[1:]
        totals[arm] = dict(markets_seen=len(markets), entries=len(costs), wins=int(wins), losses=len(costs)-int(wins),
                           fill_rate=len(costs)/len(markets), deployed=sum(costs), net=sum(profits.values()),
                           roi=sum(profits.values())/sum(costs) if costs else None,
                           fees=fees/UNITS, worst_market=min(profits.values()),
                           max_drawdown=float(np.max(peak-curve)),
                           skip_reasons=dict(Counter(r['reason'] for r in decisions if r['arm']==arm and r['reason']!='filled')))
        per_market[arm] = list(profits.values())
    delta = np.array(per_market['candles'])-per_market['settlement']
    rng = np.random.default_rng(20261216)
    block = 5
    samples = []
    for _ in range(2000):
        starts = rng.integers(0, len(delta), size=(len(delta)+block-1)//block)
        indices = np.concatenate([(np.arange(block)+s)%len(delta) for s in starts])[:len(delta)]
        samples.append(float(delta[indices].mean()))
    interval = np.quantile(samples, [.025, .975]).tolist()
    return dict(arms=totals, candle_minus_settlement_mean_per_market=float(delta.mean()),
                paired_block_bootstrap_95=interval, per_market_pnl=per_market), decisions


def run(root, state, output):
    output.mkdir(parents=True, exist_ok=True)
    cases, excluded = archive_cases(root)
    tickers = list(dict.fromkeys(r['ticker'] for r in cases))
    a, b = int(len(tickers)*.6), int(len(tickers)*.8)
    groups = [set(tickers[:a]), set(tickers[a:b]), set(tickers[b:])]
    train, calibration, test = [[r for r in cases if r['ticker'] in group] for group in groups]
    # Purge every training label that could mature after the next split starts.
    train = [r for r in train if r['close_time'] < min(x['at'] for x in calibration)]
    calibration = [r for r in calibration if r['close_time'] < min(x['at'] for x in test)]
    manifest = dict(schema=SCHEMA, created_at=time.time(), split='60/20/20 chronological markets, boundary labels purged',
                    features=BASE+CANDLES, regularization_C=1., calibration_C=.1, slippage_gate_dollars=.01,
                    training_tickers=sorted({r['ticker'] for r in train}),
                    calibration_tickers=sorted({r['ticker'] for r in calibration}), test_tickers=sorted(groups[2]),
                    training_max_label_close=max(r['close_time'] for r in train),
                    calibration_first_decision=min(r['at'] for r in calibration),
                    calibration_max_label_close=max(r['close_time'] for r in calibration),
                    test_first_decision=min(r['at'] for r in test),
                    book_features='Excluded from model because the training archive lacks uniform Kalshi books; midpoint is a separate recent benchmark',
                    reuse='Historical periods were reviewed before this experiment; this is reused research, not fresh validation')
    write_text(output/'split-manifest.json', json.dumps(manifest, indent=2))
    models = fit_models(train, calibration)
    bundle = dict(schema=SCHEMA, models=models, manifest=manifest)
    bundle['id'] = hashlib.sha256(json.dumps(bundle, sort_keys=True).encode()).hexdigest()[:16]
    write_text(output/'model.json', json.dumps(bundle, indent=2))
    recent, recent_excluded, source_coverage = recent_cases(root, state, output)
    result, decisions = replay(recent, models)
    stress, stressed_decisions = replay(recent, models, .01)
    write_csv(output/'decisions.csv', decisions+stressed_decisions)
    predictions = []
    for cohort, rows in [('archive_test', test), ('recent', recent)]:
        for r in rows:
            predictions.append(dict(cohort=cohort, ticker=r['ticker'], at=r['at'], side=r['side'], actual_yes=r['actual_yes'],
                                    **{k:probability(m, r['inputs']['values']) for k, m in models.items()}))
    write_csv(output/'predictions.csv', predictions)
    write_text(output/'frozen-replay-inputs.json', json.dumps(recent, allow_nan=False))
    write_csv(output/'archive-features.csv', [dict(ticker=r['ticker'], at=r['at'], close_time=r['close_time'],
              actual_yes=r['actual_yes'], **dict(zip(BASE+CANDLES,r['inputs']['values']))) for r in cases])
    quote_first = {}
    for r in recent:
        q = r['quote']
        if 0 <= q.get('yes_bid', -1) <= q.get('yes_ask', -1) <= 1:
            quote_first.setdefault(r['ticker'], ((q['yes_bid']+q['yes_ask'])/2, r['actual_yes']))
    report = dict(model_id=bundle['id'], created_at=time.time(), archive_excluded=excluded,
                  archive_markets=len(tickers), training_markets=len(manifest['training_tickers']),
                  calibration_markets=len(manifest['calibration_tickers']),
                  archive_test=prediction_metrics(test, models), recent_prediction=prediction_metrics(recent, models),
                  recent_midpoint_brier=float(np.mean([(p-y)**2 for p, y in quote_first.values()])),
                  recent_quote_markets=len(quote_first), recent_cases=len(recent), recent_excluded=recent_excluded,
                  source_ledger_states=source_coverage,
                  recent_period=[min(r['at'] for r in recent), max(r['at'] for r in recent)],
                  replay=result, stress_replay=stress,
                  limitations=['Recent candles were retrieved after the event; original receipt times and revisions are unavailable.',
                               'Older calls are held-out predictions from the prior model but the combo and candle ideas were selected after reviewing this period.',
                               'Replay covers recorded entry-attempt quotes; missing quotes are excluded and reported by source-ledger coverage.',
                               'One-entry control is paired to the same complete candle inputs; later eligible calls may be accepted after a model rejects an earlier call.',
                               'Training has no uniform order book archive. Models use price, volatility, time and candles; the contemporaneous midpoint is reported separately.',
                               'One cent stress is a price sensitivity. The saved top-level depth cannot establish depth at all later prices.'])
    bands = {}
    first_recent = {}
    for r in recent:
        first_recent.setdefault(r['ticker'], r)
    for dimension in ('entry_price', 'time_remaining'):
        groups = {}
        for r in first_recent.values():
            q = r['quote']
            side = 'yes' if r['side']=='UP' else 'no'
            value = q.get(side+'_ask') if dimension=='entry_price' else (r['close_time']-r['at'])/60
            if value is None:
                continue
            band = ('<=50c' if value <= .5 else '50-70c' if value <= .7 else '>70c') if dimension=='entry_price' else ('1-5m' if value <= 5 else '5-10m' if value <= 10 else '10-15m')
            groups.setdefault(band, []).append(r)
        bands[dimension] = {band:dict(markets=len(rows), observed_called_win_rate=float(np.mean([
            (r['side']=='UP')==bool(r['actual_yes']) for r in rows])),
            mean_called_probability={arm:float(np.mean([probability(m,r['inputs']['values']) if r['side']=='UP'
                else 1-probability(m,r['inputs']['values']) for r in rows])) for arm,m in models.items()})
            for band,rows in groups.items()}
    report['calibration_bands_first_call_per_market'] = bands
    report['candle_value_established'] = bool(result['arms']['candles']['net'] > 0 and
        stress['arms']['candles']['net'] > 0 and result['paired_block_bootstrap_95'][0] > 0)
    write_text(output/'report.json', json.dumps(report, indent=2, allow_nan=False))
    write_text(output/'report.html', '<!doctype html><meta charset="utf-8"><title>Settlement candle backtest</title>'
               '<style>body{font:15px system-ui;max-width:1100px;margin:30px auto}pre{white-space:pre-wrap}</style>'
               '<h1>Settlement candle backtest</h1><pre>'+html.escape(json.dumps(report, indent=2))+'</pre>')
    print(json.dumps(dict(model_id=bundle['id'], archive_test=report['archive_test'],
        recent_replay=result['arms'], stressed_replay=stress['arms'],
        candle_value_established=report['candle_value_established']), indent=2))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    run(args.source_root, args.state_dir, args.output)
