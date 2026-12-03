"""Symmetric spike/reversal diagnostics; no fraud attribution or trading rules."""

import json
from pathlib import Path
import sqlite3
import time

import numpy as np

from .lead_features import LEAD_NAMES
from .model import wilson,write_json


def live_diagnostic(base):
    values=dict(zip(LEAD_NAMES,json.loads(base['features'])))
    r10,r60=values['return_vol_10s'],values['return_vol_60s']
    impulse=r60-r10
    sign=1 if impulse>=0 else -1
    giveback=max(0.,-sign*r10/max(abs(impulse),1e-9))
    rejection=abs(impulse)>=3 and giveback>=.5
    spike=abs(r60)>=3 or abs(impulse)>=3
    state='spike_reversal' if rejection else 'spike' if spike else 'normal'
    brti=bool(values['brti_available'])
    agreement=((values['brti_distance_vol']>=0)==(values['live_distance_vol']>=0)) if brti else None
    return {'state':state,'source_created_at':base['created_at'],'expires_at':base['created_at']+10,
            'impulse_50s_vol':impulse,'return_10s_vol':r10,'giveback_fraction':giveback,
            'book_opposes_impulse':bool(sign*values['book_imbalance']<0),
            'flow_opposes_impulse':bool(sign*values['flow_10s']<0),
            'brti_available':brti,'brti_same_target_side':agreement,
            'meaning':'Diagnostic hypothesis only; a spike is not evidence of manipulation or a guaranteed reversal.'}


def record_live(root,store,base):
    risk=live_diagnostic(base)
    with store.db:
        store.db.execute('CREATE TABLE IF NOT EXISTS spike_observations '
                         '(ticker TEXT,slot INTEGER,details TEXT,PRIMARY KEY(ticker,slot))')
        store.db.execute('INSERT OR IGNORE INTO spike_observations VALUES (?,?,?)',
                         (base['ticker'],base['slot'],json.dumps(risk)))
    write_json(Path(root)/'artifacts/transfer/spike_watch.json',risk)
    db=sqlite3.connect(Path(root)/'data/research.sqlite3',timeout=2)
    try:
        with db:
            db.execute('INSERT INTO feed_status VALUES (?,?,?,?) ON CONFLICT(source) DO UPDATE SET '
                       'checked_at=excluded.checked_at,state=excluded.state,detail=excluded.detail',
                       ('diagnostic_spike_watch',base['created_at'],risk['state'],risk['meaning']))
    finally:db.close()
    return risk


def historical_check(root):
    db=sqlite3.connect((Path(root)/'data/history.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)
    try:
        end=db.execute('SELECT max(time) FROM candles').fetchone()[0]
        rows=db.execute('SELECT time,close,high,low FROM candles WHERE time>=? AND time<=? ORDER BY time',
                         (end-90*86400,end)).fetchall()
    finally:db.close()
    a=np.asarray(rows,dtype=float);t,c,h,l=a.T
    r=np.r_[0.,np.diff(np.log(c))*10000]
    sums=np.r_[0.,np.cumsum(r)];squares=np.r_[0.,np.cumsum(r*r)]
    i=np.arange(61,len(c)-5)
    mean_sum=sums[i]-sums[i-60]
    sigma=np.sqrt(np.maximum(((squares[i]-squares[i-60])-mean_sum**2/60)/59,.0001))
    candidates=i[(np.abs(r[i])>=3*sigma)&(np.abs(r[i])>=10)&(t[i+5]-t[i-61]==66*60)]
    events=[];last=-np.inf
    for index in candidates:
        if t[index]<last+300:continue
        last=t[index];direction=1 if r[index]>0 else -1
        next_move=direction*np.log(c[index+1]/c[index])*10000
        adverse=np.min(l[index+1:index+6]) if direction>0 else np.max(h[index+1:index+6])
        giveback=-direction*np.log(adverse/c[index])*10000/abs(r[index])
        events.append({'at':int(t[index]+60),'spike_bps':float(r[index]),'opposite_next_minute':bool(next_move<0),
                       'half_retraced_within_5m':bool(giveback>=.5),
                       'fully_retraced_at_5m_close':bool(direction*np.log(c[index+5]/c[index-1])<=0)})
    def fraction(key):
        wins=sum(e[key] for e in events)
        return {'events':wins,'fraction':wins/len(events) if events else None,'descriptive_wilson_95':wilson(wins,len(events))}
    result={'created_at':time.time(),'first_bar':int(t[0]),'last_bar':int(t[-1]),'spike_events':len(events),
            'definition':'Completed one-minute move >=3 prior-hour standard deviations and >=10 bps; '
                         'continuous inputs and five future bars required; five-minute event cooldown.',
            'opposite_next_minute':fraction('opposite_next_minute'),
            'half_retraced_within_5m':fraction('half_retraced_within_5m'),
            'fully_retraced_at_5m_close':fraction('fully_retraced_at_5m_close'),
            'limitations':['Retrospective Coinbase candle patterns, not official contract outcomes or executable trades.',
                           'Events can remain dependent; no evidence of fraud is inferred.',
                           'A temporary retracement is different from a losing 15-minute settlement.',
                           'Live sub-minute diagnostics are a separate hypothesis; neither changes entry rules.']}
    write_json(Path(root)/'data/reports/spike-patterns-2026-11-25.json',result)
    return result


if __name__=='__main__':
    print(json.dumps(historical_check(Path(__file__).resolve().parent.parent),indent=2))
