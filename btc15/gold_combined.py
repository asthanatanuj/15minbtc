"""Matched-cohort gold movement + contract model versus contract-only control."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import joblib
import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import ndtr, softmax
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss
from threadpoolctl import threadpool_limits

from .contract_direction import direction, probabilities
from .gold_compare import NAMES as CONTRACT_NAMES, policy, samples
from .gold_movement import NAMES as GOLD_NAMES, feature_vector
from .resale_horizons import protected

EXTRA_NAMES=['proxy_gold_move_since_open_bps','proxy_distance_vol_units',
             'proxy_settlement_probability','proxy_probability_minus_mid','gold_age_seconds']


def gold_context(row,by_time):
    """Use only completed bars through decision-60s; never fill session gaps."""
    at=row['decision_at'];last=at-60;opened=row['close_time']-900
    window=[by_time.get(last-offset*60) for offset in range(180,-1,-1)]
    if any(bar is None for bar in window):raise ValueError('missing_contiguous_gold_history')
    anchor=by_time.get(opened)
    if anchor is None or anchor['at']>last:raise ValueError('missing_gold_at_contract_open')
    result=feature_vector(window);sign=1 if row['side']=='yes' else -1
    for i in list(range(8))+[13]:result[i]*=sign
    if sign<0:result[14],result[15]=result[15],result[14]
    move=float(np.log(window[-1]['close']/anchor['close'])*10000)
    sigma=max(result[GOLD_NAMES.index('volatility_15m')],1e-6)
    distance=move/(sigma*np.sqrt((row['close_time']-last)/60))
    probability=float(ndtr(sign*distance))
    return result+[sign*move,sign*distance,probability,probability-row['features'][3],at-last]


def run(root):
    before=protected(root)
    contracts=json.loads((root/'data/external_contract_history/gold-btc-matched-14days.json').read_text())
    gold=json.loads((root/'data/external_gold/GC-minute-1796169600.json').read_text())
    by_time={r['at']:r for r in gold['bars']};models={};results={};coverage={}
    with threadpool_limits(limits=1):
        for hold in (120,180):
            original=samples(contracts['markets']['gold'],hold);matched=[];failures=Counter()
            for row in original:
                try:
                    extra=gold_context(row,by_time)
                except ValueError as exc:
                    failures[str(exc)]+=1;continue
                matched.append(dict(row,contract_features=list(row['features']),features=row['features']+extra))
            coverage[str(hold)]=dict(original_rows=len(original),matched_rows=len(matched),excluded=dict(failures))
            parts={phase:[r for r in matched if r['partition']==phase] for phase in ('train','validation','historical_test')}
            known={phase:[r for r in part if r['delta'] is not None] for phase,part in parts.items()}
            if any(len({r['ticker'] for r in part})<10 for part in known.values()):
                raise ValueError('Insufficient matched gold data across fixed chronological partitions')
            results[str(hold)]={}
            for variant in ('contract_only','gold_and_contract'):
                matrix=lambda rs:np.array([r['contract_features'] if variant=='contract_only' else r['features'] for r in rs])
                training=known['train'];y=np.array([direction(r['delta']) for r in training])
                counts=Counter(r['ticker'] for r in training);weights=np.array([1/counts[r['ticker']] for r in training]);weights*=len(weights)/weights.sum()
                classifier=HistGradientBoostingClassifier(max_iter=100,max_depth=3,min_samples_leaf=80,
                    l2_regularization=1,early_stopping=False,random_state=17)
                classifier.fit(matrix(training),y,sample_weight=weights)
                val_y=[direction(r['delta']) for r in known['validation']]
                val_p=probabilities(classifier,matrix(known['validation']))
                temperature=float(minimize_scalar(lambda t:log_loss(val_y,softmax(np.log(np.maximum(val_p,1e-12))/t,axis=1),labels=[0,1,2]),bounds=(1,5),method='bounded').x)
                prior=np.bincount(y,weights=weights,minlength=3)+1;prior/=prior.sum()
                phases={}
                for phase in ('validation','historical_test'):
                    part=parts[phase];observed=known[phase];truth=np.array([direction(r['delta']) for r in observed])
                    p=probabilities(classifier,matrix(observed),temperature)
                    momentum=np.array([direction(r['features'][5]) if r['features'][6] else int(prior.argmax()) for r in observed])
                    predictions=probabilities(classifier,matrix(part),temperature)
                    phases[phase]=dict(rows=len(observed),contracts=len({r['ticker'] for r in observed}),missing_labels=len(part)-len(observed),
                        accuracy=float(np.mean(p.argmax(axis=1)==truth)),majority_baseline_accuracy=float(np.mean(truth==prior.argmax())),
                        momentum_baseline_accuracy=float(np.mean(truth==momentum)),log_loss=float(log_loss(truth,p,labels=[0,1,2])),
                        prior_log_loss=float(log_loss(truth,np.tile(prior,(len(truth),1)),labels=[0,1,2])),
                        up_80_policy=policy(part,predictions,.8),up_50_policy=policy(part,predictions,.5),
                        up_80_delayed_entry_stress=policy(part,predictions,.8,delay=True))
                results[str(hold)][variant]=dict(temperature=temperature,training_rows=len(training),training_contracts=len(counts),**phases)
                models[(hold,variant)]=dict(classifier=classifier,temperature=temperature)
    if protected(root)!=before:raise ValueError('Protected trial/configuration files changed')
    directory=root/'data/reports'/('gold-combined-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'));directory.mkdir(parents=True)
    report=dict(created_at=time.time(),research_only=True,deployed=False,protected_files_unchanged=True,
        gold_source=gold['instrument'],gold_bar_range=[gold['bars'][0]['at'],gold['bars'][-1]['at']],
        feature_names=CONTRACT_NAMES+['gold_'+name for name in GOLD_NAMES]+EXTRA_NAMES,
        coverage=coverage,results=results,
        protocol='Paired contract-only and combined gold/contract classifiers on identical causal-input-available rows. '
            'Gold features use181 consecutive completed minute bars through decision-60s, signed for selected outcome; '
            'proxy movement since the contract opened, volatility normalization, time remaining and quote/proxy gap. '
            'Train before Nov30 UTC; validation Nov30 only calibrates temperature; historical test Dec1 onward; '
            'whole-contract folds and15min purge. Identical fixed estimators, no hyperparameter search. '
            'Primary policy UP score>=80%; fixed50% comparison and60s delayed-entry stress reported separately. '
            '$10 whole-contract entries, ask-to-bid execution, <=5c spread, Gold commission,1c exchange fee and1c slippage per leg.',
        limitations=['Underlying is COMEX gold futures GC=F, not the exact Pyth settlement index. '
            'Distance/probability features are explicitly futures-return proxies anchored at market open; no raw futures level is mislabeled as Pyth gold.',
            'Missing sessions/history are excluded from both models equally. This changes the cohort versus earlier broad gold results.',
            'Historical completed-candle dissemination latency is unknown; one-minute lag is conservative but not proof of availability.',
            'Minute bars do not prove live fills or depth; same-close entry is optimistic even with slippage. '
            'Delayed stress uses the original forecast exit time, so its remaining holding period is shorter.',
            'Missing/uneconomical exits receive zero recovery and block until close; fee exchange charge is the common upper-bound assumption.',
            'Already inspected dates, one validation day, correlated outcome/minute samples, no funded profitability or forward-validation claim.',
            'No model or policy selected by test results. No-trade baseline profit is zero.'],no_trade_baseline_net=0)
    (directory/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    joblib.dump(dict(models=models,feature_names=report['feature_names']),directory/'research_models.joblib')
    compact={h:{v:{phase:dict(accuracy=r[phase]['accuracy'],log_loss=r[phase]['log_loss'],
        rows=r[phase]['rows'],contracts=r[phase]['contracts'],
        policies={p:{k:x for k,x in r[phase][p].items() if k!='trades'} for p in ('up_80_policy','up_50_policy','up_80_delayed_entry_stress')})
        for phase in ('validation','historical_test')} for v,r in variants.items()} for h,variants in results.items()}
    print(json.dumps(dict(output=str(directory),coverage=coverage,results=compact),indent=2))
    return directory


if __name__=='__main__':
    run(Path(__file__).resolve().parents[1])
