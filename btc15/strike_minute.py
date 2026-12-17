"""One-minute Coinbase/contract-strike features, inference and scored calls."""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
from pathlib import Path
import sqlite3

import joblib
import numpy as np
from scipy.special import expit

from .features import FEATURE_NAMES


SCHEMA = 'btc15-strike-at-60s-v1'
POINTER = 'artifacts/strike_minute/current.json'
RAW_NAMES = [f'{kind}_{seconds}' for seconds in (10,30,60) for kind in ('raw_return','raw_flow','raw_log_count')]
EXTRA_NAMES = ['live_distance_bps','live_distance_vol','change_since_candle_bps','candle_age_seconds',
               'contract_seconds_remaining','secondary_available','raw_available'] + RAW_NAMES + ['pressure_p_up']
NAMES = list(FEATURE_NAMES) + EXTRA_NAMES


def raw_window_features(buckets, at):
    """Only complete five-second receipt-time buckets. Gaps remain explicit."""
    end=int(at//5)*5
    keys=list(range(end-65,end,5))
    if any(k not in buckets for k in keys):
        return np.full(len(RAW_NAMES),np.nan)
    bars=np.asarray([buckets[k][:7] for k in keys],dtype=float)
    if not np.isfinite(bars).all() or (bars[:,:4]<=0).any():
        return np.full(len(RAW_NAMES),np.nan)
    result=[]
    for seconds in (10,30,60):
        width=seconds//5
        block=bars[-width:]
        buy,sell=block[:,4:6].sum(axis=0)
        result.extend([math.log(bars[-1,3]/bars[-1-width,3])*1e4,
                       (buy-sell)/max(buy+sell,1e-12),math.log1p(block[:,6].sum())])
    return np.asarray(result)


def feature_row(base, spot, strike, at, cutoff, close, secondary_available, raw, pressure):
    base=np.asarray(base,dtype=float)
    if base.shape!=(len(FEATURE_NAMES),) or not np.isfinite(base).all():
        raise ValueError('Incomplete original-model context')
    if not (spot>0 and strike>0 and cutoff<=at<cutoff+60 and at+60<=close):
        raise ValueError('Need an active strike and a complete future minute')
    sigma=max(.1,float(base[FEATURE_NAMES.index('volatility_59_bps')]))
    distance=math.log(spot/strike)*1e4
    raw=np.asarray(raw,dtype=float)
    if raw.shape!=(len(RAW_NAMES),):
        raise ValueError('Invalid short-horizon pressure shape')
    extra=[distance,distance/sigma,distance-base[FEATURE_NAMES.index('distance_to_target_bps')],
           at-cutoff,close-at,float(secondary_available),float(np.isfinite(raw).all()),*raw,float(pressure)]
    row=np.r_[base,extra].astype('f4')
    if np.isinf(row).any():
        raise ValueError('Nonfinite strike features')
    return row


def pressure_probability(model, raw):
    x=np.atleast_2d(raw)
    p=np.full(len(x),.5)
    valid=np.isfinite(x).all(axis=1)
    if valid.any():
        p[valid]=model.predict_proba(x[valid])[:,1]
    return p


def probability(bundle, x):
    raw=bundle['classifier'].predict_proba(np.atleast_2d(x))[:,1]
    logit=np.log(np.clip(raw,1e-6,1-1e-6)/np.clip(1-raw,1e-6,1-1e-6))
    a,b=bundle['calibration']
    return expit(a*logit+b)


def endpoint_result(price,strike,side):
    if not all(math.isfinite(float(v)) and float(v)>0 for v in (price,strike)) or side not in ('UP','DOWN'):
        raise ValueError('A valid price, strike and direction are required')
    above=float(price)>=float(strike)
    return above if side=='UP' else not above


class CallFeedback:
    """Persist one fixed call per contract/minute, then score at its own +60s deadline."""
    def __init__(self,path):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS calls (
                    ticker TEXT, slot INTEGER, model_id TEXT, created_at REAL, due_at REAL,
                    strike REAL, spot REAL, p_up REAL, side TEXT, feature_json TEXT,
                    state TEXT DEFAULT 'pending', outcome_price REAL, outcome_at REAL, success INTEGER,
                    PRIMARY KEY(ticker,slot));
                CREATE TABLE IF NOT EXISTS observations (
                    available_at REAL PRIMARY KEY, price REAL, event_at REAL);
                CREATE INDEX IF NOT EXISTS call_due ON calls(state,due_at);
            ''')

    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.path,timeout=5)
        db.row_factory=sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def observe(self,now,price,event_at):
        if not (0<=now-event_at<=10 and math.isfinite(price) and price>0):
            return
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?)',(now,price,event_at))
            for call in db.execute("SELECT * FROM calls WHERE state='pending' AND due_at<=?",(now,)).fetchall():
                sample=db.execute('SELECT * FROM observations WHERE available_at<=? AND available_at>=? '
                                  'AND event_at>=? ORDER BY available_at DESC LIMIT 1',
                                  (call['due_at'],call['due_at']-5,call['due_at']-10)).fetchone()
                if sample:
                    success=endpoint_result(sample['price'],call['strike'],call['side'])
                    db.execute("UPDATE calls SET state='scored',outcome_price=?,outcome_at=?,success=? WHERE ticker=? AND slot=?",
                               (sample['price'],sample['available_at'],int(success),call['ticker'],call['slot']))
                elif now-call['due_at']>10:
                    db.execute("UPDATE calls SET state='unobserved' WHERE ticker=? AND slot=?",(call['ticker'],call['slot']))
            db.execute('DELETE FROM observations WHERE available_at<?',(now-180,))

    def issue(self,ticker,model_id,now,strike,spot,p_up,features):
        if not (math.isfinite(p_up) and 0<=p_up<=1):
            raise ValueError('Invalid probability')
        slot=int(now//60)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            pending=db.execute("SELECT * FROM calls WHERE ticker=? AND due_at>? ORDER BY created_at DESC LIMIT 1",(ticker,now)).fetchone()
            if pending:
                return dict(pending)
            db.execute('INSERT OR IGNORE INTO calls(ticker,slot,model_id,created_at,due_at,strike,spot,p_up,side,feature_json) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?)',(ticker,slot,model_id,now,now+60,strike,spot,p_up,
                       'UP' if p_up>=.5 else 'DOWN',json.dumps([float(v) if np.isfinite(v) else None for v in features])))
            return dict(db.execute('SELECT * FROM calls WHERE ticker=? AND slot=?',(ticker,slot)).fetchone())

    def current(self,ticker,now):
        with self.connect() as db:
            row=db.execute('SELECT * FROM calls WHERE ticker=? AND due_at>? ORDER BY created_at DESC LIMIT 1',(ticker,now)).fetchone()
            return dict(row) if row else None

    def status(self):
        with self.connect() as db:
            tally=db.execute("SELECT COUNT(*) n,SUM(success) wins FROM calls WHERE state='scored'").fetchone()
            missing=db.execute("SELECT COUNT(*) FROM calls WHERE state='unobserved'").fetchone()[0]
            last=db.execute("SELECT ticker,side,due_at,state,success,outcome_price FROM calls WHERE state!='pending' ORDER BY created_at DESC LIMIT 1").fetchone()
        return dict(scored=tally['n'],wins=int(tally['wins'] or 0),unobserved=missing,last=dict(last) if last else None)


def load_bundle(source):
    root=Path(source).resolve()
    pointer=json.loads((root/POINTER).read_text())
    path=(root/pointer['model']).resolve()
    if not path.is_relative_to(root/'artifacts'):
        raise ValueError('Model path must be inside project artifacts')
    bundle=joblib.load(path)
    if bundle['schema']!=SCHEMA or bundle['feature_names']!=NAMES:
        raise ValueError('One-minute strike model schema mismatch')
    return bundle
