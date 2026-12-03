"""Separate underlying-gold futures direction models. No BTC or contract inputs."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import joblib
import numpy as np
import requests
from scipy.optimize import minimize_scalar
from scipy.special import softmax
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss
from threadpoolctl import threadpool_limits

from .contract_direction import probabilities
from .resale_horizons import protected


NAMES=[f'return_{h}m_bps' for h in (1,2,3,5,15,30,60,180)]
NAMES += ['volatility_15m','volatility_60m','volatility_180m','range_15m','range_60m',
          'body_bps','upper_wick_bps','lower_wick_bps','log_volume','relative_volume_30m','hour_sin','hour_cos']


def download(root):
    end=int(time.time())//86400*86400;path=root/'data/external_gold'/f'GC-minute-{end}.json'
    if path.exists():return json.loads(path.read_text())
    def fetch(offset):
        start=end-(offset+7)*86400;stop=end-offset*86400
        try:
            response=requests.get('https://query1.finance.yahoo.com/v8/finance/chart/GC=F',
                params=dict(interval='1m',period1=start,period2=stop),headers={'User-Agent':'Mozilla/5.0'},timeout=15)
            response.raise_for_status();payload=response.json()['chart']['result'][0]
            bars=payload['indicators']['quote'][0];rows=[]
            for i,at in enumerate(payload.get('timestamp',[])):
                values=[bars[k][i] for k in ('open','high','low','close','volume')]
                if any(v is None for v in values) or at+60>end:continue
                o,h,l,c,v=map(float,values)
                if not all(np.isfinite([o,h,l,c,v])) or not 0<l<=min(o,c)<=max(o,c)<=h or v<0:continue
                rows.append(dict(at=int(at)+60,open=o,high=h,low=l,close=c,volume=v))
            return rows,None
        except (requests.RequestException,ValueError,TypeError,KeyError,IndexError) as exc:
            return [],dict(start=start,end=stop,error=str(exc)[:160])
    results=list(ThreadPoolExecutor(max_workers=2).map(fetch,(0,7,14,21)))
    rows={r['at']:r for batch,_ in results for r in batch}
    data=dict(symbol='GC=F',instrument='COMEX gold futures (Yahoo Finance continuous front-month proxy)',
        source='https://query1.finance.yahoo.com/v8/finance/chart/GC=F',fetched_at=time.time(),
        errors=[error for _,error in results if error],bars=sorted(rows.values(),key=lambda r:r['at']))
    if len(rows)<5000:raise ValueError('Insufficient valid gold futures minute data: '+str(data['errors']))
    path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(data),encoding='utf-8')
    return data


def feature_vector(bars):
    """Only the supplied 181 completed consecutive minute bars are inspected."""
    if len(bars)!=181 or any(b['at']-a['at']!=60 for a,b in zip(bars,bars[1:])):
        raise ValueError('Need181 consecutive completed gold bars')
    closes=np.array([r['close'] for r in bars]);last=bars[-1];price=closes[-1]
    returns=np.diff(np.log(closes))*10000
    result=[float(np.log(price/closes[-h-1])*10000) for h in (1,2,3,5,15,30,60,180)]
    result += [float(np.std(returns[-h:])) for h in (15,60,180)]
    result += [(max(r['high'] for r in bars[-h:])-min(r['low'] for r in bars[-h:]))/price*10000 for h in (15,60)]
    volumes=[r['volume'] for r in bars[-31:-1]]
    hour=(last['at']%86400)/3600
    result += [(last['close']-last['open'])/price*10000,
               (last['high']-max(last['close'],last['open']))/price*10000,
               (min(last['close'],last['open'])-last['low'])/price*10000,
               np.log1p(last['volume']),last['volume']/(np.mean(volumes)+1),
               np.sin(2*np.pi*hour/24),np.cos(2*np.pi*hour/24)]
    return list(map(float,result))


def samples(bars):
    future={r['at']:r['close'] for r in bars};rows=[]
    for i in range(180,len(bars)):
        window=bars[i-180:i+1]
        if window[-1]['at']-window[0]['at']!=180*60:continue
        current=bars[i];labels={}
        for hold in (120,180):
            if current['at']+hold in future:
                change=future[current['at']+hold]-current['close']
                labels[hold]=2 if change>1e-8 else 0 if change< -1e-8 else 1
        if labels:rows.append(dict(at=current['at'],features=feature_vector(window),labels=labels))
    return rows


def train(root):
    before=protected(root);data=download(root);rows=samples(data['bars'])
    days=sorted({r['at']//86400 for r in rows})
    if len(days)<5:raise ValueError('Need at least five eligible gold trading dates')
    validation=days[int(len(days)*.6)]*86400;test=days[int(len(days)*.8)]*86400
    parts={name:[r for r in rows if (r['at']<validation and r['at']+180<validation-180 if name=='train' else
            validation<=r['at']<test and r['at']+180<test-180 if name=='validation' else r['at']>=test)]
            for name in ('train','validation','historical_test')}
    models={};report={}
    with threadpool_limits(limits=1):
        for hold in (120,180):
            known={name:[r for r in part if hold in r['labels']] for name,part in parts.items()}
            matrix=lambda rs:np.array([r['features'] for r in rs])
            labels=lambda rs:np.array([r['labels'][hold] for r in rs])
            training=known['train'];y=labels(training);counts=Counter(r['at']//86400 for r in training)
            weights=np.array([1/counts[r['at']//86400] for r in training]);weights*=len(weights)/weights.sum()
            model=HistGradientBoostingClassifier(max_iter=100,max_depth=3,min_samples_leaf=80,
                l2_regularization=1,early_stopping=False,random_state=17)
            model.fit(matrix(training),y,sample_weight=weights)
            val_y=labels(known['validation']);val_p=probabilities(model,matrix(known['validation']))
            temperature=float(minimize_scalar(lambda t:log_loss(val_y,softmax(np.log(np.maximum(val_p,1e-12))/t,axis=1),labels=[0,1,2]),bounds=(1,5),method='bounded').x)
            prior=np.bincount(y,weights=weights,minlength=3)+1;prior/=prior.sum()
            result={}
            for phase,part in known.items():
                truth=labels(part);p=probabilities(model,matrix(part),temperature)
                momentum=np.array([2 if r['features'][0]>0 else 0 if r['features'][0]<0 else 1 for r in part])
                confident=p.max(axis=1)>=.8
                result[phase]=dict(rows=len(part),days=len({r['at']//86400 for r in part}),
                    accuracy=float(np.mean(p.argmax(axis=1)==truth)),majority_baseline=float(np.mean(truth==prior.argmax())),
                    momentum_baseline=float(np.mean(truth==momentum)),log_loss=float(log_loss(truth,p,labels=[0,1,2])),
                    prior_log_loss=float(log_loss(truth,np.tile(prior,(len(truth),1)),labels=[0,1,2])),
                    predictions_above80=int(confident.sum()),accuracy_above80=float(np.mean(p.argmax(axis=1)[confident]==truth[confident])) if confident.any() else None)
            models[hold]=dict(classifier=model,temperature=temperature);report[str(hold)]=result
    unchanged=protected(root)==before
    if not unchanged:raise ValueError('Protected trial files changed')
    directory=root/'artifacts/gold_movement_runs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ');directory.mkdir(parents=True)
    result=dict(created_at=time.time(),instrument=data['instrument'],symbol=data['symbol'],source=data['source'],
        bars=len(data['bars']),samples=len(rows),download_errors=data['errors'],feature_names=NAMES,
        first_bar_utc=datetime.fromtimestamp(data['bars'][0]['at'],timezone.utc).isoformat(),
        last_bar_utc=datetime.fromtimestamp(data['bars'][-1]['at'],timezone.utc).isoformat(),
        validation_start_utc=datetime.fromtimestamp(validation,timezone.utc).isoformat(),test_start_utc=datetime.fromtimestamp(test,timezone.utc).isoformat(),
        research_only=True,deployed=False,protected_files_unchanged=unchanged,results=report,
        protocol='Separate2/3-minute underlying gold futures UP/FLAT/DOWN classifiers, only completed gold OHLCV '
                 'and time-of-day features; 1m through3h context. No BTC or prediction-contract data. '
                 'Chronological60/20/20 by UTC trading date, six-minute boundary exclusion, '
                 'equal-date training weights, fixed estimators; validation-only temperature softening.',
        limitations=['GC=F is a continuous gold futures proxy, not spot gold or the Pyth settlement index.',
            'Front-month rolls can affect prices. Missing minutes/session breaks are not interpolated.',
            'Yahoo historical bars are not a real-time executable feed; bar publication latency is not verified.',
            'Direction accuracy does not measure contract resale profitability. No contract trades or profit claims are made.',
            'Overlapping minute outcomes are correlated. No model or display/trading pointer was changed.'])
    (directory/'report.json').write_text(json.dumps(result,indent=2,allow_nan=False),encoding='utf-8')
    joblib.dump(dict(models=models,feature_names=NAMES,report=result),directory/'models.joblib')
    print(json.dumps(dict(output=str(directory),bars=result['bars'],samples=result['samples'],range=[result['first_bar_utc'],result['last_bar_utc']],errors=data['errors'],
        test={h:v['historical_test'] for h,v in report.items()}),indent=2))
    return directory


if __name__=='__main__':
    train(Path(__file__).resolve().parents[1])
