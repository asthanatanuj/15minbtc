"""Inspect fixed losing trades and a small predeclared set of causal screens."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import joblib
import numpy as np
from threadpoolctl import threadpool_limits

from .fees import GOLD, sized_order
from .resale_horizons import prepare, profit_policy, protected


RUN='data/reports/resale-horizons-20261202T050843Z'


def category(row,hold):
    label=row['labels'][hold]
    if label['missing']:
        return 'missing'
    if label['exit_bid']<row['entry_ask']-1e-9:
        return 'exit_below_entry_ask'
    return 'winner' if label['net']>1e-8 else 'cost_loss'


def screens(row,predicted,names):
    f=dict(zip(names,row['features']))
    quantity=sized_order(f['ask']+.01,10,GOLD)[0] if f['ask']+.01<1 else 0
    return {
        'positive_30s_quote_momentum':bool(f['history_30s'] and f['mid_change_30s']>0),
        'positive_30s_index_momentum':bool(f['index_history_30'] and f['index_return_30']>0),
        'positive_30s_trade_pressure':f['trade_pressure_30']>0,
        'positive_book_imbalance':f['book_imbalance']>0,
        'index_probability_above_ask':f['index_probability']>f['ask'],
        'no_entry_ask_deterioration':row['entry_ask']<=f['ask']+1e-9,
        'existing_2c_profit_buffer':quantity>0 and predicted>.02*quantity,
    }


def run(root):
    before=protected(root);directory=root/RUN
    saved=joblib.load(directory/'samples.joblib');hold=saved['selected_hold']
    artifact=joblib.load(directory/'net_profit_models.joblib');names=artifact['feature_names']
    original=json.loads((directory/'net_profit_report.json').read_text())
    rows,failures=prepare(root,saved['rows'],saved['as_of'])
    parts={phase:[r for r in rows if r['partition']==phase] for phase in ('train','validation','historical_test')}
    model=artifact['models']['net_profit_boosting'];results={};details={}
    train=[r for r in parts['train'] if not r['labels'][hold]['missing']]
    train_x=np.array([r['features'] for r in train])
    scale=np.quantile(train_x,.75,axis=0)-np.quantile(train_x,.25,axis=0)
    scale=np.where(scale>1e-6,scale,1)
    with threadpool_limits(limits=1):
        for phase in ('validation','historical_test'):
            part=parts[phase];matrix=np.array([r['features'] for r in part])
            prediction=model['estimator'].predict(matrix[:,model['columns']])
            baseline=profit_policy(part,prediction,hold)
            expected=original['results']['net_profit_boosting'][phase]['positive_net_policy']
            if baseline['entries']!=expected['entries'] or abs(baseline['net_zero_recovery_bound']-expected['net_zero_recovery_bound'])>1e-8:
                raise ValueError('Original saved trades did not reproduce')
            lookup={(r['ticker'],r['decision_at'],r['side']):r for r in part}
            original_trades=[]
            for trade in baseline['trades']:
                row=lookup[(trade['ticker'],trade['decision_at'],trade['side'])]
                nearest=np.argsort(np.mean(((train_x-np.array(row['features']))/scale)**2,axis=1))[:30]
                neighbors=[train[i] for i in nearest]
                original_trades.append(dict(trade,category=category(row,hold),entry_ask=row['entry_ask'],
                    entry_bid=row['entry_bid'],exit_bid=row['labels'][hold]['exit_bid'],
                    decision_ask=row['features'][1],features=dict(zip(names,row['features'])),
                    screens=screens(row,trade['predicted_net'],names),
                    earlier_30_neighbors=dict(contracts=len({n['ticker'] for n in neighbors}),
                        mean_net=float(np.mean([n['labels'][hold]['net'] for n in neighbors])),
                        win_fraction=float(np.mean([n['labels'][hold]['net']>1e-8 for n in neighbors])))))
            details[phase]=original_trades;rules={}
            for rule in original_trades[0]['screens']:
                removed=[t for t in original_trades if not t['screens'][rule]]
                retained=[t for t in original_trades if t['screens'][rule]]
                masked=np.array([p if screens(row,float(p),names)[rule] else 0 for row,p in zip(part,prediction)])
                replay=profit_policy(part,masked,hold)
                rules[rule]=dict(original_removed_counts=dict(Counter(t['category'] for t in removed)),
                                original_retained_counts=dict(Counter(t['category'] for t in retained)),
                                original_trades_net_if_filtered=sum(t['net_bound'] for t in retained),
                                full_replay={k:v for k,v in replay.items() if k!='trades'})
            results[phase]=rules
    # Rank nothing on test; even the simple screen must earn consideration on validation.
    winners=sum(t['category']=='winner' for t in details['validation'])
    qualified=[name for name,r in results['validation'].items()
               if r['full_replay']['entries']>=10 and r['full_replay']['net_zero_recovery_bound']>0
               and r['original_retained_counts'].get('winner',0)>=.8*winners]
    choice=max(qualified,key=lambda name:results['validation'][name]['full_replay']['net_zero_recovery_bound']) if qualified else None
    groups={}
    for group in ('exit_below_entry_ask','winner','cost_loss'):
        trades=[t for t in details['historical_test'] if t['category']==group]
        groups[group]=dict(count=len(trades),net=sum(t['net_bound'] for t in trades),
            mean_predicted_net=float(np.mean([t['predicted_net'] for t in trades])),
            negative_training_neighbor_means=sum(t['earlier_30_neighbors']['mean_net']<0 for t in trades),
            medians={name:float(np.median([t['features'][name] for t in trades])) for name in names})
    if protected(root)!=before:
        raise ValueError('Protected trial/configuration files changed')
    report=dict(created_at=time.time(),source_run=RUN,data_cutoff=saved['as_of'],hold_seconds=hold,
                research_only=True,retrained=False,protected_files_unchanged=True,
                selection_rule='Validation only: >=10 replay entries, positive net after costs and >=80% of original winners retained.',
                selected_screen=choice,original_trades=details,historical_test_groups=groups,screens=results,
                limitations=['Seven fixed single screens, no optimized thresholds or combinations; multiple comparisons remain exploratory.',
                             'Historical test was already inspected. No screen can be claimed to preserve future winners.',
                             'Entry ask deterioration is known at delayed entry; other screen inputs were known at original decision.',
                             'Nearest training neighbors are descriptive, scaled by training IQR; samples are correlated and not a validated uncertainty estimate.',
                             'Filtering original trades ignores replacement opportunities; full replays separately account for freed slots and alternate sides.',
                             'Index probabilities concern settlement, so their comparison with ask is only a diagnostic for this resale task.',
                             'Original quote-size, fee-assumption and missing-exit limitations still apply.'],
                input_failures=failures)
    path=directory/'losing_trade_audit.json';path.write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    print(json.dumps(dict(output=str(path),selected_screen=choice,
        groups={k:{n:v for n,v in g.items() if n!='medians'} for k,g in groups.items()},screens=results),indent=2))
    return path


if __name__=='__main__':
    run(Path(__file__).resolve().parents[1])
