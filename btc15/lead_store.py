"""Recorded-before-outcome predictions and post-prediction executable quotes."""

import json
import math
from pathlib import Path
import sqlite3

import numpy as np

from .lead_features import LEAD_SCHEMA, LEAD_NAMES


class LeadStore:
    def __init__(self,path):
        Path(path).parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path,timeout=5)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS fast_predictions (
            ticker TEXT,slot INTEGER,created_at REAL,cutoff INTEGER,baseline_created_at REAL,close_time INTEGER,
            baseline_model_id TEXT,baseline_p REAL,shadow_id TEXT,shadow_p REAL,
            schema TEXT,features TEXT,feed_mode TEXT,origin TEXT,
            PRIMARY KEY(ticker,slot));
          CREATE INDEX IF NOT EXISTS fast_prediction_time ON fast_predictions(created_at);
          CREATE TABLE IF NOT EXISTS quotes (
            ticker TEXT,quote_at REAL,received_at REAL,yes_bid REAL,yes_ask REAL,no_bid REAL,no_ask REAL,
            fee REAL,slippage REAL,PRIMARY KEY(ticker,quote_at));
          CREATE TABLE IF NOT EXISTS quote_pairs (
            ticker TEXT,slot INTEGER,quote_at REAL,received_at REAL,
            yes_bid REAL,yes_ask REAL,no_bid REAL,no_ask REAL,fee REAL,slippage REAL,
            PRIMARY KEY(ticker,slot));
          CREATE TABLE IF NOT EXISTS outcomes (
            ticker TEXT PRIMARY KEY,close_time INTEGER,actual_yes INTEGER,confirmed_at REAL);
        ''')

    def add_prediction(self,forecast,features,mode,created,shadow_id=None,shadow_p=None,origin='live'):
        values=np.asarray(features,dtype=float)
        if (values.shape!=(len(LEAD_NAMES),) or not np.isfinite(values).all()
                or not forecast['forecast_created_at']<=created<min(forecast['forecast_cutoff']+60,forecast['close_time'])
                or origin not in ('live','reconstructed') or not 0<=forecast['p_yes']<=1
                or (shadow_p is not None and (not math.isfinite(shadow_p) or not 0<=shadow_p<=1 or not shadow_id))):
            raise ValueError('Invalid timestamped lead prediction')
        slot=int(created//5)*5
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO fast_predictions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(
                forecast['ticker'],slot,created,forecast['forecast_cutoff'],forecast['forecast_created_at'],forecast['close_time'],forecast['model_id'],
                forecast['p_yes'],shadow_id,shadow_p,LEAD_SCHEMA,json.dumps(values.tolist(),allow_nan=False),mode,origin))
        return slot

    def seed_inputs(self,source):
        """Copy observed inputs for a new trial without backdating its predictions."""
        if self.db.execute('SELECT count(*) FROM fast_predictions').fetchone()[0]:
            raise ValueError('Seed only a new experiment store; preserve live predictions')
        columns=('ticker,slot,created_at,cutoff,baseline_created_at,close_time,baseline_model_id,baseline_p,'
                 'shadow_id,shadow_p,schema,features,feed_mode,origin')
        rows=source.execute('SELECT ticker,slot,created_at,cutoff,baseline_created_at,close_time,'
                            'baseline_model_id,baseline_p,NULL,NULL,schema,features,feed_mode,"reconstructed" '
                            'FROM fast_predictions ORDER BY created_at').fetchall()
        with self.db:
            self.db.executemany('INSERT INTO fast_predictions ('+columns+') VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',rows)
        return len(rows)

    def observe_quote(self,quote,cfg,now):
        if (quote.get('source')!='Robinhood public quote feed' or not 0<=now-quote['quote_at']<=cfg.max_quote_age_seconds
                or quote.get('received_at',now)>now):
            return False
        numbers=[quote.get(k) for k in ('yes_bid','yes_ask','no_bid','no_ask')]
        if any(v is None or not math.isfinite(v) for v in numbers): return False
        yb,ya,nb,na=numbers
        if not (0<yb<=ya<1 and 0<nb<=na<1): return False
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO quotes VALUES (?,?,?,?,?,?,?,?,?)',(
                quote['ticker'],quote['quote_at'],now,*numbers,cfg.fee_per_contract,cfg.slippage_per_contract))
            # A quote must be timestamped after prediction creation, observed
            # within 10s, and fresh when received. Earlier cached quotes cannot
            # manufacture a claim that a model predicted before the market.
            pending=self.db.execute('SELECT ticker,slot FROM fast_predictions WHERE ticker=? AND created_at<=? '
                'AND created_at>=? AND close_time>? ORDER BY created_at',(
                    quote['ticker'],quote['quote_at'],now-10,quote['quote_at'])).fetchall()
            for row in pending:
                self.db.execute('INSERT OR IGNORE INTO quote_pairs VALUES (?,?,?,?,?,?,?,?,?,?)',(
                    row['ticker'],row['slot'],quote['quote_at'],now,*numbers,cfg.fee_per_contract,cfg.slippage_per_contract))
        return True

    def import_outcomes(self,rows,now):
        with self.db:
            for row in rows:
                if (row['actual_yes'] not in (0,1) or row['confirmed_at']>now or row['confirmed_at']<row['close_time']):
                    raise ValueError('A verified, already confirmed outcome is required')
                old=self.db.execute('SELECT actual_yes,close_time FROM outcomes WHERE ticker=?',(row['ticker'],)).fetchone()
                if old and (old['actual_yes']!=row['actual_yes'] or old['close_time']!=row['close_time']):
                    raise ValueError('Conflicting outcome; do not use this market')
                self.db.execute('INSERT OR IGNORE INTO outcomes VALUES (?,?,?,?)',(
                    row['ticker'],row['close_time'],row['actual_yes'],row['confirmed_at']))

    def examples(self,now,*,since=0,include_features=True):
        names=('ticker','slot','created_at','cutoff','baseline_created_at','close_time','baseline_model_id',
               'baseline_p','shadow_id','shadow_p','schema','feed_mode','origin')
        selected=','.join('p.'+name for name in names)+(',p.features' if include_features else '')
        return [dict(r) for r in self.db.execute('SELECT '+selected+',o.actual_yes,o.confirmed_at,'
            'q.quote_at,q.received_at,q.yes_bid,q.yes_ask,q.no_bid,q.no_ask,q.fee,q.slippage '
            'FROM fast_predictions p JOIN outcomes o ON p.ticker=o.ticker AND p.close_time=o.close_time '
            'LEFT JOIN quote_pairs q ON q.ticker=p.ticker AND q.slot=p.slot '
            'WHERE o.confirmed_at<=? AND p.created_at>=? AND p.created_at<p.close_time AND p.created_at<o.confirmed_at '
            'ORDER BY p.created_at',(now,since))]

    def counts(self):
        return dict(self.db.execute('SELECT count(*) snapshots,count(distinct ticker) markets,'
            'sum(origin="live") live_snapshots FROM fast_predictions').fetchone())

    def latest_live(self):
        row=self.db.execute('SELECT p.ticker,p.created_at,p.baseline_p,p.shadow_p,p.shadow_id,q.quote_at,'
            'q.yes_ask,q.no_ask FROM fast_predictions p LEFT JOIN quote_pairs q ON '
            'p.ticker=q.ticker AND p.slot=q.slot WHERE p.origin="live" ORDER BY p.created_at DESC LIMIT 1').fetchone()
        return dict(row) if row else None

    def crossing_report(self,threshold=.8):
        """First cheap >=80% shadow signal per market and later ask crossings."""
        rows=self.db.execute('SELECT p.*,q.quote_at,q.yes_ask,q.no_ask,q.fee,q.slippage FROM fast_predictions p '
            'JOIN quote_pairs q ON p.ticker=q.ticker AND p.slot=q.slot '
            'WHERE p.origin="live" AND p.shadow_p IS NOT NULL ORDER BY p.created_at').fetchall()
        seen=set();result=[]
        for r in rows:
            side='yes' if r['shadow_p']>=.5 else 'no';p=max(r['shadow_p'],1-r['shadow_p']);ask=r[side+'_ask']
            if p<threshold or ask>=threshold or p-ask-r['fee']-r['slippage']<.03 or r['ticker'] in seen: continue
            seen.add(r['ticker'])
            crossing=self.db.execute('SELECT quote_at FROM quotes WHERE ticker=? AND quote_at>? AND quote_at<? '
                'AND '+side+'_ask>=? ORDER BY quote_at LIMIT 1',(
                    r['ticker'],r['created_at'],r['close_time'],threshold)).fetchone()
            result.append({'ticker':r['ticker'],'predicted_at':r['created_at'],'shadow_probability':p,
                           'fast_model_id':r['shadow_id'],
                           'entry_ask':ask,'robinhood_reached_80_at':crossing['quote_at'] if crossing else None,
                           'observed_seconds_ahead':crossing['quote_at']-r['created_at'] if crossing else None})
        reached=[r['observed_seconds_ahead'] for r in result if r['observed_seconds_ahead'] is not None]
        return {'markets':len(result),'later_80pct_ask_observed':len(reached),'not_observed_or_still_pending':len(result)-len(reached),
                'mean_observed_seconds_ahead':sum(reached)/len(reached) if reached else None,
                'latest_markets':result[-10:],
                'note':'Missing crossings stay missing. Public quotes are not fills; exploratory probabilities are not validated confidence.'}
