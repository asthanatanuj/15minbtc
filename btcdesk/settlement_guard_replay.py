"""Replay a settlement-aware entry rule against the frozen trend trader."""
import argparse
from bisect import bisect_left
from contextlib import closing
from functools import partial
import json
import math
from pathlib import Path
import time

import numpy as np

from .bucko_tracker import write_text
from .candle_backtest import readonly, write_csv
from .combo_paper import UNITS, executable, fee, units
from .combo_settlement import quantity_for_budget, settlement_matches
from .trend_backtest import simulate, training_cases
from .trend_model import load_bundle, probabilities


def time_scale(inputs):
    # Diffusive variance of the final minute's mean for calls before that minute.
    minutes_left = (inputs['close_time'] - inputs['at']) / 60
    if not 1 <= minutes_left <= 15:
        raise ValueError('Unsupported time to settlement')
    return inputs['volatility_bps'] * math.sqrt(minutes_left - 2 / 3)


def reference_observations(root, bundle):
    archive, _ = training_cases(root)
    first = {}
    for row in sorted(archive, key=lambda r: r['at']):
        first.setdefault(row['ticker'], row)
    with np.load(root/'artifacts/scalp_runs/20261214-exit-coverage-v2/coinbase_5s.npz') as bars:
        times = bars['known_at']
        closes = bars['bars'][:, list(bars['columns']).index('close')]
    samples = []
    with closing(readonly(root/'data/history.sqlite3')) as db:
        for ticker, row in first.items():
            close = row['close_time']
            ix = int(np.searchsorted(times, close, side='right'))
            window = slice(max(0, ix-12), ix)
            if not np.array_equal(times[window], close + np.arange(-55, 1, 5)):
                continue
            prices = closes[window]
            if not np.all(np.isfinite(prices) & (prices > 0)):
                continue
            raw = db.execute('SELECT raw FROM markets WHERE ticker=?', (ticker,)).fetchone()
            market = json.loads(raw['raw'])
            inputs = row['trend_inputs']
            if not settlement_matches(market, dict(row, strike=inputs['strike'])):
                continue
            if market.get('strike_type') != 'greater_or_equal' or not market.get('expiration_value'):
                continue
            official = float(market['expiration_value'])
            if not math.isfinite(official) or official <= 0 or (official >= inputs['strike']) != bool(row['actual_yes']):
                continue
            proxy = float(np.mean(prices))
            samples.append(dict(ticker=ticker, at=row['at'], close=close,
                                basis_bps=abs(math.log(official/proxy))*10000,
                                abs_move=abs(math.log(proxy/inputs['spot']))*10000/time_scale(inputs)))
    groups = {}
    for name, tickers in bundle['split'].items():
        selected = set(tickers)
        groups[name] = [s for s in samples if s['ticker'] in selected]
    if max(s['close'] for s in groups['training']) >= min(s['at'] for s in groups['calibration']+groups['test']):
        raise ValueError('Overlapping reference and evaluation markets')
    return groups


def guarded_entry(bundle, arm, inputs, side, price, *, basis_bps, moves):
    if side not in ('UP', 'DOWN') or arm != 'trend':
        raise ValueError('Unsupported side or account')
    sign = 1 if side == 'UP' else -1
    if any(sign*inputs['returns_bps'][h] <= 0 for h in ('3m', '60m')):
        return 'trend_disagreement'
    gap = sign*math.log(inputs['spot']/inputs['strike'])*10000 - basis_bps
    if gap <= 0:
        return 'inside_settlement_uncertainty'
    # Symmetrize historical terminal moves about zero. Count strictly smaller
    # absolute moves; a tie at the adverse boundary contributes no extra wins.
    move_probability = .5 + .5*bisect_left(moves, gap/time_scale(inputs))/(len(moves)+1)
    estimates = probabilities(bundle['model'], inputs['values'])
    called = [p if side == 'UP' else 1-p for p in estimates.values()]
    cautious = min(move_probability, *called)
    worst = price + 200  # two cents in ledger units
    if worst > 8500:
        return 'stressed_price_above_cap'
    qty = quantity_for_budget(worst)
    if qty < 1 or cautious*qty*UNITS <= worst*qty + fee(worst, qty):
        return 'insufficient_edge_after_fees_and_stress'
    return None


def paired_interval(delta):
    # Consecutive 15-minute contracts may have dependent outcomes.
    n = len(delta)
    rng = np.random.default_rng(20261217)
    starts = rng.integers(0, n, size=(5000, (n+4)//5))
    indices = ((starts[..., None]+np.arange(5)) % n).reshape(5000, -1)[:, :n]
    return np.quantile(delta[indices].mean(axis=1), [.025,.975]).tolist()


def reversal_check(bundle, position, observation, quantity, basis, cents, *, estimates=None):
    inputs = observation['trend_inputs']
    sign = 1 if position['side'] == 'UP' else -1
    if (sign*math.log(inputs['spot']/position['strike'])*10000 >= -basis
            or sign*inputs['returns_bps']['3m'] >= 0):
        return 'hold', None
    quote = observation['quote']
    now = observation['attempted_at']
    if now < observation['intent_at']+1 or now-observation['at'] > 10:
        return 'unavailable', None
    bid, _ = executable(quote, position, now, buy=False, after=observation['intent_at'])
    prefix = 'yes' if sign == 1 else 'no'
    if bid is None or quote[prefix+'_bid_size'] < quantity:
        return 'unavailable', None
    stressed = bid-cents*100
    if stressed <= 0:
        return 'unavailable', None
    proceeds = stressed*quantity-fee(stressed, quantity)
    if estimates is None:
        estimates = probabilities(bundle['model'], inputs['values']).values()
    hold = max(p if sign == 1 else 1-p for p in estimates)
    if proceeds <= hold*quantity*UNITS:
        return 'hold_for_price', None
    return 'sell', proceeds


def exit_comparison(rows, fills, bundle, basis, cents, *, actual_buys=False, predictions=None):
    # Matched-entry counterfactual. No recycling exit cash or switching sides.
    by_source = {r['source_id']:r for r in rows}
    by_market = {}
    for row in sorted(rows, key=lambda r:r['attempted_at']):
        by_market.setdefault(row['ticker'], []).append(row)
    covered = signals = exits = 0
    change = 0
    per_market = dict.fromkeys((r['ticker'] for r in sorted(rows, key=lambda r:r['close_time'])), 0.)
    delta = per_market.copy()
    trimmed_losses = sold_winners = 0
    audit = []
    for trade in fills:
        entry = by_source[trade['source_id']]
        per_market[entry['ticker']] = trade['pnl']
        side = 'yes' if entry['side']=='UP' else 'no'
        price = units(entry['quote'][side+'_ask']) + (0 if actual_buys else cents*100)
        qty = quantity_for_budget(price)
        if qty*price+fee(price,qty) != units(trade['cost']):
            raise ValueError('Entry ledger parity failure')
        later = [r for r in by_market[entry['ticker']] if r['at'] > entry['attempted_at']]
        covered += bool(later)
        saw_reversal = False
        for obs in later:
            estimates = None if predictions is None else [predictions[obs['source_id']]]
            decision, proceeds = reversal_check(bundle, entry, obs, qty, basis, cents, estimates=estimates)
            saw_reversal |= decision != 'hold'
            audit.append(dict(ticker=entry['ticker'], entry=entry['source_id'], later=obs['source_id'],
                              decision=decision, net_sale_proceeds=None if proceeds is None else proceeds/UNITS))
            if decision == 'sell':
                exits += 1
                won = (entry['side']=='UP') == bool(entry['actual_yes'])
                difference = proceeds - (qty*UNITS if won else 0)
                change += difference
                delta[entry['ticker']] = difference/UNITS
                per_market[entry['ticker']] += difference/UNITS
                trimmed_losses += int(not won)
                sold_winners += int(won)
                break
        signals += saw_reversal
    curve = np.array(list(per_market.values()))
    return dict(entries_with_later_call=covered, entries_with_reversal=signals, exits=exits,
                sold_eventual_losers=trimmed_losses, sold_eventual_winners=sold_winners,
                chronological_halves_net=[float(part.sum()) for part in np.array_split(curve,2)],
                incremental_95_per_market=paired_interval(np.array(list(delta.values()))) if delta else None,
                difference_from_hold=change/UNITS, net=sum(t['pnl'] for t in fills)+change/UNITS),audit


def run(root, inputs_path, output):
    backtest = root/'data/reports/trend-settlement/backtest'
    bundle = load_bundle(backtest/'model.json')
    stored = json.loads(inputs_path.read_text())
    rows = stored['cases']
    groups = reference_observations(root, bundle)
    train = groups['training']
    if len(train) < 50 or not rows or max(s['close'] for s in train) >= min(r['at'] for r in rows):
        raise ValueError('Need sufficient earlier reference markets and later recorded quotes')
    basis = float(np.quantile([s['basis_bps'] for s in train], .9, method='higher'))
    moves = sorted(s['abs_move'] for s in train)
    policy = partial(guarded_entry, basis_bps=basis, moves=moves)
    report = dict(model=bundle['id'], coverage=stored['coverage'], basis_p90_bps=basis,
                  reference_quality={k:dict(usable=len(v), selected=len(bundle['split'][k]),
                        within_training_basis=sum(s['basis_bps'] <= basis for s in v))
                        for k,v in groups.items()}, scenarios={})
    decisions = []
    exit_audit = []
    for cents in (0, 1, 2):
        arms = {}
        curves = {}
        for name, options in [('existing', {}), ('candidate', dict(trend_rule=policy))]:
            result, audit = simulate(rows, bundle, cents/100, **options)
            arm = result['arms']['trend']
            curves[name] = np.array(arm['per_market_pnl'])
            arms[name] = {k:v for k,v in arm.items() if k != 'per_market_pnl'}
            trades = [t for t in audit if t['arm']=='trend']
            fills = [t for t in trades if t['reason']=='filled']
            arms[name]['reversal_exit'], checks = exit_comparison(rows, fills, bundle, basis, cents)
            exit_audit.extend(dict(arm=name, cents=cents, **check) for check in checks)
            arms[name]['best_trade'] = max((t['pnl'] for t in fills), default=None)
            arms[name]['chronological_halves_net'] = [float(c.sum()) for c in np.array_split(curves[name], 2)]
            decisions.extend(dict(t, arm=name) for t in trades)
        arms['candidate_minus_existing_95_per_market'] = paired_interval(curves['candidate']-curves['existing'])
        arms['candidate_95_per_market'] = paired_interval(curves['candidate'])
        report['scenarios'][cents] = arms
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output/'decisions.csv', decisions)
    write_csv(output/'reversal-checks.csv', exit_audit)
    write_text(output/'report.json', json.dumps(report, indent=2, allow_nan=False))
    return report


def forward(root, state_db, output):
    """Score later paper entries using frozen predictions, observed bids and official outcomes."""
    bundle = load_bundle(root/'data/reports/trend-settlement/backtest/model.json')
    registration = output/'forward-plan.json'
    if not registration.exists():
        report = json.loads((output/'report.json').read_text())
        if report['model'] != bundle['id']:
            raise ValueError('Replay model differs from the paper model')
        plan = dict(version=1, since=time.time(), model=bundle['id'], basis_bps=report['basis_p90_bps'],
                    entry='Actual rebuilt trend paper fills in markets opening after registration',
                    exit='First later saved call with adverse basis-adjusted gap and adverse 3m return; '
                         'full fresh bid net of fees exceeds both raw and calibrated hold estimates',
                    scoring='Same actual buys, saved bids at face or 1c/2c worse. Score after official result.')
        # Exclusive creation preserves the original cutoff on reruns.
        with registration.open('x') as f:
            json.dump(plan, f, indent=2)
    plan = json.loads(registration.read_text())
    if plan['version'] != 1 or plan['model'] != bundle['id']:
        raise ValueError('Forward plan/model mismatch')
    rows, fills = [], []
    pending = 0
    with closing(readonly(state_db)) as db:
        db.execute('BEGIN')
        run_ids = []
        for run_row in db.execute('SELECT id,plan_json FROM runs'):
            spec = json.loads(run_row['plan_json']).get('trend_experiment', {})
            if spec.get('arm')=='trend' and spec.get('artifact_id')==bundle['id']:
                run_ids.append(run_row['id'])
        if len(run_ids) != 1:
            raise ValueError('Expected one matching rebuilt trend account')
        for saved in db.execute('''SELECT t.*, s.snapshot_json FROM trades t JOIN signals s
            ON t.source_id=s.source_id AND t.run_id=s.run_id WHERE t.run_id=? AND t.close_time-900>=?
            AND t.attempted_at IS NOT NULL ORDER BY t.attempted_at,t.id''',(run_ids[0],plan['since'])):
            obs = json.loads(saved['snapshot_json']).get('trend_study', {})
            inputs = obs.get('inputs')
            if (not inputs or obs['captured_at'] > saved['intent_at'] or inputs['strike'] != saved['strike']
                    or inputs['close_time'] != saved['close_time'] or inputs['at'] != saved['created_at']):
                if saved['entry_at'] is not None:
                    raise ValueError('Funded position lacks matching pre-entry features')
                continue
            row = dict(saved, at=saved['created_at'], trend_inputs=inputs,
                       quote=json.loads(saved['entry_quote_json'] or '{}'))
            if saved['entry_at'] is not None:
                if saved['pnl_units'] is None:
                    pending += 1
                else:
                    official = json.loads(saved['settlement_json'])
                    if not settlement_matches(official, row):
                        raise ValueError('Funded position lacks matching official settlement')
                    row['actual_yes'] = int(official['result']=='yes')
                    fills.append(dict(source_id=row['source_id'], pnl=row['pnl_units']/UNITS,
                                      cost=row['total_cost_units']/UNITS))
            rows.append(row)
    settled = {f['source_id'] for f in fills}
    tickers = {r['ticker'] for r in rows if r['source_id'] in settled}
    eligible = [r for r in rows if r['ticker'] in tickers]
    results = {}
    for cents in (0,1,2):
        results[cents], _ = exit_comparison(eligible, fills, bundle, plan['basis_bps'], cents, actual_buys=True)
    summary = dict(plan=plan, updated_at=time.time(), settled=len(fills), pending=pending,
                   hold_net=sum(f['pnl'] for f in fills), exit_bid_stress_cents=results)
    write_text(output/'forward.json', json.dumps(summary, indent=2))
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, help='Compatible frozen quote replay file')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--forward-db', type=Path, help='Read the running trend-paper ledger and score later exits')
    args = parser.parse_args()
    reports = args.source_root/'data/reports'
    output = args.output or reports/'settlement-guard'
    if args.forward_db:
        result = forward(args.source_root, args.forward_db, output)
    else:
        result = run(args.source_root, args.inputs or reports/'trend-settlement/backtest/frozen-replay-inputs.json', output)
    print(json.dumps(result, indent=2))
