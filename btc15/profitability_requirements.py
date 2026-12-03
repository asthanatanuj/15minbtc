"""Read-only diagnosis of break-even costs, selected-signal error and execution.

No fitting, policy selection, live artifact writes or brokerage calls. Each run
requires a new output directory. Ten-second receipts are not independent labels.
"""
from collections import Counter, defaultdict
from datetime import datetime
from html import escape
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

import numpy as np
from scipy.stats import binom

from .fees import GOLD, SOURCE, sized_order


def economics(rows):
    """Rows represent whole positions; probability and win refer to bought side."""
    if not rows:
        return {"trades": 0, "contracts": 0, "net": 0.0}
    for r in rows:
        if (type(r['quantity']) is not int or r['quantity'] <= 0
                or r['win'] not in (0, 1) or not math.isfinite(r['cost']) or r['cost'] < 0
                or not math.isfinite(r['confidence']) or not 0 <= r['confidence'] <= 1):
            raise ValueError('Invalid settled position')
    qty = sum(r['quantity'] for r in rows)
    cost = sum(r['cost'] for r in rows)
    payout = sum(r['quantity'] * r['win'] for r in rows)
    predicted = sum(r['quantity'] * r['confidence'] for r in rows)
    return dict(trades=len(rows), contracts=qty,
                trade_win_rate=sum(r['win'] for r in rows)/len(rows),
                cost=cost, payout=payout, net=payout-cost,
                contract_weighted_break_even=cost/qty,
                contract_weighted_outcome=payout/qty,
                contract_weighted_forecast=predicted/qty,
                mean_forecast=sum(r['confidence'] for r in rows)/len(rows),
                forecast_expected_net=predicted-cost,
                forecast_minus_realized_payout=predicted-payout,
                return_on_cost=(payout-cost)/cost if cost else None)


def labeled(rows, outcomes, as_of, created_key):
    """Never score an unknown outcome, a later confirmation or a mismatched close."""
    valid = {(o['ticker'], o['close_time']): o['actual_yes'] for o in outcomes
             if o['actual_yes'] in (0, 1) and o['close_time'] <= o['confirmed_at'] <= as_of}
    return [{**r, 'actual_yes': valid[(r['ticker'], r['close_time'])]} for r in rows
            if r[created_key] <= as_of and r[created_key] < r['close_time'] <= as_of
            and (r['ticker'], r['close_time']) in valid]


def first_confident(rows):
    first = {}
    for r in sorted(rows, key=lambda x: x['created_at']):
        if max(r['p_yes'], 1-r['p_yes']) >= .8:
            first.setdefault(r['ticker'], r)
    if not first:
        return {'markets': 0}
    selected = list(first.values())
    wins = sum(int((r['p_yes'] >= .5) == r['actual_yes']) for r in selected)
    n = len(selected)
    # Wilson interval is descriptive: serially dependent markets can invalidate
    # an iid interpretation. It is never a promotion or trading rule.
    z = 1.959963984540054
    rate = wins/n
    center = (rate+z*z/(2*n))/(1+z*z/n)
    half = z*math.sqrt(rate*(1-rate)/n+z*z/(4*n*n))/(1+z*z/n)
    return dict(markets=n, correct=wins, accuracy=rate,
                mean_forecast=sum(max(r['p_yes'], 1-r['p_yes']) for r in selected)/n,
                descriptive_iid_wilson_95=[center-half, center+half])


def quote_gates(rows, cfg):
    """A funnel of recorded signals, not a hypothetical fill/backtest."""
    counts = Counter()
    markets = defaultdict(set)
    delays = []
    for r in rows:
        if not (r['cutoff'] <= r['source_created'] <= r['quote_at'] <= r['received_at']
                <= r['observed'] < r['close_time']):
            raise ValueError('A quote precedes its prediction or follows settlement')
        p = max(r['p_yes'], 1-r['p_yes'])
        side = 'yes' if r['p_yes'] >= .5 else 'no'
        ask, bid = r[side+'_ask'], r[side+'_bid']
        conditions = [True, p >= cfg['confidence_threshold'],
                      0 < bid <= ask < cfg['max_entry_ask'],
                      ask-bid <= cfg['max_spread']+1e-12,
                      p-ask-cfg['fee_per_contract']-cfg['slippage_per_contract']
                      >= cfg['minimum_edge']-1e-12,
                      0 < r['close_time']-r['received_at'] <= 300]
        names = ['paired', 'confidence', 'price_cap', 'spread', 'estimated_value', 'last_five_minutes']
        for i, name in enumerate(names):
            if all(conditions[:i+1]):
                counts[name] += 1
                markets[name].add(r['ticker'])
        delays.append(r['received_at']-r['source_created'])
    return {'stages': {name: {'snapshots': counts[name], 'markets': len(markets[name])}
                       for name in ['paired', 'confidence', 'price_cap', 'spread', 'estimated_value', 'last_five_minutes']},
            'publication_to_quote_receipt_seconds':
                dict(zip(['p10', 'median', 'p90'], np.quantile(delays, [.1, .5, .9]).tolist())) if delays else None}


def read(path, query):
    with sqlite3.connect(f'file:{path.resolve().as_posix()}?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(query)]


def run(root, output):
    as_of = time.time()
    protected = ['config.json', 'artifacts/minute_model.json', 'artifacts/index_queue/model.json',
                 'artifacts/index_queue_trial.json', 'artifacts/profitability_trial.json']
    hashes = {p: hashlib.sha256((root/p).read_bytes()).hexdigest() for p in protected}
    cfg = json.loads((root/'config.json').read_text())
    registry = json.loads((root/'artifacts/index_queue_trial.json').read_text())
    trial = registry['trial_id']
    orders = [r for r in read(root/'data/paper.sqlite3', 'SELECT * FROM paper_orders')
              if r['status'] == 'settled' and r['settled_at'] <= as_of]
    legacy = economics([dict(quantity=r['quantity'], cost=r['cost']/10000,
                             confidence=r['confidence'], win=int(r['side'] == r['outcome'])) for r in orders])
    legacy['net_without_recorded_fees_at_same_entry_prices'] = (
        legacy['payout']-sum(r['entry_price']*r['quantity'] for r in orders))
    legacy['meaning'] = ('Each contract pays $1 or $0. Contract-weighted outcomes account for varying sizes; '
                         'contracts within one position share an outcome and are not independent tests.')
    db = root/'data/index_queue_trials.sqlite3'
    outcomes = read(db, 'SELECT * FROM trial_outcomes')
    emitted = [r for r in read(db, 'SELECT trial,model,ticker,slot,model_id,created_at,cutoff,close_time,p_yes FROM emitted')
               if r['trial'] == trial and r['created_at'] <= as_of]
    paired = [r for r in read(db, 'SELECT * FROM trial_forecasts')
              if r['trial'] == trial and r['observed'] <= as_of]
    entries = [r for r in read(db, 'SELECT * FROM trial_entries')
               if r['trial'] == trial and r['created'] <= as_of]
    attempts = [r for r in read(db, 'SELECT trial,policy,ticker,created,close_time,state,reason FROM attempts')
                if r['trial'] == trial and r['created'] <= as_of]
    issued_known = labeled(emitted, outcomes, as_of, 'created_at')
    paired_known = labeled(paired, outcomes, as_of, 'observed')
    filled_known = labeled([r for r in entries if r['entry_at'] is not None], outcomes, as_of, 'entry_at')
    new = {}
    for name in ['baseline', 'gaussian_index', 'index_queue']:
        new[name] = {'first_80': first_confident([r for r in issued_known if r['model'] == name]),
                     'quote_funnel': quote_gates([r for r in paired_known if r['model'] == name], cfg)}
    policies = {}
    for policy in [registry['primary_policy'], *registry['diagnostic_policies']]:
        rows = []
        for r in filled_known:
            if r['policy'] != policy:
                continue
            p = r['entry_probability']
            if p is None:
                raise ValueError('Filled position lacks a recorded entry probability')
            win = int((r['side'] == 'yes') == r['actual_yes'])
            if r['state'] == 'settled' and not math.isclose(r['pnl'], r['quantity']*win-r['cost'], abs_tol=1e-8):
                raise ValueError('Stored P&L does not reconcile to the official outcome')
            rows.append(dict(quantity=r['quantity'], cost=r['cost'], win=win,
                             confidence=p if r['side'] == 'yes' else 1-p))
        reasons = Counter((r['state'], r['reason']) for r in attempts if r['policy'] == policy)
        policies[policy] = {'economics': economics(rows), 'attempts': [
            dict(state=s, reason=reason, count=n) for (s, reason), n in sorted(reasons.items())]}
    with (root/'data/reports/entry-development-2026-11-29/entries.csv').open(newline='') as f:
        replay_rows = [r for r in csv.DictReader(f) if r.get('ticker')]
    replays = {}
    for policy, delay in [('value_all', '0'), ('value_all', '5'), ('value_last5', '5')]:
        rows = [r for r in replay_rows if r['policy'] == policy and r['delay'] == delay]
        replays[policy+'_delay_'+delay] = economics([
            dict(quantity=int(r['quantity']), cost=float(r['cost']),
                 confidence=float(r['confidence']), win=int(r['win'])) for r in rows])
    prices = []
    for ask in [.50, .60, .70, .74, .75, .80, .85, .89]:
        q, cost = sized_order(ask+cfg['slippage_per_contract'], cfg['max_spend_per_trade'], GOLD)
        prices.append(dict(ask=ask, quantity=q, cost=cost, break_even=cost/q,
                           expected_net_if_true_probability_80=.8*q-cost))
    n = np.arange(50, 10001)
    critical = binom.isf(.01, n, .77)
    power = binom.sf(critical, n, .80)
    sample = int(n[np.flatnonzero(power >= .8)[0]])
    report = dict(as_of=as_of,
                  checked_local=datetime.fromtimestamp(as_of, ZoneInfo('America/Los_Angeles')).isoformat(),
                  model_changed=False, sources_unchanged=True, source_hashes=hashes,
                  legacy=legacy, historical_replays=replays, forward_models=new, forward_policies=policies,
                  primary_policy=registry['primary_policy'], price_examples=prices,
                  price_assumptions=dict(fee_profile=GOLD, fee_source=SOURCE, exchange_fee_per_contract_upper_bound=.01,
                                         slippage=cfg['slippage_per_contract'], budget=cfg['max_spend_per_trade']),
                  sample_size_illustration=dict(n=sample, null_probability=.77, true_probability=.80,
                                               one_sided_alpha=.01, power=.8,
                                               warning='Fixed identical-price independent Bernoulli trades only; not a requirement or power analysis for the dependent, variable-price live trial.'),
                  limitations=['Historical replays reuse dates and multiple older models; they diagnose, not validate, the current frozen candidate.',
                               'Forward results are early, correlated across policies, and repeatedly viewed. No winning policy is selected here.',
                               'Displayed public RH quotes do not establish executable quantity, actual fills or order-review fees.',
                               'First-80 accuracy, contract-weighted trade returns and repeated-snapshot scores measure different things.',
                               'A smaller loss from fewer trades does not establish positive expected returns.'])
    if hashes != {p: hashlib.sha256((root/p).read_bytes()).hexdigest() for p in protected}:
        raise ValueError('A protected live artifact changed during the audit')
    output.mkdir(parents=True, exist_ok=False)
    (output/'report.json').write_text(json.dumps(report, indent=2, allow_nan=False), encoding='utf-8')
    (output/'receipts.json').write_text(json.dumps(dict(as_of=as_of, orders=orders, emitted=emitted,
        paired=paired, entries=entries, outcomes=outcomes, attempts=attempts), allow_nan=False), encoding='utf-8')
    render(output, report)
    return report


def render(output, r):
    def pct(v): return f'{v:.1%}'
    body = ['<!doctype html><html lang="en"><meta charset="utf-8"><title>What BTC15 needs to break even</title>',
            '<style>body{font:17px/1.55 system-ui;max-width:1050px;margin:35px auto;padding:0 20px;color:#172334}table{border-collapse:collapse;width:100%;margin:20px 0}td,th{padding:9px;text-align:right;border-bottom:1px solid #ccd5df}td:first-child,th:first-child{text-align:left}code{background:#eef2f6}small{color:#536273}</style>',
            '<h1>What BTC15 needs to become profitable</h1><p>'+escape(r['checked_local'])+'</p>',
            '<p><b>Required: a validated probability advantage exceeding the total executable cost. No profitable strategy has been established.</b></p>',
            '<p>Per-contract expected profit = true probability of the purchased outcome − all-in cost. A model number is an estimate of that probability.</p>',
            '<h2>Original account: size matters</h2>']
    old = r['legacy']
    body.append('<p>'+f"{old['trades']} settled trades, {pct(old['trade_win_rate'])} trade win rate; net ${old['net']:,.2f}. "
                f"Across {old['contracts']:,} purchased contracts, all-in cost was {pct(old['contract_weighted_break_even'])} of payout, "
                f"actual payout {pct(old['contract_weighted_outcome'])}, and forecast {pct(old['contract_weighted_forecast'])}. "
                f"At identical entry prices, removing recorded fees still leaves ${old['net_without_recorded_fees_at_same_entry_prices']:,.2f}. "
                'Changing sizes and prices explain why the headline win rate differs from the financially weighted result.</p>')
    body.append('<h2>Selected historical signals: the main failure</h2><p>Reused historical development data, not new validation. Each row is a separate hypothetical policy.</p><table><tr><th>Policy</th><th>Trades</th><th>Forecast*</th><th>Outcome*</th><th>Break even*</th><th>Net</th></tr>')
    for name, m in r['historical_replays'].items():
        body.append(f"<tr><td>{escape(name)}</td><td>{m['trades']}</td><td>{pct(m['contract_weighted_forecast'])}</td><td>{pct(m['contract_weighted_outcome'])}</td><td>{pct(m['contract_weighted_break_even'])}</td><td>${m['net']:,.2f}</td></tr>")
    body.append('</table><small>*Weighted by purchased contract count. Those contracts are not independent outcomes.</small>')
    body.append('<h2>What an actually calibrated 80% forecast can afford</h2><p>Independent $10 examples: Gold commissions, conservative 1c exchange fee, 1c slippage, whole contracts and order rounding. No assumed fill or guaranteed 80% probability.</p><table><tr><th>Displayed ask</th><th>Quantity</th><th>Total cost</th><th>Break-even probability</th><th>Expected net if true p=80%</th></tr>')
    for p in r['price_examples']:
        body.append(f"<tr><td>{p['ask']:.0%}</td><td>{p['quantity']}</td><td>${p['cost']:.2f}</td><td>{p['break_even']:.2%}</td><td>${p['expected_net_if_true_probability_80']:.2f}</td></tr>")
    body.append('</table><h2>New frozen experiment</h2><p>The primary is <code>'+escape(r['primary_policy'])+'</code>. Other policies are diagnostics, each with independent hypothetical stakes. Their P&amp;L must not be summed into one account.</p>')
    body.append('<pre style="white-space:pre-wrap">'+escape(json.dumps({'models':r['forward_models'],'policies':r['forward_policies']}, indent=2))+'</pre>')
    body.append('<h2>Research priorities</h2><ol><li>Validate probabilities specifically among entry candidates, conditioned on market odds, time remaining, volatility and disagreement. A larger claimed edge can identify larger model mistakes.</li><li>Test a settlement-distribution improvement: recent index volatility, clustered volatility and jump/heavy-tail risk versus the current one-hour Gaussian control. Freeze a separate model; retain all controls.</li><li>Require the advantage to survive later quotes and realistic approval/execution delays. Maker orders require queue/fill evidence; touching a limit is not proof of a fill.</li><li>Judge new contracts by net returns after costs and uncertainty, with no-trade as the control. Stops and smaller stakes can change risk but do not prove an informational advantage.</li></ol>')
    body.append('<p>An illustrative fixed-price test needs '+str(r['sample_size_illustration']['n'])+' independent trades to achieve 80% power at a one-sided 1% significance level when the true probability is 80% versus a 77% break-even null. Live prices and outcomes differ; this does not replace the registered review or guarantee that any fixed trade count suffices.</p>')
    body.append('<h2>Limitations</h2><ul>'+''.join('<li>'+escape(x)+'</li>' for x in r['limitations'])+'</ul><p>Live settings and model files were unchanged. Raw audit inputs: <a href="receipts.json">receipts.json</a>; calculations: <a href="report.json">report.json</a>.</p></html>')
    (output/'report.html').write_text(''.join(body), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = run(Path.cwd(), args.output)
    print(json.dumps({k: result[k] for k in ['checked_local', 'legacy', 'historical_replays',
                                           'forward_models', 'forward_policies', 'sample_size_illustration']}, indent=2))
