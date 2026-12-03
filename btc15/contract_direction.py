"""Offline contract-bid direction training and isolated historical data cache."""
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import joblib
import numpy as np
import requests
from scipy.optimize import minimize_scalar
from scipy.special import softmax
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.metrics import accuracy_score, log_loss
from threadpoolctl import threadpool_limits

from .resale_check import first_quote, read_rows, valid_quote
from .resale_enrichment import EXTRA_FEATURES
from .resale_horizons import prepare, protected
from .resale_patterns import partition, VALIDATION_START
from .resale_train import FEATURES, features


HORIZONS=(120,180)
NAMES=FEATURES+EXTRA_FEATURES+['has_live_context','has_settlement_forecast','candle_history']
POINTER='artifacts/contract_direction_display.json'
CLASS_NAMES=['DOWN','FLAT','UP']


def direction(delta):
    return 2 if delta>.0005 else 0 if delta<-.0005 else 1


def probabilities(model,matrix,temperature=1):
    raw=np.full((len(matrix),3),1e-12)
    raw[:,model.classes_.astype(int)]=model.predict_proba(matrix)
    return softmax(np.log(np.maximum(raw,1e-12))/temperature,axis=1)


def historical_cache(root):
    """Bounded public candle requests, cached; no account or credential access."""
    end=1795622400  # Before the original local quote collection begins.
    start=end-14*86400
    path=root/'data/external_contract_history/kalshi-14days-before-20261125.json'
    if path.exists():
        cached=json.loads(path.read_text())
        if cached['markets']:
            return cached
    markets=read_rows(root/'data/history.sqlite3',
                      'SELECT ticker,close_time FROM markets WHERE close_time>? AND close_time<=? ORDER BY close_time',(start,end))
    by_day=defaultdict(list)
    for market in markets:
        if market['ticker'].startswith('KXBTC15M-'):
            by_day[int((market['close_time']-1)//86400)].append(market)
    result=dict(source='https://docs.kalshi.com/api-reference/market/batch-get-market-candlesticks',
                fetched_at=time.time(),markets=[],errors=[],period_interval=1)
    with requests.Session() as session:
        batches=[(day,markets[i:i+16]) for day,markets in sorted(by_day.items()) for i in range(0,len(markets),16)]
        for day,batch in batches:
            try:
                response=session.get('https://external-api.kalshi.com/trade-api/v2/markets/candlesticks',
                    params=dict(market_tickers=','.join(m['ticker'] for m in batch[:96]),
                                start_ts=min(m['close_time'] for m in batch)-900,
                                end_ts=max(m['close_time'] for m in batch),period_interval=1),timeout=12)
                response.raise_for_status();payload=response.json()
                closes={m['ticker']:m['close_time'] for m in batch}
                for market in payload.get('markets',[]):
                    ticker=market.get('market_ticker')
                    if ticker in closes:
                        result['markets'].append(dict(ticker=ticker,close_time=closes[ticker],candlesticks=market['candlesticks']))
            except (requests.RequestException,ValueError,KeyError) as exc:
                result['errors'].append(dict(day=day,error=type(exc).__name__,detail=str(exc)[:100]))
            time.sleep(.08)
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(result),encoding='utf-8')
    return result


def candle_rows(history):
    result=[]
    for market in history['markets']:
        quotes=[]
        for candle in market['candlesticks']:
            try:
                bid=float(candle['yes_bid']['close_dollars']);ask=float(candle['yes_ask']['close_dollars'])
                at=candle['end_period_ts']
                q=dict(ticker=market['ticker'],quote_at=at,received_at=at,yes_bid=bid,yes_ask=ask,no_bid=1-ask,no_ask=1-bid)
                if valid_quote(q) and market['close_time']-900<at<market['close_time']:
                    quotes.append(q)
            except (KeyError,TypeError,ValueError):
                continue
        quotes.sort(key=lambda q:q['quote_at']);times=[q['quote_at'] for q in quotes];by_time={q['quote_at']:q for q in quotes}
        for quote in quotes:
            at=quote['quote_at']
            for side in ('yes','no'):
                signal=dict(observed_at=at,side='yes',confidence=.5,close_time=market['close_time'])
                vector=features(signal,side,quotes,times)
                labels={h:(by_time[at+h][side+'_bid']-quote[side+'_bid']) if at+h in by_time else None for h in HORIZONS}
                if any(v is not None for v in labels.values()):
                    result.append(dict(ticker=market['ticker'],decision_at=at,partition='train',
                        features=vector+[0]*len(EXTRA_FEATURES)+[0,0,1],deltas=labels,source='kalshi_candles'))
    return result


def local_rows(root,as_of):
    books=defaultdict(list)
    for quote in read_rows(root/'data/lead.sqlite3','SELECT * FROM quotes WHERE received_at<=? ORDER BY ticker,received_at,quote_at',(as_of,)):
        books[quote['ticker']].append(quote)
    closes={m['ticker']:m['close_time'] for m in read_rows(root/'data/history.sqlite3','SELECT ticker,close_time FROM markets')}
    rows=[]
    for ticker,book in books.items():
        if ticker not in closes:
            continue
        close=closes[ticker];times=[q['received_at'] for q in book];anchors={}
        for q in book:
            if valid_quote(q):
                anchors.setdefault(int(q['received_at']//60),q)
        for anchor in anchors.values():
            at=anchor['received_at'];labels={};label_times=[]
            for hold in HORIZONS:
                if at+hold+10>=close or at+hold+10>as_of:
                    continue
                future=first_quote(book,times,at+hold,at+hold+10)
                labels[hold]=future
                label_times.append(future['received_at'] if future else close)
            if not labels:
                continue
            for side in ('yes','no'):
                row=dict(ticker=ticker,side=side,decision_at=at,close_time=close,exit_at=max(label_times),
                         deltas={h:(q[side+'_bid']-anchor[side+'_bid']) if q else None for h,q in labels.items()},
                         source='recorded_robinhood')
                row['partition']=partition(row)
                if row['partition']:
                    rows.append(row)
    prepared,failures=prepare(root,rows,as_of)
    for row in prepared:
        row['features'] += [1,1,0]
    return prepared,failures


def metrics(rows,model,temperature,hold,prior):
    known=[r for r in rows if r['deltas'].get(hold) is not None]
    x=np.array([r['features'] for r in known]);y=np.array([direction(r['deltas'][hold]) for r in known])
    p=probabilities(model,x,temperature);base=np.tile(prior,(len(y),1))
    momentum=np.array([direction(r['features'][12]) if r['features'][14] else int(np.argmax(prior)) for r in known])
    return dict(rows=len(known),contracts=len({r['ticker'] for r in known}),
        missing_or_ineligible_rows=len(rows)-len(known),accuracy=float(accuracy_score(y,p.argmax(axis=1))),
        majority_baseline_accuracy=float(np.mean(y==np.argmax(prior))),
        momentum_baseline_accuracy=float(np.mean(y==momentum)),log_loss=float(log_loss(y,p,labels=[0,1,2])),
        prior_log_loss=float(log_loss(y,base,labels=[0,1,2])),
        class_counts=dict(Counter(CLASS_NAMES[i] for i in y)),
        above_80_count=int((p.max(axis=1)>=.8).sum()),
        above_80_accuracy=float(np.mean(y[p.max(axis=1)>=.8]==p.argmax(axis=1)[p.max(axis=1)>=.8])) if (p.max(axis=1)>=.8).any() else None)


def train(root):
    before=protected(root);as_of=time.time()
    history=historical_cache(root);external=candle_rows(history);local,failures=local_rows(root,as_of)
    parts={name:[r for r in local if r['partition']==name] for name in ('train','validation','historical_test')}
    reports={};models={}
    with threadpool_limits(limits=1):
        for hold in HORIZONS:
            validation=[r for r in parts['validation'] if r['deltas'].get(hold) is not None]
            val_x=np.array([r['features'] for r in validation]);val_y=np.array([direction(r['deltas'][hold]) for r in validation])
            candidates={};fitted={}
            for variant in ('local_only','with_history'):
                training=[r for r in parts['train']+(external if variant=='with_history' else []) if r['deltas'].get(hold) is not None]
                x=np.array([r['features'] for r in training]);y=np.array([direction(r['deltas'][hold]) for r in training])
                counts=Counter(r['ticker'] for r in training)
                weights=np.array([1/counts[r['ticker']] for r in training]);weights*=len(weights)/weights.sum()
                model=HistGradientBoostingClassifier(max_iter=100,max_depth=3,min_samples_leaf=80,l2_regularization=1,early_stopping=False,random_state=17)
                model.fit(x,y,sample_weight=weights)
                raw=probabilities(model,val_x)
                objective=lambda t:log_loss(val_y,softmax(np.log(np.maximum(raw,1e-12))/t,axis=1),labels=[0,1,2])
                temperature=float(minimize_scalar(objective,bounds=(1,5),method='bounded').x)
                prior=np.bincount(y,weights=weights,minlength=3)+1;prior/=prior.sum()
                candidates[variant]=dict(training_rows=len(training),training_contracts=len(counts),temperature=temperature,
                    validation=metrics(parts['validation'],model,temperature,hold,prior),
                    historical_test=metrics(parts['historical_test'],model,temperature,hold,prior))
                fitted[variant]=(model,temperature,prior,x,training,weights)
            choice=min(candidates,key=lambda v:candidates[v]['validation']['log_loss'])
            model,temperature,prior,x,training,weights=fitted[choice]
            movement=HistGradientBoostingRegressor(max_iter=100,max_depth=3,min_samples_leaf=80,l2_regularization=1,early_stopping=False,random_state=17)
            movement.fit(x,np.array([r['deltas'][hold] for r in training]),sample_weight=weights)
            models[hold]=dict(classifier=model,temperature=temperature,movement=movement,selected=choice,
                              test=candidates[choice]['historical_test'])
            reports[str(hold)]=dict(selected_by_validation=choice,candidates=candidates)
    directory=root/'artifacts/contract_direction_runs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    directory.mkdir(parents=True,exist_ok=False)
    report=dict(as_of=as_of,research_only=True,trading_enabled=False,horizons=reports,
        features=NAMES,local_rows=len(local),historical_rows=len(external),historical_contracts=len(history['markets']),
        historical_fetch_errors=history['errors'],input_failures=failures,
        target='Future same-outcome selling bid minus bid at decision, 120/180s ahead (next fresh quote within10s); DOWN/FLAT/UP, flat within0.05c.',
        limitations=['Historical test dates already examined; no prospective accuracy or profitability claim.',
            'Probability temperature and local/history selection use validation only; validation scores are not unbiased evidence.',
            'One-minute historical Kalshi candles are exchange data, not Robinhood fills. Historical actual dissemination times are unknown.',
            'Candle rows have explicit missing-context/source flags, no invented BTC flow or settlement forecasts; no historical rows enter validation/test.',
            'Quote direction does not imply profit. Forecast movement/net are separate approximate point estimates, with unknown depth/fills.',
            'Labels from paired outcomes/minutes are correlated; missing targets are excluded from classification metrics and counted.'],
        protected_files_unchanged=before==protected(root))
    if not report['protected_files_unchanged']:
        raise ValueError('Protected trial files changed during training')
    joblib.dump(dict(models=models,feature_names=NAMES,report=report),directory/'models.joblib')
    (directory/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    pointer=root/POINTER;temporary=pointer.with_suffix('.tmp')
    temporary.write_text(json.dumps(dict(path=str(directory.relative_to(root)/'models.joblib'),display_only=True)),encoding='utf-8')
    temporary.replace(pointer)
    print(json.dumps(dict(output=str(directory),local_rows=len(local),historical_rows=len(external),historical_contracts=len(history['markets']),
        errors=history['errors'],horizons={h:dict(selected=v['selected_by_validation'],test=v['candidates'][v['selected_by_validation']]['historical_test']) for h,v in reports.items()}),indent=2))
    return directory


if __name__=='__main__':
    train(Path(__file__).resolve().parents[1])
