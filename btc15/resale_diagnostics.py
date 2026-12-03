"""Bounded offline diagnostics of an existing resale run, with no model publication."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .resale_train import build_samples, chronological_parts, forecast_metrics, predict_bid, resale_policy
from .resale_check import read_rows


def error_profile(samples):
    known = [sample for sample in samples if sample['target_bid'] is not None]
    changes = np.asarray([sample['target_bid']-sample['features'][0] for sample in known])
    squared = np.sort(changes**2)
    groups = {}
    for name, mask in {
        'last_3_minutes': [sample['close_time']-sample['decision_at']<=180 for sample in known],
        '3_to_5_minutes': [180<sample['close_time']-sample['decision_at']<=300 for sample in known],
        'over_5_minutes': [sample['close_time']-sample['decision_at']>300 for sample in known],
        'bid_30_to_70c': [.3<=sample['features'][0]<=.7 for sample in known],
    }.items():
        values = changes[np.asarray(mask)]
        groups[name] = dict(rows=len(values),mae_cents=float(np.mean(np.abs(values)))*100 if len(values) else None)
    return dict(rows=len(known),mean_bid_change_cents=100*float(changes.mean()),
                fraction_bid_change_within_1c=float(np.mean(np.abs(changes)<=.01+1e-9)),
                fraction_bid_change_over_10c=float(np.mean(np.abs(changes)>.1)),
                largest_10pct_changes_share_squared_error=float(squared[-max(1,len(squared)//10):].sum()/squared.sum()),
                median_spread_cents=100*float(np.median([sample['features'][2] for sample in known])),
                quote_history_coverage={str(horizon):float(np.mean([sample['features'][position] for sample in known]))
                                        for horizon,position in ((10,11),(30,14),(60,17))},groups=groups)


def feed_coverage(root, samples):
    unique = list({sample['signal_id']:sample for sample in samples}.values())
    positions = np.unique(np.linspace(0,len(unique)-1,min(100,len(unique)),dtype=int))
    counts = Counter()
    with sqlite3.connect((root/'data/research.sqlite3').resolve().as_uri()+'?mode=ro',uri=True,timeout=3) as database:
        for position in positions:
            decision = unique[position]['decision_at']
            for source in ('brti','coinbase_micro'):
                row = database.execute('SELECT payload FROM samples WHERE source=? AND event_at>=? AND event_at<=? '
                                       'AND available_at<=? ORDER BY event_at DESC,available_at DESC LIMIT 1',
                                       (source,decision-5,decision,decision)).fetchone()
                if row:
                    counts[source] += 1
                    if source=='coinbase_micro':
                        payload = json.loads(row[0])
                        counts['flow_60s_complete'] += payload.get('coverage_60s')==1
                        counts['queue_60s_complete'] += payload.get('bbo_ofi_coverage_60s')==1
    return dict(sampled_decisions=len(positions),fresh_causal_observations=dict(counts))


def diagnose(root, directory):
    original = json.loads((directory/'report.json').read_text())
    as_of = original['data_cutoff']
    signals = read_rows(root/'data/quote_audit.sqlite3',
                        'SELECT * FROM signals WHERE observed_at<=? ORDER BY observed_at,id',(as_of-90,))
    quotes = read_rows(root/'data/lead.sqlite3',
                       'SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at,quote_at',
                       (signals[0]['observed_at']-70,as_of))
    books = defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    samples,skipped = build_samples(signals,books)
    training,validation,testing = chronological_parts(samples)
    if [len(part) for part in (training,validation,testing)] != [original['partitions'][name]['rows'] for name in ('train','validation','test')]:
        raise ValueError('Historical source data changed; cannot reproduce original experiment')
    known = [sample for sample in training if sample['target_bid'] is not None]
    matrix = np.asarray([sample['features'] for sample in known])
    target = np.asarray([sample['target_bid']-sample['features'][0] for sample in known])
    counts = Counter(sample['ticker'] for sample in known)
    weights = np.asarray([1/counts[sample['ticker']] for sample in known]); weights *= len(weights)/weights.sum()
    models = dict(unchanged_bid=None,ridge=make_pipeline(StandardScaler(),Ridge(alpha=10)),
                  small_boosting=HistGradientBoostingRegressor(max_iter=100,max_depth=3,min_samples_leaf=40,
                                                              l2_regularization=1,early_stopping=False,random_state=17))
    diagnostics = {}
    with threadpool_limits(limits=1):
        for name,model in models.items():
            if model is not None:
                model.fit(matrix,target,**({'ridge__sample_weight':weights} if name=='ridge' else {'sample_weight':weights}))
            diagnostics[name] = {}
            for label,part in (('train',training),('validation',validation),('test',testing)):
                predicted = predict_bid(model,part)
                metrics = forecast_metrics(part,predicted)
                if label!='train' and not np.isclose(metrics['equal_market_mse'],original[label][name]['equal_market_mse'],atol=1e-10):
                    raise ValueError('Original fit not reproduced')
                execution = resale_policy(part,predicted)
                policy = execution['summary']
                metrics.update(trades=policy['entries'],completed=policy['completed'],net=policy['net'],
                               missing_exits=policy['missing_exits'],
                               worst_missing_net=policy['net_if_all_missing_lose_stake'])
                labeled = [index for index,sample in enumerate(part) if sample['target_bid'] is not None]
                moves = np.asarray([predicted[index]-part[index]['features'][0] for index in labeled])
                metrics['mean_abs_predicted_change_cents'] = 100*float(np.abs(moves).mean())
                if label=='test':
                    causes = Counter()
                    details = []
                    for trade in execution['trades']:
                        if trade['state']!='missing_exit':
                            continue
                        due = trade['entry_at']+60
                        nearby = [quote for quote in books[trade['ticker']] if due<=quote['received_at']<=due+15]
                        causal = [quote for quote in nearby if due<=quote['quote_at'] and 0<=quote['received_at']-quote['quote_at']<=5]
                        side = trade['side']
                        sellable = [quote for quote in causal if quote[side+'_bid'] is not None and 0<quote[side+'_bid']<1]
                        cause = ('positive_bid_but_other_quote_fields_invalid' if sellable else
                                 'fresh_quotes_no_positive_bid_for_held_side' if causal else
                                 'only_stale_quotes' if nearby else 'no_recorded_quotes_in_exit_window')
                        causes[cause] += 1
                        details.append(dict(ticker=trade['ticker'],side=side,entry_ask=trade['entry_ask'],reason=cause))
                    metrics['missing_exit_reasons'] = dict(causes)
                    metrics['missing_exit_details'] = details
                diagnostics[name][label] = metrics
    report = dict(source_run=str(directory),data_cutoff=as_of,profiles={label:error_profile(part) for label,part in
                  (('train',training),('validation',validation),('test',testing))},models=diagnostics,
                  available_feeds={label:feed_coverage(root,part) for label,part in
                                   (('train',training),('validation',validation),('test',testing))},
                  note='Diagnostics of an already inspected historical test. No new recipe, model selection or deployment.')
    (directory/'diagnostics.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    print(json.dumps(report,indent=2))
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    arguments = parser.parse_args()
    diagnose(Path(__file__).resolve().parents[1],arguments.run)
