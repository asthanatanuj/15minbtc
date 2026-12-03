"""Timestamped follow-up loss audits and retrospective, loss-focused research.

This command never publishes weights or changes the paper ledger.
"""

import argparse
import csv
from dataclasses import asdict
from datetime import datetime
import html
import json
from pathlib import Path
import shutil
import time

import numpy as np

from .context import AUX_NAMES, ObservableContext
from .data import PublicClient, market_window
from .features import Dataset, FEATURE_NAMES, LOOKBACK_SECONDS
from .lead_features import lead_features
from .lead_learning import LeadPredictor, fast_probabilities
from .loss_analysis import chart, load_dataset, local, read_db
from .loss_patterns import make_focus, pattern_values, similarities
from .model import chronological_split, train, write_json
from .estimators import fit_calibrated, probabilities


def exclude_reviewed_period(dataset, since):
    """Exclude reviewed labels and a full feature-context purge from research."""
    keep = np.flatnonzero(dataset.ends < since - LOOKBACK_SECONDS)
    return Dataset(dataset.X[keep], dataset.y[keep], dataset.cutoffs[keep], dataset.ends[keep],
                   [dataset.tickers[i] for i in keep], dataset.skipped, 0)


def forecast_at(paper, ticker, at):
    for row in paper.execute('SELECT details FROM minute_forecasts WHERE ticker=? AND cutoff<=? '
                             'ORDER BY cutoff DESC', (ticker, at)):
        forecast = json.loads(row[0])
        if forecast['forecast_created_at'] <= at < min(forecast['forecast_cutoff'] + 60, forecast['close_time']):
            return forecast
    raise ValueError('No causal, current saved entry forecast for ' + ticker)


def audit(root, output, since, until, fetch_charts=False):
    if not since < until <= time.time():
        raise ValueError('Use an explicit past review period')
    if (output / 'audit.json').exists():
        raise ValueError('Preserve frozen audits; choose a new output directory')
    output.mkdir(parents=True, exist_ok=True)
    paper, feedback, history = (read_db(root / 'data' / (name + '.sqlite3'))
                                for name in ('paper', 'feedback', 'history'))
    context = ObservableContext(root / 'data/research.sqlite3')
    try:
        orders = [dict(r) for r in paper.execute("SELECT * FROM paper_orders WHERE opened_at>=? AND opened_at<? "
                  "AND settled_at<=? AND status='settled' ORDER BY opened_at", (since, until, until))]
        losses, replays = [], []
        for order in orders:
            at, ticker = order['opened_at'], order['ticker']
            forecast = forecast_at(paper, ticker, at)
            outcome = feedback.execute('SELECT * FROM outcomes WHERE ticker=? AND confirmed_at<=?', (ticker, until)).fetchone()
            if outcome is None:
                raise ValueError('Missing verified outcome: ' + ticker)
            market = json.loads(outcome['raw'])
            start, end, strike = market_window(market)
            if (end != order['close_time'] or market.get('result') != order['outcome']
                    or int(order['outcome'] == 'yes') != outcome['actual_yes']):
                raise ValueError('Conflicting settlement evidence: ' + ticker)
            x = dict(zip(FEATURE_NAMES, forecast['feature_snapshot']))
            current = context.snapshot(at, strike, forecast['p_yes'], (end-at)/60, int(x['regime_code']), price_only=True)
            a = dict(zip(AUX_NAMES, current['values']))
            sign = 1 if order['side'] == 'yes' else -1
            replay = {'ticker': ticker, 'pnl': (order['payout']-order['cost'])/10000,
                      'entry_pacific': local(at), 'forecast_age_seconds': at-forecast['forecast_created_at'],
                      'input_candle_cushion_bps': sign*x['distance_to_target_bps'],
                      'live_cushion_bps': sign*a['micro_distance_bps'] if a['micro_available'] else None,
                      'recorded_guard': json.loads(paper.execute('SELECT details FROM paper_decisions WHERE ticker=?',
                                                               (ticker,)).fetchone()[0]).get('entry_price_guard')}
            replays.append(replay)
            if replay['pnl'] >= 0:
                continue
            candles = [dict(r) for r in history.execute('SELECT * FROM candles WHERE time>=? AND time<? ORDER BY time',
                                                         (start, end))]
            if fetch_charts and len(candles) != 15:
                candles = [asdict(c) for c in PublicClient().candles(start, end)]
            loss = {**replay, 'order': order, 'forecast': forecast, 'entry_context': current,
                    'strike': strike, 'official_settlement_index_average': float(market['expiration_value']),
                    'official_outcome': market['result'], 'outcome_confirmed_at': outcome['confirmed_at'],
                    'official_market': market, 'candles': candles,
                    'entry_micro': {k: a[k] for k in AUX_NAMES[:20]},
                    'observed_sequence': 'Price moved against the entry side within the minute, then crossed the target before settlement. '
                                         'This does not identify a news cause or prove the loss was predictable.'}
            features, mode = lead_features(forecast, current, at)
            challenger = LeadPredictor(root / 'artifacts/lead').load('challenger', until)
            if challenger:
                loss['existing_fast_diagnostic'] = {
                    'model_id': challenger['model_id'],
                    'raw_residual_p_yes': float(fast_probabilities(challenger, features)[0]),
                    'policy_p_yes': LeadPredictor(root / 'artifacts/lead').predict(challenger, features, mode, forecast['p_yes']),
                    'note': 'Retrospective diagnostic. The original early-only policy preserves incumbent >=80% confidence, even after deterioration.'}
            losses.append(loss)
        if not losses:
            raise ValueError('No verified financial losses in this review period')
        dataset = exclude_reviewed_period(load_dataset(root), since)
        seeds = [loss['forecast']['feature_snapshot'] for loss in losses]
        focus = make_focus(dataset.X, seeds, {'created_at': time.time(), 'review_since': since, 'review_until': until,
                           'seed_tickers': [loss['ticker'] for loss in losses],
                           'purpose': 'Research target-cushion erosion and reversals; emphasize successful and failed analogues equally'})
        patterns = pattern_values(dataset.X)
        rows = []
        for loss, anchor in zip(losses, focus['anchors']):
            minutes = loss['forecast']['decision_seconds_before_close']//60
            candidates = np.flatnonzero(dataset.X[:, -1] == minutes)
            distance = np.mean(((patterns[candidates]-anchor)/np.asarray(focus['scale']))**2, axis=1)
            nearest = candidates[np.argsort(distance, kind='stable')[:200]]
            wins = (dataset.X[nearest, 0] >= 0) == dataset.y[nearest]
            loss['historical_analogues'] = {'contracts': len(nearest), 'same_side_wins': int(wins.sum()),
                'same_side_accuracy': float(wins.mean()), 'reversals': int((~wins).sum()),
                'note': 'Same-horizon completed-minute patterns only; historical five-second order books unavailable. '
                        'These matches cannot establish the best intraminute entry or historical profit.'}
            for i in nearest:
                rows.append({'loss_ticker': loss['ticker'], 'historical_ticker': dataset.tickers[i],
                    'decision_pacific': local(int(dataset.cutoffs[i])), 'minutes_remaining': minutes,
                    'current_side': 'yes' if dataset.X[i, 0] >= 0 else 'no',
                    'correct_direction_ex_post': 'yes' if dataset.y[i] else 'no',
                    'similarity': float(similarities(focus, dataset.X[i:i+1])[0])})
        with (output / 'historical_analogues.csv').open('w', newline='', encoding='utf-8') as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
        report = {'since': since, 'as_of': until, 'settled_trades': len(orders), 'loss_count': len(losses),
                  'net_pnl': sum(r['pnl'] for r in replays), 'gross_losses': sum(r['pnl'] for r in losses),
                  'losses': losses, 'all_entry_rechecks': replays,
                  'research_contracts': len(set(dataset.tickers)),
                  'limitations': ['Loss-selected hypotheses and reused historical dates are retrospective.',
                                  'The reviewed period plus a 27-hour purge is excluded from model fitting, calibration and testing.',
                                  'The actual BRTI feed was unavailable; official final BRTI values verify labels only.',
                                  'An 80% estimate permits losses. Avoiding these two known cases is not evidence of improved future accuracy.']}
        write_json(output / 'audit.json', report); write_json(output / 'proposed_focus.json', focus)
        shutil.copy2(root / 'artifacts/minute_model.json', output / 'incumbent_minute_model.json')
        shutil.copy2(root / 'config.json', output / 'config_snapshot.json')
        import sqlite3
        destination = sqlite3.connect(output / 'paper_snapshot.sqlite3')
        try:
            paper.backup(destination)
        finally:
            destination.close()
        render(report, output)
        return report, focus, dataset
    finally:
        paper.close(); feedback.close(); history.close(); context.close()


def score(dataset, indices, p):
    y = dataset.y[indices]
    selected, seen = [], set()
    for j, i in enumerate(indices):
        if max(p[j], 1-p[j]) >= .8 and dataset.tickers[i] not in seen:
            selected.append(j); seen.add(dataset.tickers[i])
    return {'brier_score': float(np.mean((p-y)**2)), 'accuracy': float(np.mean((p >= .5) == y)),
            'contracts': len(set(dataset.tickers[i] for i in indices)), 'first_80_signals': len(selected),
            'first_80_accuracy': float(np.mean((p[selected] >= .5) == y[selected])) if selected else None}


def retrain(root, output):
    report = json.loads((output / 'audit.json').read_text())
    focus = json.loads((output / 'proposed_focus.json').read_text())
    dataset = exclude_reviewed_period(load_dataset(root), report['since'])
    model = train(dataset, output / 'research', .8, pattern_focus=focus)
    tr, ca, te = chronological_split(dataset)
    plan = json.loads((output / 'research/training_plan.json').read_text())
    spec = next(s for s in plan['candidates'] if s['name'] == 'recent_weighted_regime_depth2')
    base = model if model['algorithm'] == spec['name'] else fit_calibrated(spec, dataset, tr, ca)
    p, bp = probabilities(model, dataset.X[te]), probabilities(base, dataset.X[te])
    focused = similarities(focus, dataset.X[te]) >= .5
    candidate, baseline = score(dataset, te, p), score(dataset, te, bp)
    result = {'selected': model['algorithm'], 'candidate': candidate, 'baseline': baseline,
              'focused_forecasts': int(focused.sum()),
              'focused_candidate_brier': float(np.mean((p[focused]-dataset.y[te][focused])**2)) if focused.any() else None,
              'focused_baseline_brier': float(np.mean((bp[focused]-dataset.y[te][focused])**2)) if focused.any() else None,
              'published': False, 'independent_validation': False,
              'decision': 'Research only. Loss-selected hypotheses require new prospective evidence; this command cannot publish weights.',
              'reviewed_losses_excluded_from_all_partitions': True}
    for loss in report['losses']:
        loss['retrospective_retrained_p_yes'] = float(probabilities(model, loss['forecast']['feature_snapshot'])[0])
    write_json(output / 'comparison.json', result); write_json(output / 'audit.json', report); render(report, output)
    return result


def render(report, output):
    esc = html.escape
    body = ['<!doctype html><html><meta charset="utf-8"><title>BTC15 follow-up loss review</title>',
            '<style>body{font:16px system-ui;background:#0b131d;color:#eef5ff;max-width:1080px;margin:40px auto;padding:20px}'
            'section{border-top:1px solid #3a4b61;margin-top:28px;padding-top:16px}p{line-height:1.6}svg{width:100%}'
            'pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}</style>',
            '<h1>Follow-up loss review</h1>',
            f'<p>{local(report["since"])} through {local(report["as_of"])}. '
            f'{report["settled_trades"]} settled trades, {report["loss_count"]} losses; '
            f'net ${report["net_pnl"]:.2f}, losing costs ${-report["gross_losses"]:.2f}.</p>',
            '<p>Review covers every settled trade in this frozen interval. Existing trading weights and thresholds are preserved by this research command.</p>']
    for loss in report['losses']:
        o, g = loss['order'], loss['recorded_guard'] or {}
        body += [f'<section><h2>{esc(loss["ticker"])}</h2><p>{loss["entry_pacific"]}: '
                 f'{o["side"].upper()} × {o["quantity"]} at {o["confidence"]:.2%} estimated probability; '
                 f'${o["cost"]/10000:.2f} cost. Official outcome {loss["official_outcome"].upper()}, '
                 f'BRTI {loss["official_settlement_index_average"]:,.2f} versus target {loss["strike"]:,.2f}.</p>']
        if loss['candles']:
            body.append(chart(loss['candles'], loss['strike'], o['opened_at'], o['side']))
        body += [f'<p>Forecast age at entry: {loss["forecast_age_seconds"]:.1f}s. '
                 f'The completed-minute input had {loss["input_candle_cushion_bps"]:.2f} bps cushion. '
                 f'The guard compared the later forecast-time live cushion {g.get("initial_cushion_bps",0):.2f} '
                 f'with {g.get("current_cushion_bps",0):.2f} bps at entry. It allowed this entry.</p>',
                 '<p>'+esc(loss['observed_sequence'])+'</p>',
                 '<p>Historical matches: '+esc(json.dumps(loss['historical_analogues']))+'</p>',
                 '<pre>'+esc(json.dumps({'entry_micro': loss['entry_micro'],
                      'fast_diagnostic': loss.get('existing_fast_diagnostic'),
                      'retrospective_retrained_p_yes': loss.get('retrospective_retrained_p_yes')}, indent=2))+'</pre></section>']
    comparison = output / 'comparison.json'
    if comparison.exists():
        body.append('<section><h2>Retraining</h2><pre>'+esc(comparison.read_text())+'</pre></section>')
    body.append('<section><h2>Limits</h2><p>'+esc(' '.join(report['limitations']))+'</p></section></html>')
    (output / 'review.html').write_text(''.join(body), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument('--since', help='Timezone-qualified ISO timestamp')
    parser.add_argument('--until', help='Timezone-qualified ISO timestamp; default now')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--fetch-charts', action='store_true')
    parser.add_argument('--train', action='store_true')
    args = parser.parse_args()
    def parse(text):
        value = datetime.fromisoformat(text)
        if value.tzinfo is None: raise ValueError('An explicit timezone is required')
        return value.timestamp()
    if not (args.output / 'audit.json').exists():
        if not args.since: parser.error('--since is required for a new audit')
        review, _, _ = audit(args.root, args.output, parse(args.since), parse(args.until) if args.until else time.time(), args.fetch_charts)
        print(json.dumps({k: review[k] for k in ('settled_trades','loss_count','net_pnl','gross_losses')}), flush=True)
    if args.train:
        print(json.dumps(retrain(args.root, args.output), indent=2), flush=True)


if __name__ == '__main__':
    main()
