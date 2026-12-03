"""Bounded historical pattern study. No publication, live orders or trial writes."""
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import joblib
import numpy as np
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.tree import DecisionTreeClassifier, export_text
from threadpoolctl import threadpool_limits

from .resale_check import read_rows
from .resale_enrichment import ContextReader, EXTRA_FEATURES, extend_features
from .resale_opportunities import WINNER_RUN, price_bucket, round_trip, time_bucket
from .resale_train import FEATURES, features, predict_bid


CENSUS = 'data/reports/resale-audit-census-20261202T044603Z'
VALIDATION_START = datetime(2026,11,30,tzinfo=timezone.utc).timestamp()
TEST_START = datetime(2026,12,1,tzinfo=timezone.utc).timestamp()


def summary(rows):
    if not rows:
        return dict(rows=0,contracts=0)
    nets=np.array([r['stress']['net'] for r in rows])
    groups=defaultdict(list)
    for row,net in zip(rows,nets):
        groups[row['ticker']].append(float(net))
    return dict(rows=len(rows),contracts=len(groups),win_fraction=float(np.mean(nets>1e-8)),
                mean_net=float(nets.mean()),net_sum=float(nets.sum()),
                net_sum_without_largest=float(nets.sum()-nets.max()),
                equal_contract_mean_net=float(np.mean([np.mean(v) for v in groups.values()])),
                uneconomical_exits=sum(not r['stress']['exit_economical'] for r in rows))


def partition(row):
    opened=row['close_time']-900
    if opened<VALIDATION_START:
        return 'train' if row['exit_at']<VALIDATION_START-900 else None
    if opened<TEST_START:
        return 'validation' if row['exit_at']<TEST_START-900 else None
    return 'historical_test'


def group_profile(rows,key):
    groups=defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    return {name:summary(values) for name,values in sorted(groups.items())}


def replay(rows,scores,cutoff):
    """Conditional complete-pair replay; cutoff fixed before looking at test."""
    decisions=defaultdict(list)
    for row,score in zip(rows,scores):
        if score>=cutoff and row['base'][2]<=.05+1e-10 and row['base'][1]+.01<1:
            decisions[(row['ticker'],row['minute'])].append((float(score),row))
    busy,chosen=defaultdict(float),[]
    for group in sorted(decisions.values(),key=lambda g:g[0][1]['decision_at']):
        _,row=max(group,key=lambda item:(item[0],item[1]['side']))
        if row['decision_at']<busy[row['ticker']]:
            continue
        chosen.append(row)
        # An uneconomical exit is not a fill: block until expiry.
        busy[row['ticker']]=row['exit_at'] if row['stress']['exit_economical'] else row['close_time']
    return summary(chosen)


def ranking(rows,scores,threshold):
    labels=np.array([r['stress']['net']>1e-8 for r in rows],dtype=int)
    scores=np.asarray(scores)
    selected=[r for r,s in zip(rows,scores) if s>=threshold]
    return dict(auc=float(roc_auc_score(labels,scores)) if len(set(labels))>1 else None,
                average_precision=float(average_precision_score(labels,scores)),
                base_win_fraction=float(labels.mean()),validation_90th_percentile_cutoff=float(threshold),
                selected_rows=summary(selected),conditional_nonoverlapping_replay=replay(rows,scores,threshold))


def run(root):
    root=Path(root)
    census=json.loads((root/CENSUS/'census.json').read_text())
    rows=json.loads((root/CENSUS/'opportunities.json').read_text())
    as_of=census['as_of']
    quotes=read_rows(root/'data/lead.sqlite3',
                    'SELECT * FROM quotes WHERE received_at<=? ORDER BY ticker,received_at,quote_at',(as_of,))
    books=defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    times={ticker:[q['received_at'] for q in book] for ticker,book in books.items()}
    forecasts=defaultdict(list)
    for record in read_rows(root/'data/paper.sqlite3','SELECT ticker,details FROM minute_forecasts WHERE cutoff<=?',(as_of,)):
        forecast=json.loads(record['details'])
        forecasts[record['ticker']].append(forecast)
    for history in forecasts.values():
        history.sort(key=lambda f:f['forecast_created_at'])
    forecast_times={ticker:[f['forecast_created_at'] for f in history] for ticker,history in forecasts.items()}
    reader=ContextReader(root/'data/research.sqlite3')
    contexts,failures={},Counter()
    prepared=[]
    try:
        for row in rows:
            ticker,at=row['ticker'],row['decision_at']
            close=row['entry_at']+row['seconds_left']
            position=bisect_right(forecast_times.get(ticker,[]),at)-1
            forecast=forecasts[ticker][position] if position>=0 else None
            if forecast and not 0<=at-forecast['forecast_created_at']<=60:
                forecast=None
            probability=forecast['p_yes'] if forecast else .5
            signal=dict(ticker=ticker,observed_at=at,confidence=probability,side='yes',close_time=close)
            vector=features(signal,row['side'],books[ticker],times[ticker])
            if vector is None:
                failures['missing_fresh_decision_quote']+=1
                continue
            row=dict(row,base=vector,features=vector,close_time=close,
                     seconds_left_at_decision=close-at,decision_ask=vector[1])
            row['partition']=partition(row)
            # Both outcomes share one causal context. No entry/exit prices
            # are passed to feature extraction; only quotes known at decision.
            key=(ticker,at)
            if key not in contexts:
                sample=dict(decision_at=at,close_time=close,cutoff=forecast['forecast_cutoff'] if forecast else None)
                try:
                    contexts[key]=reader.context(sample,forecast)
                except ValueError as exc:
                    contexts[key]=None
                    failures[str(exc)]+=1
            row['context']=contexts[key]
            if row['context'] is not None:
                row['features']=extend_features(row,row['context'])['features']
            prepared.append(row)
    finally:
        reader.database.close()
    profiles={}
    for phase in ('all','validation','historical_test'):
        part=[r for r in prepared if phase=='all' or r['partition']==phase]
        profiles[phase]=dict(all=summary(part),
            price=group_profile(part,lambda r:price_bucket(r['decision_ask'])),
            time=group_profile(part,lambda r:time_bucket(r['seconds_left_at_decision'])),
            price_time=group_profile(part,lambda r:price_bucket(r['decision_ask'])+' / '+time_bucket(r['seconds_left_at_decision'])))
    matched=[r for r in prepared if r['context'] is not None and r['partition']]
    parts={name:[r for r in matched if r['partition']==name] for name in ('train','validation','historical_test')}
    if any(len({r['ticker'] for r in part})<10 for part in parts.values()):
        raise ValueError('Insufficient comparable causal inputs per fixed chronological fold')
    pattern_profiles={}
    # Thresholds are simple fixed categories, not optimized against profit.
    buckets={
        'quote_30s':lambda r:'missing_history' if not r['base'][14] else 'up>2c' if r['base'][12]>.02 else 'down>2c' if r['base'][12]<-.02 else 'flat',
    }
    # Resolve feature positions by name to keep signed NO inputs consistent.
    names=FEATURES+EXTRA_FEATURES
    buckets['index_30s']=lambda r:('missing_history' if not r['features'][names.index('index_history_30')] else
                                  'with_contract' if r['features'][names.index('index_return_30')]>0 else 'against_or_flat')
    buckets['trade_pressure_30s']=lambda r:('buy_pressure' if r['features'][names.index('trade_pressure_30')]>.2 else
                                           'sell_pressure' if r['features'][names.index('trade_pressure_30')]<-.2 else 'balanced')
    buckets['index_probability_gap']=lambda r:('index_above_mid>5c' if r['features'][names.index('index_probability_minus_mid')]>.05 else
                                              'index_below_mid>5c' if r['features'][names.index('index_probability_minus_mid')]<-.05 else 'within_5c')
    for name,key in buckets.items():
        pattern_profiles[name]={phase:group_profile(part,key) for phase,part in parts.items()}
    train,validation,test=[parts[key] for key in ('train','validation','historical_test')]
    weights=Counter(r['ticker'] for r in train)
    weights=np.array([1/weights[r['ticker']] for r in train]);weights*=len(weights)/weights.sum()
    y=np.array([r['stress']['net']>1e-8 for r in train],dtype=int)
    results={}
    with threadpool_limits(limits=1):
        for name,columns in [('price_time_tree',[1,2,6]),('causal_inputs_tree',list(range(len(names))))]:
            model=DecisionTreeClassifier(max_depth=2,min_samples_leaf=150,random_state=17)
            matrix=lambda part:np.asarray([r['features'] for r in part])[:,columns]
            model.fit(matrix(train),y,sample_weight=weights)
            val_scores=model.predict_proba(matrix(validation))[:,1]
            test_scores=model.predict_proba(matrix(test))[:,1]
            threshold=float(np.quantile(val_scores,.9))
            results[name]=dict(validation=ranking(validation,val_scores,threshold),
                              historical_test=ranking(test,test_scores,threshold),
                              historical_test_brier=float(brier_score_loss([r['stress']['net']>1e-8 for r in test],test_scores)),
                              rules=export_text(model,feature_names=[names[c] for c in columns]),
                              leaves={phase:{str(leaf):summary([r for r,l in zip(part,model.apply(matrix(part))) if l==leaf])
                                             for leaf in np.unique(model.apply(matrix(part)))} for phase,part in parts.items()})
        artifact=joblib.load(root/WINNER_RUN/'models.joblib')
        for model_name in ('price_only_small_boosting','with_btc_flow_small_boosting'):
            model=artifact['models'][model_name]
            scores={}
            for phase,part in [('validation',validation),('historical_test',test)]:
                inputs=[dict(r,features=r['features'] if model_name.startswith('with_') else r['base']) for r in part]
                predicted=predict_bid(model,inputs)
                scores[phase]=[round_trip(r['base'][1],float(p))['net_per_contract'] if r['base'][1]+.01<1 else -10
                               for r,p in zip(part,predicted)]
            threshold=float(np.quantile(scores['validation'],.9))
            results[model_name]={phase:ranking(part,scores[phase],threshold) for phase,part in [('validation',validation),('historical_test',test)]}
            results[model_name]['historical_test_initial_2c_margin']=replay(test,scores['historical_test'],.02)
    directory=root/'data/reports'/('resale-patterns-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    directory.mkdir(parents=True,exist_ok=False)
    report=dict(as_of=as_of,source_census=CENSUS,created_at=time.time(),research_only=True,
                protocol='Fixed original enriched experiment dates: training before Nov30 UTC, validation Nov30, '
                         'historical test Dec1 onward. Whole contracts grouped by opening time, 15min label purge. '
                         'Two fixed depth2 diagnostic classification trees; no tuning. Validation90th percentile '
                         'sets selection threshold (ties can select more than10%). Saved regressors are unchanged. '
                         'Features only from records known at decision, before the delayed entry.',
                limitations=['Historical test was inspected previously; these are exploratory development results, not prospective evidence.',
                             'Rows, both outcomes and reentries are correlated. Contracts are counted separately.',
                             'Census anchors the first recorded quote each minute; a preceding minute settlement forecast '
                             'may be reused only if already known and <=60s old. Timing differs from original training signals.',
                             'Matched causal-input subset can differ from the complete census; compare models on the same subset.',
                             'Complete-pair availability is hindsight conditioning; missing quotes and depth are not repaired.',
                             'Uneconomical exits receive zero recovery bound and block until close in replay. No actual fills established.',
                             'Ranking replays use initial score thresholds, not the original policy delayed-price recheck; '
                             'they are conditional diagnostic selections, not an exact replication of the original trading recipe.',
                             'Tree scores are uncalibrated diagnostic probabilities, not deployed confidence or a profit guarantee.',
                             'Pattern tables are marginal associations, not causal effects; price/time can explain apparent flow effects.'],
                coverage=dict(census_rows=len(rows),prepared_rows=len(prepared),causal_matched_rows=len(matched),failures=dict(failures)),
                partitions={k:summary(v) for k,v in parts.items()},profiles=profiles,causal_patterns=pattern_profiles,models=results)
    (directory/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    print(json.dumps(dict(output=str(directory),coverage=report['coverage'],partitions=report['partitions'],
                          models={name:{phase:result[phase] for phase in ('validation','historical_test')} for name,result in results.items()}),indent=2))
    return directory


if __name__=='__main__':
    run(Path(__file__).resolve().parents[1])
