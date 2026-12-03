"""Two explicit offline stages: holding-period comparison, then net-profit fit."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time

import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.tree import DecisionTreeRegressor
from threadpoolctl import threadpool_limits

from .fees import GOLD, SOURCE, sized_order
from .resale_check import first_quote, read_rows, valid_quote
from .resale_enrichment import ContextReader, EXTRA_FEATURES, extend_features
from .resale_opportunities import round_trip
from .resale_patterns import CENSUS, partition
from .resale_train import FEATURES, features


HORIZONS=(30,60,120,180)


def protected(root):
    files=['config.json','artifacts/uncertainty_trial.json',
           'artifacts/uncertainty/model.json','artifacts/index_queue/model.json']
    return {name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in files}


def labels_for_entry(quotes,times,entry,close,side,as_of):
    labels={}
    for hold in HORIZONS:
        due=entry['received_at']+hold
        if due+15>=close or due+15>as_of:
            labels[hold]=dict(eligible=False)
            continue
        quote=first_quote(quotes,times,due,due+15)
        label=dict(eligible=True,missing=quote is None)
        if quote is not None:
            label.update(exit_at=quote['received_at'],exit_bid=quote[side+'_bid'],
                         **round_trip(entry[side+'_ask'],quote[side+'_bid']))
        labels[hold]=label
    return labels


def holding_summary(rows,hold):
    if not rows:
        return dict(rows=0,contracts=0)
    groups=defaultdict(list)
    known,values=[],[]
    for row in rows:
        label=row['labels'][hold]
        net=-row['entry_cost'] if label['missing'] else label['net']
        values.append(net);groups[row['ticker']].append(net)
        if not label['missing']:
            known.append(label)
    return dict(rows=len(rows),contracts=len(groups),complete=len(known),missing=len(rows)-len(known),
                uneconomical=sum(not label['exit_economical'] for label in known),
                profitable_fraction_of_recorded=sum(label['net']>1e-8 for label in known)/len(known) if known else None,
                mean_recorded_net=float(np.mean([label['net'] for label in known])) if known else None,
                mean_net_zero_recovery_bound=float(np.mean(values)),
                equal_contract_mean_bound=float(np.mean([np.mean(v) for v in groups.values()])))


def compare(root):
    before=protected(root)
    as_of=json.loads((root/CENSUS/'census.json').read_text())['as_of']
    quotes=read_rows(root/'data/lead.sqlite3','SELECT * FROM quotes WHERE received_at<=? ORDER BY ticker,received_at,quote_at',(as_of,))
    bounds=read_rows(root/'data/quote_audit.sqlite3','SELECT ticker,MIN(close_time) lo,MAX(close_time) hi FROM signals GROUP BY ticker')
    closes={r['ticker']:r['lo'] for r in bounds if r['lo']==r['hi']}
    books=defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    samples,skips=[],Counter()
    for ticker,book in books.items():
        if ticker not in closes:
            skips['no_consistent_close']+=1
            continue
        close=closes[ticker];times=[q['received_at'] for q in book];anchors={}
        for quote in book:
            if valid_quote(quote):
                anchors.setdefault(int(quote['received_at']//60)*60,quote)
        for minute,anchor in anchors.items():
            at=anchor['received_at'];due=at+5
            # Entry timing is identical for all holds; no future exit selects entry.
            entry=first_quote(book,times,due,min(due+10,minute+60-1e-6,close-46))
            if entry is None:
                skips['no_entry_or_too_near_close']+=1
                continue
            for side in ('yes','no'):
                if entry[side+'_ask']+.01>=1:
                    skips['unbuyable_with_slippage']+=1
                    continue
                quantity,cost=sized_order(entry[side+'_ask']+.01,10,GOLD)
                labels=labels_for_entry(book,times,entry,close,side,as_of)
                if not any(label['eligible'] for label in labels.values()):
                    continue
                # Use the latest possible label/close for a common conservative purge.
                last=max(label.get('exit_at',close) for label in labels.values() if label['eligible'])
                sample=dict(ticker=ticker,minute=minute,side=side,decision_at=at,entry_at=entry['received_at'],
                            entry_ask=entry[side+'_ask'],entry_bid=entry[side+'_bid'],entry_quantity=quantity,
                            entry_cost=cost,close_time=close,exit_at=last,labels=labels)
                sample['partition']=partition(sample)
                samples.append(sample)
    common=[r for r in samples if all(v['eligible'] for v in r['labels'].values()) and r['partition']]
    paired=[r for r in common if all(not v['missing'] for v in r['labels'].values())]
    tables={}
    for name,cohort in [('common_eligible',common),('common_recorded_all_holds',paired)]:
        tables[name]={phase:{str(hold):holding_summary([r for r in cohort if r['partition']==phase],hold)
                            for hold in HORIZONS} for phase in ('train','validation','historical_test')}
    tables['each_hold_eligible']={phase:{str(hold):holding_summary([r for r in samples if r['partition']==phase and r['labels'][hold]['eligible']],hold)
                                       for hold in HORIZONS} for phase in ('train','validation','historical_test')}
    # Freeze the holding period using validation only, before fitting net-profit models.
    selected=max(HORIZONS,key=lambda h:tables['common_eligible']['validation'][str(h)]['equal_contract_mean_bound'])
    directory=root/'data/reports'/('resale-horizons-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    directory.mkdir(parents=True,exist_ok=False)
    after=protected(root)
    if before!=after:
        raise ValueError('Protected configuration changed during the research run')
    report=dict(as_of=as_of,created_at=time.time(),source_census=CENSUS,horizons_seconds=HORIZONS,
                selected_hold_seconds=selected,selection='Highest validation equal-contract mean zero-recovery bound on common eligible cohort; no test selection.',
                research_only=True,protected_files_unchanged=True,protected_hashes=after,skips=dict(skips),tables=tables,
                protocol='Same first fresh minute anchor, delayed entry5-15s, first fresh exit quote hold..hold+15s, '
                         '$10 whole-contract budget; Gold commissions, 1c exchange fee/contract/leg, 1c slippage/leg. '
                         'Common eligible cohort permits every hold before close; common recorded subset is separate. '
                         'Whole contracts assigned to original Nov30 validation / Dec1 onward historical test; 15min label purge.',
                limitations=['All-row means describe overlapping YES/NO opportunities, not portfolio profit.',
                             'Missing exits remain in common eligibility means with zero recovery; recorded-only comparison is conditional.',
                             'Uneconomical exits cannot fill under fee assumptions and also receive zero recovery bound.',
                             'Previously inspected history, one validation day, uncertain depth/fills; no evidence of deployable profitability.',
                             'Actual exchange fees may be lower than the assumed 1c upper bound per leg.'])
    (directory/'comparison.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    joblib.dump(dict(rows=common,as_of=as_of,selected_hold=selected),directory/'samples.joblib')
    print(json.dumps(dict(output=str(directory),selected_hold=selected,
                         validation=tables['common_eligible']['validation'],historical_test=tables['common_eligible']['historical_test']),indent=2))
    return directory


def prepare(root,rows,as_of):
    books=defaultdict(list)
    for quote in read_rows(root/'data/lead.sqlite3','SELECT * FROM quotes WHERE received_at<=? ORDER BY ticker,received_at,quote_at',(as_of,)):
        books[quote['ticker']].append(quote)
    times={k:[q['received_at'] for q in v] for k,v in books.items()}
    forecasts=defaultdict(list)
    for rec in read_rows(root/'data/paper.sqlite3','SELECT ticker,details FROM minute_forecasts WHERE cutoff<=?',(as_of,)):
        forecasts[rec['ticker']].append(json.loads(rec['details']))
    for history in forecasts.values():
        history.sort(key=lambda f:f['forecast_created_at'])
    created={k:[f['forecast_created_at'] for f in v] for k,v in forecasts.items()}
    context=ContextReader(root/'data/research.sqlite3');cache={};failures=Counter();prepared=[]
    try:
        for row in rows:
            ticker,at=row['ticker'],row['decision_at'];key=(ticker,at)
            if key not in cache:
                position=bisect_right(created.get(ticker,[]),at)-1
                forecast=forecasts[ticker][position] if position>=0 else None
                try:
                    if not forecast or not 0<=at-forecast['forecast_created_at']<=60:
                        raise ValueError('no_causal_forecast_within_60s')
                    ctx=context.context(dict(decision_at=at,close_time=row['close_time'],cutoff=forecast['forecast_cutoff']),forecast)
                    cache[key]=(forecast,ctx)
                except ValueError as exc:
                    cache[key]=None;failures[str(exc)]+=1
            if cache[key] is None:
                continue
            forecast,ctx=cache[key]
            signal=dict(ticker=ticker,observed_at=at,confidence=forecast['p_yes'],side='yes',close_time=row['close_time'])
            vector=features(signal,row['side'],books[ticker],times[ticker])
            if vector is None:
                failures['no_fresh_decision_quote']+=1
                continue
            prepared.append(extend_features(dict(row,features=vector),ctx))
    finally:
        context.database.close()
    return prepared,dict(failures)


def profit_policy(rows,predictions,hold,*,margin_per_contract=0):
    decisions=defaultdict(list)
    for row,prediction in zip(rows,predictions):
        ask,spread=row['features'][1:3]
        if ask+.01>=1 or spread>.05+1e-10:
            continue
        quantity,_=sized_order(ask+.01,10,GOLD)
        if prediction>max(0,margin_per_contract*quantity):
            decisions[(row['ticker'],row['minute'])].append((float(prediction),row))
    busy=defaultdict(float);trades=[]
    for choices in sorted(decisions.values(),key=lambda g:g[0][1]['decision_at']):
        score,row=max(choices,key=lambda item:(item[0],item[1]['side']))
        if row['decision_at']<busy[row['ticker']] or row['entry_ask']-row['entry_bid']>.05+1e-10:
            continue
        label=row['labels'][hold]
        missing=label['missing']
        blocked=missing or not label['exit_economical']
        net=-row['entry_cost'] if missing else label['net']
        trades.append(dict(ticker=row['ticker'],side=row['side'],decision_at=row['decision_at'],
                           entry_at=row['entry_at'],predicted_net=score,net_bound=net,
                           missing_exit=missing,uneconomical_exit=not missing and not label['exit_economical']))
        busy[row['ticker']]=row['close_time'] if blocked else label['exit_at']
    nets=[t['net_bound'] for t in trades];days=defaultdict(float)
    for trade in trades:
        days[datetime.fromtimestamp(trade['entry_at'],timezone.utc).strftime('%Y-%m-%d')]+=trade['net_bound']
    return dict(entries=len(trades),contracts=len({t['ticker'] for t in trades}),
                missing_exits=sum(t['missing_exit'] for t in trades),uneconomical_exits=sum(t['uneconomical_exit'] for t in trades),
                net_zero_recovery_bound=sum(nets),without_largest_win=sum(nets)-max([0]+nets),
                positive_results=sum(n>1e-8 for n in nets),daily_net_bound=dict(days),trades=trades)


def fit(root,directory):
    before=protected(root)
    saved=joblib.load(directory/'samples.joblib');hold=saved['selected_hold']
    previous=json.loads((directory/'comparison.json').read_text())
    if hold!=previous['selected_hold_seconds']:
        raise ValueError('Frozen horizon mismatch')
    rows,failures=prepare(root,saved['rows'],saved['as_of'])
    parts={p:[r for r in rows if r['partition']==p] for p in ('train','validation','historical_test')}
    known=[r for r in parts['train'] if not r['labels'][hold]['missing']]
    if any(len({r['ticker'] for r in p})<10 for p in parts.values()):
        raise ValueError('Insufficient chronological coverage')
    counts=Counter(r['ticker'] for r in known)
    weights=np.array([1/counts[r['ticker']] for r in known]);weights*=len(weights)/weights.sum()
    target=np.array([r['labels'][hold]['net'] for r in known])
    names=FEATURES+EXTRA_FEATURES
    models={};results={}
    with threadpool_limits(limits=1):
        for name,model,columns in [
            ('price_time_net_baseline',DecisionTreeRegressor(max_depth=2,min_samples_leaf=150,random_state=17),[1,2,6]),
            ('net_profit_boosting',HistGradientBoostingRegressor(max_iter=100,max_depth=3,min_samples_leaf=80,
                                                               l2_regularization=1,early_stopping=False,random_state=17),list(range(len(names))))]:
            matrix=lambda part:np.asarray([r['features'] for r in part])[:,columns]
            model.fit(matrix(known),target,sample_weight=weights)
            models[name]=dict(estimator=model,columns=columns)
            result={}
            for phase,part in parts.items():
                prediction=model.predict(matrix(part));observed=np.array([not r['labels'][hold]['missing'] for r in part])
                truth=np.array([r['labels'][hold].get('net',0) for r in part])
                result[phase]=dict(rows=len(part),contracts=len({r['ticker'] for r in part}),
                                   missing_labels=int((~observed).sum()),predicted_positive=int((prediction>0).sum()),
                                   known_label_mse=float(np.mean((prediction[observed]-truth[observed])**2)),
                                   train_mean_constant_mse=float(np.mean((np.average(target,weights=weights)-truth[observed])**2)),
                                   positive_net_policy=profit_policy(part,prediction,hold),
                                   fixed_2c_buffer_policy=profit_policy(part,prediction,hold,margin_per_contract=.02))
            results[name]=result
    after=protected(root)
    if before!=after:
        raise ValueError('Protected configuration changed during model fitting')
    report=dict(created_at=time.time(),as_of=saved['as_of'],hold_seconds=hold,research_only=True,
                automatic_promotion=False,protected_files_unchanged=True,protected_hashes=after,fee_source=SOURCE,
                features=names,input_failures=failures,no_trade_baseline_net=0,
                protocol='One fixed profit regressor plus one small price/time control, equal-contract fitting weights. '
                         'Target is dollar net from a delayed $10 entry, including Gold commissions, 1c exchange/leg, '
                         '1c slippage/leg, whole-contract sizing and order rounding. No hyperparameter search. '
                         'Train/validation/test dates and feature receipt restrictions remain fixed. '
                         'Primary policy predicts net>0; separately report pre-existing 2c/estimated-contract buffer, '
                         'no test-selected thresholds. One side at a time per contract; delayed spread recheck.',
                limitations=previous['limitations']+[
                    'Training excludes missing labels; validation/test policy replay retains unknown exits with zero recovery and blocks to close.',
                    'Common eligibility excludes late entries where a three-minute hold cannot finish before expiry.',
                    'Profit targets for uneconomical exits are conservative zero-recovery proxies, not observed execution profits.',
                    'No portfolio cash limit; positions in distinct contracts may overlap. No account execution or calibration claims.'],
                results=results)
    (directory/'net_profit_report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    joblib.dump(dict(models=models,feature_names=names,hold_seconds=hold,research_only=True,automatic_promotion=False),directory/'net_profit_models.joblib')
    print(json.dumps(dict(output=str(directory),hold_seconds=hold,input_failures=failures,
                          results={name:{phase:{k:(dict((x,y) for x,y in value.items() if x!='trades') if isinstance(value,dict) else value)
                                               for k,value in result[phase].items()} for phase in ('validation','historical_test')}
                                   for name,result in results.items()}),indent=2))
    return directory


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',choices=['compare','fit'])
    parser.add_argument('--run',type=Path)
    args=parser.parse_args();root=Path(__file__).resolve().parents[1]
    if args.stage=='compare':
        compare(root)
    elif args.run:
        fit(root,args.run)
    else:
        parser.error('fit requires --run with an existing holding-period comparison')
