"""Five-second shadow research with accuracy, calibration and entry-price gates.

No quote is a feature. Reconstructed rows can teach a model but can never count
as prospective evidence. An experimental 80% never raises the trading display.
"""

from collections import Counter,defaultdict
from contextlib import contextmanager
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

import numpy as np
from scipy.optimize import minimize
from scipy.special import ndtr,ndtri
from threadpoolctl import threadpool_limits

from .context import ObservableContext
from .estimators import probabilities,sigmoid
from .features import FEATURE_NAMES
from .lead_features import LEAD_NAMES,LEAD_SCHEMA,early_policy,lead_features
from .lead_store import LeadStore
from .model import model_hash,wilson,write_json

MINIMUM_FIT_CONTRACTS=500
MINIMUM_PROSPECTIVE_CONTRACTS=100
MINIMUM_PROSPECTIVE_DAYS=7


def readonly(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
    db.row_factory=sqlite3.Row
    return db


@contextmanager
def read_connection(path):
    db=readonly(path)
    try: yield db
    finally: db.close()


def contract_weights(rows,indices):
    count=Counter(rows[i]['ticker'] for i in indices)
    result=np.array([1/count[rows[i]['ticker']] for i in indices],dtype=float)
    return result/result.mean()


RESIDUAL_KINDS=('bounded_residual_logistic','price_refresh_residual_logistic')


def refreshed_offset(X):
    """A price/time update hypothesis, not a separately calibrated probability.

    Preserve the incumbent's implied terminal score, update it for observed
    price movement in volatility units and elapsed time, and bound the change.
    A separately selected strength (including zero) controls its influence.
    """
    X=np.atleast_2d(np.asarray(X,dtype=float))
    ix={name:i for i,name in enumerate(LEAD_NAMES)}
    remaining=np.maximum(X[:,ix['minutes_remaining']],1/60)
    age=np.maximum(X[:,ix['minute_age']],0)
    p=np.clip(sigmoid(X[:,0]),1e-6,1-1e-6)
    score=ndtri(p)*np.sqrt((remaining+age)/remaining)
    score+=X[:,ix['change_since_candle_vol']]/np.sqrt(remaining)
    updated=np.clip(ndtr(score),1e-6,1-1e-6)
    logit=np.log(updated/(1-updated))
    return X[:,0]+np.clip(logit-X[:,0],-2.,2.)


def policy_probability(model,baseline,candidate):
    if candidate is None: return baseline
    if model.get('kind')=='price_refresh_residual_logistic': return float(candidate)
    return early_policy(baseline,candidate)


def fast_probabilities(model,X):
    if model.get('kind') not in RESIDUAL_KINDS: return probabilities(model,X)
    X=np.atleast_2d(np.asarray(X,dtype=float))
    z=np.clip((X[:,1:]-model['mean'])/model['scale'],-8,8)
    change=np.clip(z@model['coefficients']+model['intercept'],-.75,.75)
    if model['kind']=='price_refresh_residual_logistic':
        change+=refreshed_offset(X)-X[:,0]
    return sigmoid(X[:,0]+model['strength']*change)


def fit_fast(rows,now,minimum_contracts=MINIMUM_FIT_CONTRACTS,purge_seconds=3600,*,price_refresh=False,
             feature_names=LEAD_NAMES,feature_schema=LEAD_SCHEMA):
    rows=[r for r in rows if r['schema']==feature_schema and r['confirmed_at']<=now]
    ends={r['ticker']:r['close_time'] for r in rows}
    tickers=sorted(ends,key=ends.get)
    info={'eligible_contracts':len(tickers),'required_contracts':MINIMUM_FIT_CONTRACTS,
          'independent_rows':'One total fitting/calibration weight per contract',
          'evaluation_status':'Retrospective development; reused research dates are not independent prospective evidence',
          'state':'collecting','release_eligible':False}
    if len(tickers)<minimum_contracts: return None,info
    first,second=(ends[tickers[int(len(tickers)*f)]] for f in (.6,.8))
    times=np.array([r['close_time'] for r in rows])
    tr=np.flatnonzero(times<first-purge_seconds)
    ca=np.flatnonzero((times>=first)&(times<second-purge_seconds))
    va=np.flatnonzero(times>=second)
    X=np.array([json.loads(r['features']) for r in rows]);y=np.array([r['actual_yes'] for r in rows])
    if X.shape!=(len(rows),len(feature_names)) or not np.isfinite(X).all(): raise ValueError('Invalid lead training data')
    if any(len(ix)<20 or len(set(y[ix]))<2 for ix in (tr,ca,va)):
        return None,{**info,'reason':'Need both outcomes in all separate chronological partitions with one-hour purges'}
    # The already-issued probability is a fixed log-odds offset. Fit only a
    # small regularized correction; repeating 180 rows does not turn one
    # contract into 180 independent outcomes for regularization strength.
    weights=contract_weights(rows,tr)
    weights *= len(set(rows[i]['ticker'] for i in tr))/weights.sum()
    mean=np.average(X[tr,1:],axis=0,weights=weights)
    variance=np.average((X[tr,1:]-mean)**2,axis=0,weights=weights)
    scale=np.where(variance<1e-12,1.,np.sqrt(variance))
    z=np.clip((X[tr,1:]-mean)/scale,-8,8)
    design=np.column_stack([z,np.ones(len(z))])
    offset=refreshed_offset(X[tr]) if price_refresh else X[tr,0]
    penalty=20.
    def objective(w):
        score=offset+design@w
        loss=float(np.sum(weights*(np.logaddexp(0,score)-y[tr]*score))+.5*penalty*(w@w))
        gradient=design.T@(weights*(sigmoid(score)-y[tr]))+penalty*w
        return loss,gradient
    with threadpool_limits(limits=2):
        optimized=minimize(objective,np.zeros(design.shape[1]),jac=True,method='L-BFGS-B',options={'maxiter':500})
    if not optimized.success: return None,{**info,'state':'rejected','reason':'Residual fit did not converge'}
    fitted={'kind':'price_refresh_residual_logistic' if price_refresh else 'bounded_residual_logistic',
            'mean':mean.tolist(),'scale':scale.tolist(),
            'coefficients':optimized.x[:-1].tolist(),'intercept':float(optimized.x[-1]),'strength':0.}
    cal_base=np.array([rows[i]['baseline_p'] for i in ca]);cal_weights=contract_weights(rows,ca)
    calibration=[]
    for strength in (0.,.25,.5,1.):
        pred=fast_probabilities({**fitted,'strength':strength},X[ca])
        policy=np.array([policy_probability(fitted,b,p) for b,p in zip(cal_base,pred)])
        calibration.append({'strength':strength,'brier_score':float(np.average((policy-y[ca])**2,weights=cal_weights))})
    fitted['strength']=min(calibration,key=lambda c:(c['brier_score'],c['strength']))['strength']
    pred=fast_probabilities(fitted,X[va]);base=np.array([rows[i]['baseline_p'] for i in va])
    policy=np.array([policy_probability(fitted,b,p) for b,p in zip(base,pred)])
    weights=contract_weights(rows,va)
    info.update(state='shadow_only',validation_contracts=len(set(rows[i]['ticker'] for i in va)),
                brier_score=float(np.average((policy-y[va])**2,weights=weights)),
                baseline_brier_score=float(np.average((base-y[va])**2,weights=weights)),
                release_eligible=(len(tickers)>=MINIMUM_FIT_CONTRACTS and minimum_contracts>=MINIMUM_FIT_CONTRACTS and purge_seconds>=3600),
                correction_strength=fitted['strength'],calibration_options=calibration,
                purge_seconds=purge_seconds,
                method=('Bounded observed-price/time update plus regularized residual; confidence can rise or fall; ' if price_refresh else 'Fixed incumbent log-odds plus bounded regularized residual; ')
                       +'strength chosen on separate natural-frequency calibration, including zero; 60/20/20 chronological partitions with recorded purges')
    # Small exploratory fits are visible in research only; even excellent
    # in-sample/retrospective scores cannot make them eligible for release.
    modes=defaultdict(set)
    for i in tr: modes[rows[i]['feed_mode']].add(rows[i]['ticker'])
    model={**fitted,'schema':feature_schema,'feature_names':list(feature_names),'created_at':now,
           'latest_label_confirmation':max(r['confirmed_at'] for r in rows),
           'latest_fitting_settlement':int(times[tr].max()),'latest_calibration_settlement':int(times[ca].max()),
           'report':info,'supported_feed_modes':[m for m,t in modes.items() if len(t)>=5],
           'policy':('Research fresh price and time updates at every confidence level; never force 80%'
                     if price_refresh else 'Preserve incumbent >=80% signals; test earlier calibrated probabilities below that threshold')}
    model['model_id']=model_hash(model)
    return model,info


def block_interval(records,key):
    days=sorted(set(r['day'] for r in records))
    groups=[[r[key] for r in records if r['day']==day] for day in days]
    if not groups: return None
    totals=np.array([sum(g) for g in groups]);counts=np.array([len(g) for g in groups])
    rng=np.random.default_rng(1805);draw=rng.integers(0,len(days),size=(2000,len(days)))
    values=totals[draw].sum(axis=1)/counts[draw].sum(axis=1)
    return [float(v) for v in np.quantile(values,[.025,.975])]


def first_signal(rows,key,threshold=.8):
    for r in rows:
        p=r[key]
        if p is not None and max(p,1-p)>=threshold: return r
    return None


def selected_accuracy_interval(records):
    days=sorted(set(r['day'] for r in records))
    if not days:return None
    totals=[]
    for day in days:
        group=[r for r in records if r['day']==day]
        c=[r['candidate_correct'] for r in group if r['candidate_correct'] is not None]
        b=[r['baseline_correct'] for r in group if r['baseline_correct'] is not None]
        totals.append([sum(c),len(c),sum(b),len(b)])
    totals=np.array(totals,dtype=float)
    draws=np.random.default_rng(604).integers(0,len(days),size=(2000,len(days)))
    combined=totals[draws].sum(axis=1);valid=(combined[:,1]>0)&(combined[:,3]>0)
    if not valid.any():return None
    gains=combined[valid,0]/combined[valid,1]-combined[valid,2]/combined[valid,3]
    return [float(v) for v in np.quantile(gains,[.025,.975])]


def prospective_lead_gate(rows,model,minimum_contracts=MINIMUM_PROSPECTIVE_CONTRACTS,
                          minimum_days=MINIMUM_PROSPECTIVE_DAYS):
    grouped=defaultdict(list)
    for row in rows:
        if (row['origin']=='live' and row.get('shadow_id')==model['model_id']
                and row.get('shadow_p') is not None and row['created_at']>model['created_at']
                and row['confirmed_at']>model['created_at']):
            grouped[row['ticker']].append(row)
    paired,early,selected,complete=[],[],[],[]
    incomplete=0;lost_coverage=0
    for ticker,group in grouped.items():
        group.sort(key=lambda r:r['created_at']);end=group[0]['close_time']
        gaps=np.diff([r['created_at'] for r in group])
        if group[0]['created_at']>end-840 or group[-1]['created_at']<end-15 or (len(gaps) and gaps.max()>30):
            incomplete+=1;continue
        actual=bool(group[0]['actual_yes']);day=end//86400
        b=first_signal(group,'baseline_p');c=first_signal(group,'shadow_p')
        base_error=float(np.mean([(r['baseline_p']-actual)**2 for r in group]))
        candidate_error=float(np.mean([(r['shadow_p']-actual)**2 for r in group]))
        all_gain=float(np.mean([int((r['shadow_p']>=.5)==actual)-int((r['baseline_p']>=.5)==actual) for r in group]))
        complete.append({'day':day,'brier_gain':base_error-candidate_error,'all_forecast_accuracy_gain':all_gain,
                         'candidate_correct':int((c['shadow_p']>=.5)==actual) if c else None,
                         'baseline_correct':int((b['baseline_p']>=.5)==actual) if b else None})
        if c: selected.append({'day':day,'correct':int((c['shadow_p']>=.5)==actual)})
        if b and not c:
            lost_coverage+=1;continue
        if not b or not c: continue
        bc=int((b['baseline_p']>=.5)==actual);cc=int((c['shadow_p']>=.5)==actual)
        paired.append({'day':day,'accuracy_gain':cc-bc,'brier_gain':base_error-candidate_error,
                       'all_forecast_accuracy_gain':all_gain})
        side='yes' if c['shadow_p']>=.5 else 'no'
        if (c.get('quote_at') is None or b.get('quote_at') is None
                or (b['baseline_p']>=.5)!=(c['shadow_p']>=.5)): continue
        confidence=max(c['shadow_p'],1-c['shadow_p']);ask=c[side+'_ask']
        lead=b['baseline_created_at']-c['created_at']
        if lead>=15 and ask<.8 and confidence-ask-c['fee']-c['slippage']>=.03:
            early.append({'day':day,'accuracy_gain':cc-bc,'correct':cc,
                          'seconds_earlier':lead,'price_improvement':b[side+'_ask']-ask})
    days=len(set(r['day'] for r in paired));early_days=len(set(r['day'] for r in early))
    ai=block_interval(paired,'accuracy_gain');bi=block_interval(complete,'brier_gain')
    all_ai=block_interval(complete,'all_forecast_accuracy_gain')
    selected_ai=selected_accuracy_interval(complete)
    selected_wi=wilson(sum(r['correct'] for r in selected),len(selected))
    pi=block_interval(early,'price_improvement');ei=block_interval(early,'accuracy_gain')
    wi=wilson(sum(r['correct'] for r in early),len(early))
    average_price=float(np.mean([r['price_improvement'] for r in early])) if early else None
    checks={'enough_training_markets':(model.get('report',{}).get('eligible_contracts',0)>=MINIMUM_FIT_CONTRACTS
                                      and model.get('report',{}).get('release_eligible') is True),
            'enough_paired_markets':len(paired)>=minimum_contracts,'enough_days':days>=minimum_days,
            'enough_early_cheap_signals':len(early)>=minimum_contracts,'enough_early_days':early_days>=minimum_days,
            'incumbent_coverage_preserved':lost_coverage==0,
            'no_measured_accuracy_sacrifice':ai is not None and ai[0]>=0,
            'all_forecast_accuracy_preserved':all_ai is not None and all_ai[0]>=0,
            'selected_signal_accuracy_preserved':selected_ai is not None and selected_ai[0]>=0,
            'all_selected_signals_reliably_at_least_80pct':selected_wi is not None and selected_wi[0]>=.8,
            'no_measured_brier_sacrifice':bi is not None and bi[0]>=0,
            'early_accuracy_preserved':ei is not None and ei[0]>=0,
            'early_accuracy_lower_bound_at_least_80pct':wi is not None and wi[0]>=.8,
            'cheaper_entries_supported':pi is not None and pi[0]>0 and average_price>=.02}
    return {'promote':all(checks.values()),'checks':checks,'prospective_contracts':len(grouped),
            'paired_first_signal_contracts':len(paired),'complete_market_days':days,
            'incomplete_markets_excluded':incomplete,'lost_incumbent_coverage':lost_coverage,
            'early_cheap_contracts':len(early),'early_cheap_days':early_days,
            'required_contracts':minimum_contracts,'required_days':minimum_days,
            'accuracy_gain_95_interval':ai,'all_forecast_accuracy_gain_95_interval':all_ai,
            'selected_signal_accuracy_gain_95_interval':selected_ai,'all_selected_signal_accuracy_95_interval':selected_wi,
            'brier_gain_95_interval':bi,'early_accuracy_gain_95_interval':ei,
            'early_signal_accuracy_95_interval':wi,'entry_price_improvement_95_interval':pi,
            'mean_entry_price_improvement':average_price,
            'mean_seconds_earlier':float(np.mean([r['seconds_earlier'] for r in early])) if early else None,
            'method':'One first >=80% signal per contract; paired UTC-day block bootstrap; no accepted accuracy-loss margin',
            'limitation':'Observed non-deterioration does not guarantee future accuracy; public quotes do not guarantee fills'}


class LeadPredictor:
    def __init__(self,directory): self.directory=Path(directory)

    def load(self,name,now):
        path=self.directory/(name+'.json')
        if not path.exists(): return None
        model=json.loads(path.read_text(encoding='utf-8'))
        if (model.get('schema')!=LEAD_SCHEMA or model.get('feature_names')!=list(LEAD_NAMES)
                or model.get('model_id')!=model_hash(model) or model['created_at']>now
                or model.get('latest_label_confirmation',now+1)>model['created_at']):
            raise ValueError('Invalid or noncausal fast model')
        if name=='active':
            validation=model.get('prospective_validation',{})
            checks=validation.get('checks',{})
            if (not validation.get('promote') or len(checks)!=14 or not all(checks.values())
                    or not model['created_at']<=validation.get('validated_at',math.inf)<=now
                    or validation.get('required_contracts',0)<MINIMUM_PROSPECTIVE_CONTRACTS
                    or validation.get('required_days',0)<MINIMUM_PROSPECTIVE_DAYS
                    or model.get('report',{}).get('eligible_contracts',0)<MINIMUM_FIT_CONTRACTS
                    or model.get('report',{}).get('release_eligible') is not True): return None
        return model

    def predict(self,model,features,mode,baseline):
        if model is None or mode not in model['supported_feed_modes']: return None
        if model.get('kind') in RESIDUAL_KINDS and model['strength']==0: return baseline
        candidate=float(fast_probabilities(model,features)[0])
        if not math.isfinite(candidate) or not 0<=candidate<=1: raise ValueError('Invalid fast probability')
        return policy_probability(model,baseline,candidate)


class LeadRecorder(threading.Thread):
    def __init__(self,root,stop):
        super().__init__(daemon=True,name='btc15-five-second-shadow')
        self.root,self.stop=Path(root),stop

    def run(self):
        store=LeadStore(self.root/'data/lead.sqlite3');paper=readonly(self.root/'data/paper.sqlite3')
        reader=ObservableContext(self.root/'data/research.sqlite3');predictor=LeadPredictor(self.root/'artifacts/lead')
        refresh=LeadStore(self.root/'data/lead_refresh.sqlite3')
        refresh_predictor=LeadPredictor(self.root/'artifacts/lead_refresh')
        health={'samples_recorded':0,'skipped_polls':0,'state':'warming up'};last_health=0
        try:
            while not self.stop.is_set():
                try:
                    now=time.time()
                    row=paper.execute('SELECT details FROM minute_forecasts WHERE cutoff>=? ORDER BY cutoff DESC LIMIT 1',(int(now)//60*60,)).fetchone()
                    if row:
                        forecast=json.loads(row['details']);x=forecast['feature_snapshot']
                        strike=forecast.get('target')
                        if strike is None:
                            # Older saved forecasts have no target field. Resolve
                            # their exact contract metadata, never another market.
                            with read_connection(self.root/'data/history.sqlite3') as history:
                                market=history.execute('SELECT raw FROM markets WHERE ticker=?',(forecast['ticker'],)).fetchone()
                            if market: strike=json.loads(market['raw'])['floor_strike']
                        if strike is not None:
                            regime=int(x[FEATURE_NAMES.index('regime_code')])
                            context=reader.snapshot(now,strike,forecast['p_yes'],(forecast['close_time']-now)/60,regime,price_only=True)
                            features,mode=lead_features(forecast,context,now)
                            model=predictor.load('active',now) or predictor.load('challenger',now)
                            p=predictor.predict(model,features,mode,forecast['p_yes'])
                            store.add_prediction(forecast,features,mode,time.time(),model['model_id'] if p is not None else None,p)
                            try:
                                refresh_model=refresh_predictor.load('challenger',time.time())
                                refreshed=refresh_predictor.predict(refresh_model,features,mode,forecast['p_yes'])
                                refresh.add_prediction(forecast,features,mode,time.time(),
                                    refresh_model['model_id'] if refreshed is not None else None,refreshed)
                            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
                                health['refresh_error']=str(exc)[:180]
                            health.update(state='collecting',last_prediction_at=time.time(),last_ticker=forecast['ticker'],
                                          samples_recorded=health['samples_recorded']+1)
                except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
                    health.update(state='waiting for valid current inputs',skipped_polls=health['skipped_polls']+1,
                                  last_skip=str(exc)[:180])
                if time.time()-last_health>=30:
                    write_json(self.root/'artifacts/lead/collector_status.json',{**health,'checked_at':time.time()})
                    last_health=time.time()
                self.stop.wait(max(.1,5-time.time()%5))
        finally:
            store.db.close();refresh.db.close();paper.close();reader.close()


class LeadLearner(threading.Thread):
    def __init__(self,root,stop,*,price_refresh=False):
        super().__init__(daemon=True,name='btc15-refresh-validation' if price_refresh else 'btc15-lead-validation')
        self.root,self.stop,self.price_refresh=Path(root),stop,price_refresh

    def run(self):
        name='lead_refresh' if self.price_refresh else 'lead'
        directory=self.root/'artifacts'/name;directory.mkdir(parents=True,exist_ok=True)
        store=LeadStore(self.root/'data'/(name+'.sqlite3'))
        try:
            while not self.stop.is_set():
                try:
                    now=time.time()
                    with read_connection(self.root/'data/feedback.sqlite3') as feedback:
                        outcomes=[dict(r) for r in feedback.execute('SELECT ticker,close_time,actual_yes,confirmed_at FROM outcomes WHERE confirmed_at<=?',(now,))]
                    store.import_outcomes(outcomes,now)
                    rows=store.examples(now,since=now-21*86400,include_features=False)
                    count=len(set(r['ticker'] for r in rows))
                    path=directory/'challenger.json';model=LeadPredictor(directory).load('challenger',now)
                    status={**store.counts(),'eligible_contracts':count,'required_training_contracts':MINIMUM_FIT_CONTRACTS,
                            'quote_paired_snapshots':store.db.execute('SELECT count(*) FROM quote_pairs').fetchone()[0],
                            'latest_live':store.latest_live(),'price_threshold_crossings':store.crossing_report(),
                            'mode':'Research shadow; incumbent probabilities and entries remain in control',
                            'active_model_id':None,'next_step':'Collect timestamped sub-minute examples and fresh post-prediction Robinhood quotes'}
                    if self.price_refresh:
                        status.update(mode='Fresh-price experiment; incumbent probabilities and entries remain in control',
                                      next_step='Validate confidence increases and decreases on new markets; no automatic activation')
                    active=LeadPredictor(directory).load('active',now)
                    if active and not self.price_refresh:
                        status['active_model_id']=active['model_id'];status['mode']='Validated fast model available'
                        status['next_step']='Collect post-release outcomes; a further replacement needs a new incumbent comparison'
                        write_json(directory/'status.json',status)
                        self.stop.wait(30)
                        continue
                    if model:
                        gate=prospective_lead_gate(rows,model);status.update(challenger_model_id=model['model_id'],validation=gate)
                        status.update(correction_strength=model.get('strength'),research_fit=model['report'])
                        # A frozen model gets one decision after the declared
                        # seven-day/100-early-signal batch; no repeated p-hacking.
                        ready=(gate['paired_first_signal_contracts']>=MINIMUM_PROSPECTIVE_CONTRACTS
                               and gate['complete_market_days']>=MINIMUM_PROSPECTIVE_DAYS
                               and gate['early_cheap_contracts']>=MINIMUM_PROSPECTIVE_CONTRACTS
                               and gate['early_cheap_days']>=MINIMUM_PROSPECTIVE_DAYS)
                        timed_out=now-model['created_at']>=14*86400
                        if self.price_refresh:
                            status['qualified_for_review']=bool(ready and gate['promote'])
                        if (ready and model['report'].get('release_eligible') and not self.price_refresh) or timed_out:
                            original=model['model_id']
                            promoted=ready and gate['promote'] and not self.price_refresh
                            if promoted:
                                model['prospective_validation']={**gate,'evaluated_model_id':original,'validated_at':now}
                                model['model_id']=model_hash(model);write_json(directory/'active.json',model)
                            path.replace(directory/(('promoted-' if promoted else 'rejected-')+original+'.json'))
                            model=None
                            if promoted:
                                status.update(active_model_id=LeadPredictor(directory).load('active',time.time())['model_id'],
                                              mode='Validated fast model available')
                                write_json(directory/'status.json',status)
                                self.stop.wait(30)
                                continue
                    previous_path=directory/'last_trial.json'
                    previous=json.loads(previous_path.read_text(encoding='utf-8')) if previous_path.exists() else {}
                    outdated_exploration=model is not None and not model['report'].get('release_eligible') and count>=MINIMUM_FIT_CONTRACTS
                    if outdated_exploration:
                        path.replace(directory/('exploratory-'+model['model_id']+'.json'));model=None
                    if model is None and count>=max(MINIMUM_FIT_CONTRACTS,previous.get('eligible_contracts',0)+100):
                        candidate,trial=fit_fast(store.examples(now,since=now-21*86400),now,price_refresh=self.price_refresh)
                        write_json(previous_path,trial);status['training']=trial
                        if candidate: write_json(path,candidate)
                    write_json(directory/'status.json',status)
                except Exception as exc:
                    write_json(directory/'error.json',{'at':time.time(),'error':type(exc).__name__,'detail':str(exc)[:220],
                               'effect':'Incumbent remains in control; no unvalidated signal is activated'})
                self.stop.wait(30)
        finally: store.db.close()
