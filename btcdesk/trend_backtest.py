"""Prespecified historical replay for the rebuilt settlement trader."""
import argparse
from collections import Counter
from contextlib import closing
import html
import json
from pathlib import Path
import time

import numpy as np

from .bucko_tracker import write_text
from .candle_backtest import archive_cases, minute_history, readonly, write_csv
from .combo_paper import UNITS, fee, public_market
from .combo_settlement import entry_quote, settlement_matches
from .settlement_features import completed_minutes, probability
from .trend_model import NAMES, RULES, SCHEMA, bundle_id, entry_reason, fit, inputs, load_bundle, probabilities


def training_cases(root):
    original, excluded = archive_cases(root)
    with np.load(root/'artifacts/scalp_runs/20261214-exit-coverage-v2/coinbase_5s.npz') as data:
        bars = [dict(ts=int(t)-5,close_ts=int(t),open=float(b[0]),high=float(b[1]),
                     low=float(b[2]),close=float(b[3])) for t,b in zip(data['known_at'],data['bars'])]
    times = np.array([b['close_ts'] for b in bars])
    cases = []
    counts = Counter(excluded)
    for row in original:
        i = int(np.searchsorted(times,int(row['at'])//60*60,side='right'))
        try:
            minutes = completed_minutes(bars[max(0,i-61*12):i],row['at'],5,count=61)
            previous = row['inputs']
            frozen = inputs(minutes,row['at'],previous['spot'],previous['strike'],row['close_time'])
        except ValueError as exc:
            counts[str(exc)] += 1
            continue
        cases.append(dict(row,trend_inputs=frozen))
    return cases,dict(counts)


def quote_cases(root,state,output,cutoff):
    with closing(readonly(state/'combo-settlement.sqlite3')) as db:
        db.execute('BEGIN')
        rows = [dict(r) for r in db.execute('''SELECT t.*,s.snapshot_json FROM trades t JOIN signals s
            ON t.run_id=s.run_id AND t.source_id=s.source_id WHERE t.created_at<=? AND t.close_time<=?
            ORDER BY t.attempted_at,t.id''',(cutoff,cutoff-60))]
    outcomes, seen_at = {},{}
    for row in rows:
        if row['settlement_json']:
            market = json.loads(row['settlement_json'])
            if settlement_matches(market,row):
                outcomes[row['ticker']] = market
                seen_at[row['ticker']] = min(seen_at.get(row['ticker'],float('inf')),row['settlement_at'])
    for ticker in sorted({r['ticker'] for r in rows}-outcomes.keys()):
        market = public_market(ticker)
        outcomes[ticker] = market
    first = min(r['created_at'] for r in rows)
    last = max(r['created_at'] for r in rows)
    minutes = minute_history(int(first)//60*60-61*60,int(last)//60*60,output/'replay-minute-candles.json')
    times = np.array([b['close_ts'] for b in minutes])
    cases, excluded = [],Counter()
    for row in rows:
        if row['attempted_at'] is None:
            excluded['no_recorded_entry_attempt'] += 1
            continue
        market = outcomes.get(row['ticker'],{})
        if not settlement_matches(market,row):
            excluded['missing_matching_official_result'] += 1
            continue
        snapshot = json.loads(row['snapshot_json'])
        at = row['created_at']
        i = int(np.searchsorted(times,int(at)//60*60,side='right'))
        try:
            frozen = inputs(minutes[max(0,i-61):i],at,snapshot['model_call']['spot'],row['strike'],row['close_time'])
        except ValueError as exc:
            excluded[str(exc)] += 1
            continue
        cases.append(dict(ticker=row['ticker'],at=at,close_time=row['close_time'],strike=row['strike'],
                          side=row['side'],source_id=row['source_id'],trend_inputs=frozen,
                          quote=json.loads(row['entry_quote_json'] or '{}'),actual_yes=int(market['result']=='yes'),
                          intent_at=row['intent_at'],attempted_at=row['attempted_at'],
                          settlement_at=seen_at.get(row['ticker'],cutoff)))
    return cases,dict(source_rows=len(rows),included=len(cases),excluded=dict(excluded),
                      markets=len({r['ticker'] for r in cases}),
                      outcome_receipt='Recorded first settlement receipt; unobserved receipts credited at replay cutoff')


def simulate(cases,bundle,stress=0.,*,trend_rule=entry_reason):
    if not cases:
        raise ValueError('Replay requires matching complete cases')
    ordered = sorted(cases,key=lambda r:(r['attempted_at'],r['source_id']))
    markets = sorted({r['ticker'] for r in cases},key=lambda t:min(r['close_time'] for r in cases if r['ticker']==t))
    results,decisions = {},[]
    for arm in ('control','trend'):
        filled, pending, cash = set(),[],300*UNITS
        pnl = dict.fromkeys(markets,0.)
        costs,fees,wins,directions = [],0,0,Counter()
        for row in ordered:
            remaining = []
            for at,payout in pending:
                if at <= row['attempted_at']:
                    cash += payout
                else:
                    remaining.append((at,payout))
            pending = remaining
            reason,fill = 'market_entry_limit',None
            quote = dict(row['quote'])
            if row['ticker'] not in filled:
                if not 0 <= row['attempted_at']-row['at'] <= 10:
                    reason = 'entry_window_expired'
                else:
                    side = 'yes' if row['side']=='UP' else 'no'
                    if quote.get(side+'_ask') is not None:
                        quote[side+'_ask'] = round(quote[side+'_ask']+stress,4)
                    fill,reason = entry_quote(quote,row,row['attempted_at'])
            estimates = probabilities(bundle['model'],row['trend_inputs']['values'])
            control_p = probability(bundle['control'],row['trend_inputs']['control_values'])
            cost,payout = 0,0
            if fill is not None and reason is None:
                rule = trend_rule if arm == 'trend' else entry_reason
                reason = rule(bundle,arm,row['trend_inputs'],row['side'],fill['price'])
                cost = fill['quantity']*fill['price']+fee(fill['price'],fill['quantity'])
                if reason is None and cash < cost:
                    reason = 'insufficient_virtual_cash'
                if reason is None:
                    filled.add(row['ticker'])
                    cash -= cost
                    won = (row['side']=='UP')==bool(row['actual_yes'])
                    payout = fill['quantity']*UNITS if won else 0
                    pending.append((row['settlement_at'],payout))
                    pnl[row['ticker']] = (payout-cost)/UNITS
                    costs.append(cost/UNITS)
                    fees += fee(fill['price'],fill['quantity'])
                    wins += won
                    directions[row['side']] += 1
            decisions.append(dict(arm=arm,stress=stress,ticker=row['ticker'],source_id=row['source_id'],
                                  at=row['at'],attempted_at=row['attempted_at'],side=row['side'],
                                  **estimates,control_yes=control_p,reason=reason or 'filled',
                                  cost=cost/UNITS if reason is None else 0,
                                  pnl=(payout-cost)/UNITS if reason is None else 0,actual_yes=row['actual_yes']))
        curve = np.cumsum(list(pnl.values()))
        peak = np.maximum.accumulate(np.r_[0.,curve])[1:]
        results[arm] = dict(markets=len(markets),entries=len(costs),wins=int(wins),losses=len(costs)-int(wins),
                            net=sum(pnl.values()),deployed=sum(costs),fees=fees/UNITS,
                            roi=sum(pnl.values())/sum(costs) if costs else None,
                            worst_market=min(pnl.values()),max_drawdown=float(np.max(peak-curve)),
                            directions=dict(directions),per_market_pnl=list(pnl.values()),
                            skip_reasons=dict(Counter(d['reason'] for d in decisions if d['arm']==arm and d['reason']!='filled')))
    delta = np.array(results['trend']['per_market_pnl'])-results['control']['per_market_pnl']
    rng = np.random.default_rng(20261217)
    samples = []
    for _ in range(2000):
        starts = rng.integers(0,len(delta),size=(len(delta)+4)//5)
        ix = np.concatenate([(np.arange(5)+s)%len(delta) for s in starts])[:len(delta)]
        samples.append(float(np.mean(delta[ix])))
    return dict(arms=results,incremental_per_market=float(np.mean(delta)),
                paired_block_bootstrap_95=np.quantile(samples,[.025,.975]).tolist()),decisions


def forecasts(rows,bundle):
    first = {}
    for r in sorted(rows,key=lambda r:r['at']):
        first.setdefault(r['ticker'],r)
    if not first:
        return dict(markets=0)
    y = np.array([r['actual_yes'] for r in first.values()])
    estimates = [probabilities(bundle['model'],r['trend_inputs']['values']) for r in first.values()]
    result = dict(markets=len(first),actual_yes=float(np.mean(y)))
    predictions = {k:[r[k] for r in estimates] for k in ('raw_yes','calibrated_yes')}
    predictions['control'] = [probability(bundle['control'],r['trend_inputs']['control_values']) for r in first.values()]
    for name,values in predictions.items():
        p = np.array(values)
        result[name] = dict(brier=float(np.mean((p-y)**2)),mean_yes=float(np.mean(p)),
                            accuracy=float(np.mean((p>=.5)==y)))
    return result


def run(root,state,output):
    output.mkdir(parents=True,exist_ok=True)
    report_path = output/'report.json'
    if report_path.exists():
        return json.loads(report_path.read_text())
    plan_path = output/'plan.json'
    if plan_path.exists():
        plan = json.loads(plan_path.read_text())
        if plan['rules'] != RULES:
            raise ValueError('Replay plan already frozen with different rules')
    else:
        plan = dict(rules=RULES,frozen_at=time.time(),features=NAMES,
                    original_study_start=json.loads((state/'candle-study.json').read_text())['registered_at'],
                    selection='One fixed candidate; prior reviewed losses are reused research',
                    datasets='Original chronological train/calibration/test groups; later recorded Kalshi quotes',
                    quote_train_policy='No quote features fitted because uniform training books are unavailable')
        write_text(plan_path,json.dumps(plan,indent=2))
    archive,excluded = training_cases(root)
    old = json.loads((state/'candle-paper-model.json').read_text())
    manifest = old['manifest']
    groups = {name:set(manifest[name+'_tickers']) for name in ('training','calibration','test')}
    train,calibration,test = [[r for r in archive if r['ticker'] in groups[name]] for name in groups]
    if max(r['close_time'] for r in calibration) >= min(r['at'] for r in test):
        raise ValueError('Calibration labels overlap evaluation decisions')
    model_path = output/'model.json'
    if model_path.exists():
        bundle = load_bundle(model_path)
    else:
        bundle = dict(schema=SCHEMA,rules=RULES,model=fit(train,calibration),
                      control=old['models']['settlement'],control_artifact_id=old['id'],plan=plan,
                      split={name:sorted({r['ticker'] for r in rows}) for name,rows in
                             (('training',train),('calibration',calibration),('test',test))})
        bundle['id'] = bundle_id(bundle)
        write_text(model_path,json.dumps(bundle,indent=2))
    frozen_path = output/'frozen-replay-inputs.json'
    if frozen_path.exists():
        stored = json.loads(frozen_path.read_text())
        cases,coverage = stored['cases'],stored['coverage']
    else:
        cases,coverage = quote_cases(root,state,output,plan['frozen_at'])
        write_text(frozen_path,json.dumps(dict(cases=cases,coverage=coverage),allow_nan=False))
    original_start = plan.get('original_study_start')
    if original_start is None:
        original_start = json.loads((state/'candle-study.json').read_text())['registered_at']
    cohorts = {'all_recorded_quotes':cases,
               'before_original_candle_study':[r for r in cases if r['at'] < original_start],
               'reviewed_live_period':[r for r in cases if r['at'] >= original_start]}
    comparisons,decisions = {},[]
    for name,rows in cohorts.items():
        if not rows:
            continue
        ordinary,d = simulate(rows,bundle)
        stressed,sd = simulate(rows,bundle,.01)
        comparisons[name] = dict(normal=ordinary,one_cent_worse=stressed,forecasts=forecasts(rows,bundle))
        decisions.extend(dict(cohort=name,**r) for r in d+sd)
    write_csv(output/'decisions.csv',decisions)
    write_csv(output/'archive-features.csv',[dict(ticker=r['ticker'],at=r['at'],actual_yes=r['actual_yes'],
              **dict(zip(NAMES,r['trend_inputs']['values']))) for r in archive])
    report = dict(model_id=bundle['id'],plan=plan,archive_excluded=excluded,coverage=coverage,
                  split_markets={name:len(bundle['split'][name]) for name in bundle['split']},
                  archive_test=forecasts(test,bundle),comparisons=comparisons,
                  limitations=['All replay periods were available before this change and include reviewed losses.',
                               'Retrospective Coinbase candles lack original receipt times and revision history.',
                               'Only saved Kalshi entry-attempt quotes are replayed; no quotes are invented.',
                               'Stress raises execution ask one cent and recomputes sizing, fees, cap and admission.',
                               'Both accounts require the same complete 61-minute history. Missing cases are reported.',
                               'One-cent execution stress is a sensitivity and uses saved top-ask depth as a proxy.',
                               'Fixed rules are hypotheses for a fresh paper test; historical performance does not establish an edge.'])
    write_text(report_path,json.dumps(report,indent=2,allow_nan=False))
    write_text(output/'report.html','<!doctype html><meta charset="utf-8"><title>Trend settlement backtest</title>'
               '<style>body{font:15px system-ui;max-width:1100px;margin:30px auto}pre{white-space:pre-wrap}</style>'
               '<h1>Trend settlement backtest</h1><pre>'+html.escape(json.dumps(report,indent=2))+'</pre>')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path,required=True)
    parser.add_argument('--state-dir',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    result = run(args.source_root,args.state_dir,args.output)
    print(json.dumps(dict(model_id=result['model_id'],coverage=result['coverage'],
        split_markets=result['split_markets'],archive_test=result['archive_test'],
        comparisons={name:{condition:{arm:{k:v for k,v in a.items() if k not in ('per_market_pnl','skip_reasons')}
                    for arm,a in c[condition]['arms'].items()} for condition in ('normal','one_cent_worse')}
                    for name,c in result['comparisons'].items()}),indent=2))
