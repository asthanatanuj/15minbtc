"""A separate BRTI/queue forecaster. No broker orders or incumbent replacement.

The Gaussian final-average approximation is a baseline, not a claim that BTC
returns are Gaussian. Learned corrections can increase OR decrease confidence.
"""
from collections import Counter, defaultdict
import argparse
import json
import math
from pathlib import Path
import sqlite3
import time

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, ndtr
from threadpoolctl import threadpool_limits

from .features import FEATURE_NAMES
from .model import model_hash, write_json
from .profitability import read_rows
from .settlement_research import average_moments

SCHEMA = 'btc15-index-queue-v1'
NAMES = ('bias','index_score','index_spot_basis_vol',
         'flow10','return10_vol','flow30','return30_vol','flow60','return60_vol',
         'book_imbalance','microprice_vol','spread_vol',
         'queue_ofi10','queue_ofi30','queue_ofi60','top_queue_imbalance')
SIGMA_INDEX = FEATURE_NAMES.index('volatility_59_bps')
PURGE = 3600


class IndexQueueReader:
    def __init__(self,path):
        self.db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
        self.db.row_factory=sqlite3.Row

    def latest(self,source,as_of):
        row=self.db.execute('SELECT * FROM samples WHERE source=? AND event_at<=? AND available_at<=? '
            'ORDER BY event_at DESC,available_at DESC LIMIT 1',(source,as_of,as_of)).fetchone()
        if row is None or as_of-row['event_at']>5:
            raise ValueError('Missing fresh '+source)
        return {**dict(row),'payload':json.loads(row['payload'])}

    def integral(self,start,as_of):
        """Causal piecewise-constant observed index integral; never trailing avg_60s."""
        rows=self.db.execute("SELECT event_at,payload FROM samples WHERE source='brti' "
            'AND event_at>=? AND event_at<=? AND available_at<=? ORDER BY event_at',
            (start-2,as_of,as_of)).fetchall()
        points={r['event_at']:float(json.loads(r['payload'])['value']) for r in rows}
        before=[t for t in points if t<=start]
        if not before:raise ValueError('Missing settlement-window boundary')
        at=max(before);value=points[at];total=0.
        for nxt in sorted(t for t in points if t>start):
            if nxt-at>2.1:raise ValueError('Gap in observed settlement window')
            total+=value*(nxt-max(at,start));at=nxt;value=points[nxt]
        if as_of-at>2.1:raise ValueError('Incomplete observed settlement window')
        return total+value*(as_of-max(at,start))

    def snapshot(self,forecast,as_of):
        cutoff,end,created=(forecast[k] for k in ('forecast_cutoff','close_time','forecast_created_at'))
        if not cutoff<=created<=as_of<min(cutoff+60,end):
            raise ValueError('Need a current already-issued minute context')
        strike=float(forecast['target'])
        sigma_bps=float(forecast['feature_snapshot'][SIGMA_INDEX])
        if not math.isfinite(strike+sigma_bps) or strike<=0 or sigma_bps<=0:
            raise ValueError('Invalid strike or minute volatility')
        index=self.latest('brti',as_of);micro=self.latest('coinbase_micro',as_of)
        m=micro['payload'];spot=float(index['payload']['value']);remaining=end-as_of
        if m.get('coverage_60s')!=1:raise ValueError('Incomplete trade-flow coverage')
        integral=self.integral(end-60,as_of) if remaining<60 else None
        mean,variance=average_moments(spot,spot*sigma_bps/10000/math.sqrt(60),remaining,
                                      observed_integral=integral)
        if variance<=0:raise ValueError('No unsettled variance')
        p=float(np.clip(ndtr((mean-strike)/math.sqrt(variance)),1e-6,1-1e-6))
        offset=float(np.clip(math.log(p/(1-p)),-6,6))
        queue=bool(m.get('bbo_ofi_schema')==1 and all(m.get(f'bbo_ofi_coverage_{n}s')==1 for n in (10,30,60)))
        vector=[1.,offset/4,math.log(spot/m['mid'])*10000/sigma_bps]
        for n in (10,30,60):vector.extend([m[f'flow_imbalance_{n}s'],m[f'return_{n}s_bps']/sigma_bps])
        vector.extend([m['book_imbalance_10'],m['microprice_offset_bps']/sigma_bps,m['spread_bps']/sigma_bps])
        vector.extend(math.tanh(m[f'bbo_ofi_{n}s_depth_units']/10) if queue else 0. for n in (10,30,60))
        bid,ask=(m.get('best_bid_size_btc',0),m.get('best_ask_size_btc',0))
        vector.append((bid-ask)/(bid+ask) if queue and bid+ask>0 else 0.)
        if len(vector)!=len(NAMES) or not np.isfinite(vector).all():raise ValueError('Invalid index/queue inputs')
        return {'schema':SCHEMA,'as_of':as_of,'offset':offset,'features':np.clip(vector,-4,4).tolist(),
            'queue_available':queue,'index_at':index['event_at'],'index_available_at':index['available_at'],
            'micro_at':micro['event_at'],'micro_available_at':micro['available_at'],
            'partial_settlement_window':remaining<60}

    def close(self):self.db.close()


def predict(model,snapshot):
    if snapshot.get('schema')!=SCHEMA or model.get('schema')!=SCHEMA or model.get('feature_names')!=list(NAMES):
        raise ValueError('Index/queue feature schema mismatch')
    weights=model['coefficients'] if snapshot['queue_available'] else model['pretrained_coefficients']
    temperature=model['temperature'] if snapshot['queue_available'] else 1.
    x=np.asarray(snapshot['features'],dtype=float)
    if x.shape!=(len(NAMES),) or not np.isfinite(x).all():raise ValueError('Invalid index/queue vector')
    correction=float(np.clip(x@weights,-2,2))
    return float(expit((snapshot['offset']+correction)/temperature))


def fit(rows,prior):
    X=np.array([r['snapshot']['features'] for r in rows]);y=np.array([r['actual_yes'] for r in rows])
    offset=np.array([r['snapshot']['offset'] for r in rows]);prior=np.asarray(prior)
    if len(set(y))<2:raise ValueError('Both outcomes required for fitting')
    counts=Counter(r['ticker'] for r in rows);weights=np.array([1/counts[r['ticker']] for r in rows])
    def objective(w):
        z=offset+X@w;delta=w-prior
        return (float(np.sum(weights*(np.logaddexp(0,z)-y*z))+10*(delta@delta)),
                X.T@(weights*(expit(z)-y))+20*delta)
    with threadpool_limits(limits=2):
        result=minimize(objective,prior,jac=True,method='L-BFGS-B',options={'maxiter':400})
    if not result.success:raise ValueError('Index/queue fit did not converge')
    return result.x.tolist()


def score(rows,probabilities):
    groups=defaultdict(list);first={}
    for row,p in zip(rows,probabilities):
        y=row['actual_yes'];groups[row['ticker']].append((float((p-y)**2),int((p>=.5)==bool(y))))
        if max(p,1-p)>=.8:first.setdefault(row['ticker'],int((p>=.5)==bool(y)))
    return {'markets':len(groups),'minute_forecasts':len(rows),
        'equal_market_brier':float(np.mean([np.mean([v[0] for v in g]) for g in groups.values()])),
        'minute_accuracy':sum(v[1] for g in groups.values() for v in g)/len(rows),
        'first_80_markets':len(first),'first_80_correct':sum(first.values())}


def train(root,output):
    output.mkdir(parents=True,exist_ok=True);as_of=time.time()
    write_json(output/'plan.json',{'created_at':as_of,'schema':SCHEMA,'features':NAMES,
        'model':'Gaussian final BRTI average log-odds plus bounded regularized index/trade/queue correction',
        'pretrain':'Older index/trade observations; queue correction adapts on newer full-coverage queue era',
        'split':'Queue-era 60/20/20 distinct contracts; one-hour purges before calibration and test',
        'penalty':20,'temperatures':[1.,1.25,1.5,2.],'selection':'Calibration Brier; final test not used for selection',
        'publication':'Separate experimental model only; never replace the frozen incumbent',
        'limitation':'Historical reconstruction/reused dates, small queue-era outcome count; not prospective evidence'})
    forecasts=[json.loads(r['details']) for r in read_rows(root/'data/paper.sqlite3','SELECT details FROM minute_forecasts ORDER BY cutoff')]
    labels={r['ticker']:r for r in read_rows(root/'data/feedback.sqlite3','SELECT ticker,close_time,actual_yes,confirmed_at FROM outcomes')
            if r['actual_yes'] in (0,1) and r['close_time']<=r['confirmed_at']<=as_of}
    strikes={r['ticker']:json.loads(r['raw']).get('floor_strike') for r in read_rows(root/'data/history.sqlite3','SELECT ticker,raw FROM markets')}
    reader=IndexQueueReader(root/'data/research.sqlite3');rows=[];rejected=Counter()
    try:
        for f in forecasts:
            label=labels.get(f['ticker'])
            if not f['ticker'].startswith('KXBTC15M-') or not label or label['close_time']!=f['close_time']:continue
            if not f.get('target'):f['target']=strikes.get(f['ticker'])
            try:snapshot=reader.snapshot(f,f['forecast_created_at'])
            except (ValueError,KeyError,TypeError):rejected['missing_or_incomplete_context']+=1;continue
            rows.append({'ticker':f['ticker'],'cutoff':f['forecast_cutoff'],'close_time':f['close_time'],
                'actual_yes':label['actual_yes'],'snapshot':snapshot,'baseline_p':f['p_yes'],
                'baseline_model_id':f['model_id'],'confirmed_at':label['confirmed_at']})
            if len(rows)%1000==0:print(f'Built {len(rows)} causal index/flow snapshots',flush=True)
    finally:reader.close()
    queue=[r for r in rows if r['snapshot']['queue_available']]
    ends={r['ticker']:r['close_time'] for r in queue};tickers=sorted(ends,key=ends.get)
    if len(tickers)<40:raise ValueError(f'Need 40 distinct queue-era contracts; observed {len(tickers)}')
    cal_start,test_start=(ends[tickers[int(len(tickers)*f)]] for f in (.6,.8))
    cal_cutoff=min(r['cutoff'] for r in queue if r['close_time']>=cal_start)
    test_cutoff=min(r['cutoff'] for r in queue if r['close_time']>=test_start)
    train_start=min(r['cutoff'] for r in queue)
    older=[r for r in rows if r['close_time']<train_start-PURGE]
    fitting=[r for r in queue if r['close_time']<cal_cutoff-PURGE]
    calibration=[r for r in queue if cal_start<=r['close_time']<test_cutoff-PURGE]
    test=[r for r in queue if r['close_time']>=test_start]
    for name,group,minimum in (('pretraining',older,30),('fitting',fitting,15),('calibration',calibration,4),('test',test,8)):
        if len({r['ticker'] for r in group})<minimum:raise ValueError('Insufficient distinct contracts in '+name)
    prior=fit(older,np.zeros(len(NAMES)));weights=fit(fitting,prior)
    model={'kind':'index_queue_logistic','schema':SCHEMA,'feature_names':list(NAMES),
        'coefficients':weights,'pretrained_coefficients':prior,'temperature':1.,'research_only':True,
        'created_at':time.time(),'latest_label_confirmation':max(r['confirmed_at'] for r in rows),
        'training_latest_settlement':max(r['close_time'] for r in fitting),'maximum_feature_lookback_seconds':3600}
    temperatures=[]
    for temperature in (1.,1.25,1.5,2.):
        result=score(calibration,[predict({**model,'temperature':temperature},r['snapshot']) for r in calibration])
        temperatures.append({'temperature':temperature,**result})
    model['temperature']=min(temperatures,key=lambda r:(r['equal_market_brier'],r['temperature']))['temperature']
    model['model_id']=model_hash(model)
    probabilities=[predict(model,r['snapshot']) for r in test]
    report={'created_at':time.time(),'model_id':model['model_id'],'queue_era_markets':len(tickers),
        'partitions':{name:{'markets':len({r['ticker'] for r in g}),'minute_forecasts':len(g),
            'first_decision':min(r['cutoff'] for r in g),'last_settlement':max(r['close_time'] for r in g)}
            for name,g in [('pretraining',older),('fitting',fitting),('calibration',calibration),('test',test)]},
        'calibration_options':temperatures,'selected_temperature':model['temperature'],
        'test':{'index_queue':score(test,probabilities),
                'issued_model':score(test,[r['baseline_p'] for r in test]),
                'gaussian_index_average':score(test,[float(expit(r['snapshot']['offset'])) for r in test])},
        'queue_coefficients':dict(zip(NAMES[-4:],weights[-4:])),
        'test_baseline_model_ids':dict(Counter(r['baseline_model_id'] for r in test)),
        'fraction_predictions_different_from_issued':sum(abs(p-r['baseline_p'])>1e-6 for p,r in zip(probabilities,test))/len(test),
        'rejected':dict(rejected),'promoted_to_main':False,'independent_prospective_evidence':False}
    write_json(output/'model.json',model);write_json(output/'report.json',report)
    write_json(output/'test_predictions.json',[{'ticker':r['ticker'],'cutoff':r['cutoff'],'actual_yes':r['actual_yes'],
        'p_yes':p,'issued_p_yes':r['baseline_p']} for p,r in zip(probabilities,test)])
    return model,report


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    model,report=train(Path(__file__).resolve().parents[1],args.output)
    print(json.dumps(report,indent=2))
