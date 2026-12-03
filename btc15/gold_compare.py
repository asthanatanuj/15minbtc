"""Cached, matched-date gold/BTC candle direction and fee-aware resale study."""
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
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss
from threadpoolctl import threadpool_limits

from .contract_direction import direction, probabilities
from .data import timestamp
from .resale_horizons import protected
from .resale_opportunities import round_trip
from .resale_patterns import partition

BASE='https://external-api.kalshi.com/trade-api/v2'
NAMES=['bid','ask','spread','mid','seconds_left','change_60','history_60','change_120','history_120',
       'change_180','history_180','range_180','log_volume','log_open_interest']


def get(session,path,params=None):
    for attempt in range(3):
        response=session.get(BASE+path,params=params,timeout=12)
        if response.status_code==429 and attempt<2:
            time.sleep(1+attempt);continue
        response.raise_for_status()
        return response.json()


def download(root):
    directory=root/'data/external_contract_history';directory.mkdir(parents=True,exist_ok=True)
    path=directory/'gold-btc-matched-14days.json'
    if path.exists():
        return json.loads(path.read_text())
    end=int(time.time())//900*900;start=end-14*86400
    result=dict(start=start,end=end,fetched_at=time.time(),markets={},errors=[],series={})
    with requests.Session() as session:
        result['series']['gold']=get(session,'/series/KXGOLD15M')['series']
        gold=[];cursor=''
        while True:
            params=dict(series_ticker='KXGOLD15M',limit=1000,min_close_ts=start,max_close_ts=end)
            if cursor:params['cursor']=cursor
            payload=get(session,'/markets',params)
            for market in payload['markets']:
                opened,closed=timestamp(market['open_time']),timestamp(market['close_time'])
                if closed-opened==900 and market.get('result') in ('yes','no') and not market.get('is_provisional',False):
                    gold.append(dict(ticker=market['ticker'],close_time=closed))
            cursor=payload.get('cursor','')
            if not cursor:break
        # BTC cached catalog provides the identical quarter-hour windows.
        from .resale_check import read_rows
        btc_by_close={r['close_time']:r for r in read_rows(root/'data/history.sqlite3',
            'SELECT ticker,close_time FROM markets WHERE close_time>=? AND close_time<=?',(start,end))}
        gold=[m for m in gold if m['close_time'] in btc_by_close]
        btc=[btc_by_close[m['close_time']] for m in gold]
        old=json.loads((directory/'kalshi-14days-before-20261125.json').read_text())
        cached={m['ticker']:m for m in old['markets']}
        for asset,markets in [('gold',gold),('btc',btc)]:
            output=[];pending=[]
            for market in sorted(markets,key=lambda m:m['close_time']):
                if market['ticker'] in cached:output.append(cached[market['ticker']])
                else:pending.append(market)
            for i in range(0,len(pending),16):
                batch=pending[i:i+16]
                try:
                    payload=get(session,'/markets/candlesticks',dict(market_tickers=','.join(m['ticker'] for m in batch),
                        start_ts=min(m['close_time'] for m in batch)-900,end_ts=max(m['close_time'] for m in batch),period_interval=1))
                    closes={m['ticker']:m['close_time'] for m in batch}
                    for market in payload.get('markets',[]):
                        if market['market_ticker'] in closes:
                            output.append(dict(ticker=market['market_ticker'],close_time=closes[market['market_ticker']],candlesticks=market['candlesticks']))
                except (requests.RequestException,ValueError,KeyError) as exc:
                    result['errors'].append(dict(asset=asset,tickers=[m['ticker'] for m in batch],error=str(exc)[:120]))
                time.sleep(.25)
            result['markets'][asset]=output
    common=set(m['close_time'] for m in result['markets']['gold'])&set(m['close_time'] for m in result['markets']['btc'])
    result['markets']={asset:[m for m in ms if m['close_time'] in common] for asset,ms in result['markets'].items()}
    path.write_text(json.dumps(result),encoding='utf-8')
    return result


def quotes(market):
    result={}
    for candle in market['candlesticks']:
        try:
            bid=float(candle['yes_bid']['close_dollars']);ask=float(candle['yes_ask']['close_dollars']);at=candle['end_period_ts']
            if 0<=bid<=ask<=1 and market['close_time']-900<at<market['close_time']:
                result[at]=dict(at=at,yb=bid,ya=ask,nb=1-ask,na=1-bid,
                    volume=float(candle.get('volume_fp',0)),oi=float(candle.get('open_interest_fp',0)))
        except (KeyError,ValueError,TypeError):pass
    return result


def vector(book,at,side,close):
    prefix='y' if side=='yes' else 'n';q=book[at];bid,ask=q[prefix+'b'],q[prefix+'a']
    mid=(bid+ask)/2;result=[bid,ask,ask-bid,mid,(close-at)/900]
    for horizon in (60,120,180):
        old=book.get(at-horizon)
        result.extend([mid-(old[prefix+'b']+old[prefix+'a'])/2,1] if old else [0,0])
    mids=[(q[prefix+'b']+q[prefix+'a'])/2 for t,q in book.items() if at-180<=t<=at]
    return result+[max(mids)-min(mids),np.log1p(q['volume']),np.log1p(q['oi'])]


def samples(markets,hold):
    rows=[]
    for market in markets:
        book=quotes(market);close=market['close_time']
        for at,quote in sorted(book.items()):
            if at+hold>=close:continue
            for side in ('yes','no'):
                prefix='y' if side=='yes' else 'n';future=book.get(at+hold)
                row=dict(ticker=market['ticker'],decision_at=at,close_time=close,side=side,
                    features=vector(book,at,side,close),ask=quote[prefix+'a'],bid=quote[prefix+'b'],
                    future_bid=future[prefix+'b'] if future else None,
                    delayed_ask=book[at+60][prefix+'a'] if at+60 in book else None,
                    exit_at=at+hold,delta=(future[prefix+'b']-quote[prefix+'b']) if future else None)
                row['partition']=partition(dict(row,exit_at=at+hold if future else close))
                if row['partition']:rows.append(row)
    return rows


def policy(rows,probs,threshold,*,delay=False):
    grouped=defaultdict(list)
    for row,p in zip(rows,probs):
        if p[2]>=threshold and row['features'][2]<=.05+1e-9 and 0<row['ask']+.01<1:
            grouped[(row['ticker'],row['decision_at'])].append((float(p[2]),row))
    busy=defaultdict(float);trades=[];blocked=0
    for group in sorted(grouped.values(),key=lambda g:g[0][1]['decision_at']):
        score,row=max(group,key=lambda t:(t[0],t[1]['side']))
        if row['decision_at']<busy[row['ticker']]:continue
        ask=row['delayed_ask'] if delay else row['ask']
        if ask is None or not 0<ask+.01<1:
            blocked+=1;continue
        missing=row['future_bid'] is None
        outcome=round_trip(ask,0 if missing else row['future_bid'])
        unfilled=missing or not outcome['exit_economical']
        trades.append(dict(ticker=row['ticker'],side=row['side'],at=row['decision_at'],p_up=score,
            ask=ask,exit_bid=row['future_bid'],net=outcome['net'],missing=missing,uneconomical=not missing and unfilled))
        busy[row['ticker']]=row['close_time'] if unfilled else row['exit_at']
    net=sum(t['net'] for t in trades);nets=[t['net'] for t in trades]
    return dict(entries=len(trades),contracts=len({t['ticker'] for t in trades}),net=net,
        without_largest_win=net-max([0]+nets),wins=sum(n>0 for n in nets),
        missing_exits=sum(t['missing'] for t in trades),uneconomical_exits=sum(t['uneconomical'] for t in trades),
        blocked_delayed_entries=blocked,mean_net=net/len(trades) if trades else None,trades=trades)


def train(root):
    before=protected(root);history=download(root);results={};models={}
    with threadpool_limits(limits=1):
        for asset in ('gold','btc'):
            results[asset]={}
            for hold in (120,180):
                rows=samples(history['markets'][asset],hold)
                parts={phase:[r for r in rows if r['partition']==phase] for phase in ('train','validation','historical_test')}
                known={p:[r for r in part if r['delta'] is not None] for p,part in parts.items()}
                if any(len({r['ticker'] for r in part})<10 for part in known.values()):
                    raise ValueError('Insufficient chronological markets for '+asset)
                matrix=lambda rs:np.asarray([r['features'] for r in rs])
                x=matrix(known['train']);y=np.array([direction(r['delta']) for r in known['train']])
                count=Counter(r['ticker'] for r in known['train']);weight=np.array([1/count[r['ticker']] for r in known['train']]);weight*=len(weight)/weight.sum()
                model=HistGradientBoostingClassifier(max_iter=100,max_depth=3,min_samples_leaf=80,l2_regularization=1,early_stopping=False,random_state=17)
                model.fit(x,y,sample_weight=weight)
                val_y=[direction(r['delta']) for r in known['validation']];val_p=probabilities(model,matrix(known['validation']))
                temperature=float(minimize_scalar(lambda t:log_loss(val_y,softmax(np.log(np.maximum(val_p,1e-12))/t,axis=1),labels=[0,1,2]),bounds=(1,5),method='bounded').x)
                prior=np.bincount(y,weights=weight,minlength=3)+1;prior/=prior.sum()
                phases={}
                for phase in ('validation','historical_test'):
                    part=parts[phase];observed=known[phase];p=probabilities(model,matrix(observed),temperature);truth=np.array([direction(r['delta']) for r in observed])
                    momentum=np.array([direction(r['features'][5]) if r['features'][6] else int(prior.argmax()) for r in observed])
                    all_p=probabilities(model,matrix(part),temperature)
                    phases[phase]=dict(rows=len(observed),contracts=len({r['ticker'] for r in observed}),missing_labels=len(part)-len(observed),
                        accuracy=float(np.mean(p.argmax(axis=1)==truth)),majority_baseline_accuracy=float(np.mean(truth==prior.argmax())),
                        momentum_baseline_accuracy=float(np.mean(momentum==truth)),log_loss=float(log_loss(truth,p,labels=[0,1,2])),
                        prior_log_loss=float(log_loss(truth,np.tile(prior,(len(truth),1)),labels=[0,1,2])),
                        up_80_policy=policy(part,all_p,.8),up_50_policy=policy(part,all_p,.5),
                        up_80_delayed_entry_stress=policy(part,all_p,.8,delay=True))
                results[asset][str(hold)]=dict(temperature=temperature,training_rows=len(y),training_contracts=len(count),**phases)
                models[(asset,hold)]=dict(model=model,temperature=temperature)
    if before!=protected(root):raise ValueError('Protected trial files changed')
    directory=root/'data/reports'/('gold-btc-comparison-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'));directory.mkdir(parents=True)
    report=dict(created_at=time.time(),research_only=True,protected_files_unchanged=True,features=NAMES,
        matched_market_windows=len(history['markets']['gold']),download_errors=history['errors'],
        date_range_utc=[datetime.fromtimestamp(history['start'],timezone.utc).isoformat(),datetime.fromtimestamp(history['end'],timezone.utc).isoformat()],
        gold_settlement_sources=history['series']['gold'].get('settlement_sources'),
        protocol='Identical price/volume/OI candle features and fixed classifiers. Train before Nov30 UTC, '
            'Nov30 validation temperature only, Dec1 onward historical test; whole contracts, 15min purge. '
            'Two/three-minute selling-bid direction. Trade only UP score>=80% primary, >=50% secondary, '
            'one side/open position per contract, $10 budget, spread<=5c. Gold commission, 1c exchange fee '
            'and 1c adverse slippage each leg. No parameter or policy selection on test.',
        limitations=['Matched contract windows, not necessarily matched usable candle rows. Missing labels counted per asset.',
            'Historical candle quotes are not actual executable fills. Same-close entry is an optimistic zero-delay proxy; '
            'one-minute delayed-entry stress retains the original forecast exit time.',
            'Missing/uneconomical exits get zero recovery bound and block reentry to close.',
            'Fees are a common Robinhood Gold scenario with exchange upper bound, not verified actual gold account fees or Robinhood availability.',
            'Candle dissemination times/depth are unknown. No claim of profitability or forward validation.',
            'This fair price-only BTC comparison is separate from the live BTC models with richer inputs.',
            'Outcome/minute rows are correlated. No portfolio cash constraint across contracts.'],results=results)
    (directory/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8');joblib.dump(models,directory/'research_models.joblib')
    compact={asset:{h:{'accuracy':v['historical_test']['accuracy'],'baseline':max(v['historical_test']['majority_baseline_accuracy'],v['historical_test']['momentum_baseline_accuracy']),
        **{p:{k:x for k,x in v['historical_test'][p].items() if k!='trades'} for p in ['up_80_policy','up_50_policy','up_80_delayed_entry_stress']}} for h,v in values.items()} for asset,values in results.items()}
    print(json.dumps(dict(output=str(directory),matched_windows=report['matched_market_windows'],errors=len(history['errors']),results=compact),indent=2))
    return directory


if __name__=='__main__':
    train(Path(__file__).resolve().parents[1])
