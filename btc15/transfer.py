"""Prospective short-forecast -> 15-minute experiment. Never places orders.

Report: python -m btc15.transfer
Collect continuously: python -m btc15.transfer --watch
"""

import argparse
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

import numpy as np

from .lead_features import LEAD_NAMES
from .lead_learning import fast_probabilities,fit_fast,prospective_lead_gate,readonly
from .model import model_hash,write_json
from .spike_risk import record_live

TRANSFER_SCHEMA='btc15-short-forecast-transfer-v1'
TRANSFER_NAMES=LEAD_NAMES+('spot_logit','spot_residual_logit','spot_minutes_remaining','spot_age_tens_seconds')


def transfer_features(base,spot):
    at=base['created_at']
    if (spot is None or spot['origin']!='live' or spot.get('p_up') is None or not spot.get('model_id')
            or not spot['model_created_at']<=spot['created_at']<=at<spot['close_time']
            or at-spot['created_at']>15 or spot['window_start']!=base['cutoff']):
        raise ValueError('A fresh, already-issued one-minute forecast is required')
    def logit(p):
        if not math.isfinite(p) or not 0<=p<=1:raise ValueError('Invalid short-forecast probability')
        p=float(np.clip(p,1e-6,1-1e-6));return math.log(p/(1-p))
    x=json.loads(base['features']);p=logit(spot['p_up'])
    if len(x)!=len(LEAD_NAMES):raise ValueError('Wrong base feature schema')
    result=np.array(x+[p,p-logit(spot['diffusion_p']),(spot['close_time']-at)/60,(at-spot['created_at'])/10])
    if not np.isfinite(result).all():raise ValueError('Invalid transfer inputs')
    return np.clip(result,-40,40).tolist()


class TransferStore:
    def __init__(self,path):
        Path(path).parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path,timeout=5);self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('''CREATE TABLE IF NOT EXISTS predictions (
          ticker TEXT,slot INTEGER,created_at REAL,cutoff INTEGER,baseline_created_at REAL,close_time INTEGER,
          baseline_model_id TEXT,baseline_p REAL,shadow_id TEXT,shadow_p REAL,control_p REAL,
          schema TEXT,features TEXT,feed_mode TEXT,origin TEXT,source_created_at REAL,
          spot_created_at REAL,spot_close_time INTEGER,spot_model_id TEXT,spot_model_created_at REAL,
          actual_yes INTEGER,confirmed_at REAL,quote_at REAL,yes_ask REAL,no_ask REAL,fee REAL,slippage REAL,
          quote_received_at REAL,PRIMARY KEY(ticker,slot))''')

    def add(self,base,spot,now,model=None,control=None):
        if not base['created_at']<=now<min(base['created_at']+10,base['cutoff']+60,base['close_time']):
            raise ValueError('Base features are not current')
        x=transfer_features(base,spot)
        def prediction(m,values):
            if m is None or base['feed_mode'] not in m['supported_feed_modes']:return None
            if m['created_at']>now or m['latest_label_confirmation']>m['created_at']:
                raise ValueError('Noncausal transfer model')
            p=float(fast_probabilities(m,values)[0])
            return base['baseline_p'] if max(base['baseline_p'],1-base['baseline_p'])>=.8 else p
        p=prediction(model,x);cp=prediction(control,x[:len(LEAD_NAMES)])
        values=(base['ticker'],base['slot'],now,base['cutoff'],base['baseline_created_at'],base['close_time'],
                base['baseline_model_id'],base['baseline_p'],model['model_id'] if p is not None else None,p,cp,
                TRANSFER_SCHEMA,json.dumps(x),base['feed_mode'],'live',base['created_at'],spot['created_at'],
                spot['close_time'],spot['model_id'],spot['model_created_at'],None,None,None,None,None,None,None,None)
        with self.db:
            return self.db.execute('INSERT OR IGNORE INTO predictions VALUES ('+','.join('?' for _ in values)+')',values).rowcount==1

    def update_labels_and_quotes(self,lead,now):
        with self.db:
            for row in self.db.execute('SELECT * FROM predictions WHERE actual_yes IS NULL OR '
                    '(quote_at IS NULL AND created_at>=?)',(now-15,)).fetchall():
                outcome=lead.execute('SELECT actual_yes,confirmed_at FROM outcomes WHERE ticker=? AND close_time=? '
                    'AND confirmed_at<=?',(row['ticker'],row['close_time'],now)).fetchone()
                if outcome and outcome['confirmed_at']>=row['close_time']:
                    self.db.execute('UPDATE predictions SET actual_yes=?,confirmed_at=? WHERE ticker=? AND slot=?',
                        (*outcome,row['ticker'],row['slot']))
                if row['quote_at'] is not None:continue
                quote=lead.execute('SELECT * FROM quotes WHERE ticker=? AND quote_at>=? AND quote_at<? '
                    'AND received_at>=quote_at AND received_at<=? AND received_at<=? '
                    'AND received_at-quote_at<=5 ORDER BY quote_at,received_at LIMIT 1',
                    (row['ticker'],row['created_at'],row['close_time'],row['created_at']+10,now)).fetchone()
                if quote:
                    self.db.execute('UPDATE predictions SET quote_at=?,yes_ask=?,no_ask=?,fee=?,slippage=?,quote_received_at=? '
                        'WHERE ticker=? AND slot=?',(quote['quote_at'],quote['yes_ask'],quote['no_ask'],quote['fee'],
                            quote['slippage'],quote['received_at'],row['ticker'],row['slot']))

    def rows(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM predictions WHERE actual_yes IS NOT NULL ORDER BY created_at')]


def load_model(path,now,names):
    if not path.exists():return None
    m=json.loads(path.read_text())
    if (m.get('schema')!=TRANSFER_SCHEMA or m.get('feature_names')!=list(names) or m.get('model_id')!=model_hash(m)
            or m['created_at']>now or m['latest_label_confirmation']>m['created_at']):
        raise ValueError('Invalid transfer research model')
    return m


class TransferExperiment(threading.Thread):
    def __init__(self,root,stop):
        super().__init__(daemon=True,name='btc15-short-forecast-transfer')
        self.root,self.stop=Path(root),stop
        self.last_report=0.;self.last_status={}

    def step(self,store):
        now=time.time();directory=self.root/'artifacts/transfer'
        model=load_model(directory/'challenger.json',now,TRANSFER_NAMES)
        control=load_model(directory/'control.json',now,LEAD_NAMES)
        lead=readonly(self.root/'data/lead.sqlite3');spot=readonly(self.root/'data/spot_minute.sqlite3')
        state='collecting';detail=None
        try:
            store.update_labels_and_quotes(lead,now)
            base=lead.execute("SELECT * FROM fast_predictions WHERE origin='live' AND created_at>=? AND created_at<=? "
                'AND cutoff=? ORDER BY created_at DESC LIMIT 1',(now-10,now,int(now)//60*60)).fetchone()
            if base:
                base=dict(base)
                try:record_live(self.root,store,base)
                except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):pass
                short=spot.execute("SELECT p.*,w.close_time FROM spot_predictions p JOIN spot_windows w USING(window_start) "
                    "WHERE p.origin='live' AND p.p_up IS NOT NULL AND p.created_at<=? AND p.created_at>=? "
                    'AND p.window_start=? AND w.close_time>? ORDER BY p.created_at DESC LIMIT 1',
                    (base['created_at'],base['created_at']-15,base['cutoff'],base['created_at'])).fetchone()
                if short:store.add(base,dict(short),time.time(),model,control)
                else:state='waiting for a fresh issued one-minute forecast'
            else:state='waiting for current 15-minute inputs'
        finally:lead.close();spot.close()
        if now-self.last_report<60:
            return self.last_status
        rows=store.rows();count=len(set(r['ticker'] for r in rows))
        previous=directory/'training.json'
        previous_count=json.loads(previous.read_text()).get('eligible_contracts',0) if previous.exists() else 0
        if model is None and count>=max(500,previous_count+100):
            controls=[{**r,'features':json.dumps(json.loads(r['features'])[:len(LEAD_NAMES)])} for r in rows]
            control,control_info=fit_fast(controls,time.time(),feature_schema=TRANSFER_SCHEMA)
            model,info=fit_fast(rows,time.time(),feature_names=TRANSFER_NAMES,feature_schema=TRANSFER_SCHEMA)
            write_json(previous,{**info,'control':control_info,'automatic_activation':False})
            if model and control:
                write_json(directory/'control.json',control);write_json(directory/'challenger.json',model)
        total=store.db.execute('SELECT count(*),count(distinct ticker),sum(quote_at IS NOT NULL) FROM predictions').fetchone()
        index_rows=sum(json.loads(r['features'])[LEAD_NAMES.index('brti_available')]>0 for r in rows)
        report={'at':time.time(),'mode':'Research only; no automatic activation','state':state,'detail':detail,
                'snapshots':total[0],'markets':total[1],'quote_pairs':total[2] or 0,'labeled_markets':count,
                'required_training_markets':500,'labeled_snapshots_with_brti':index_rows,
                'next_step':'Collect real one-minute predictions before 15-minute decisions; never use their later outcomes as inputs',
                'model_id':model['model_id'] if model else None}
        if model and control:
            report['versus_minute']=prospective_lead_gate(rows,model)
            paired=[{**r,'baseline_p':r['control_p'],'baseline_created_at':r['created_at']} for r in rows if r['control_p'] is not None]
            report['versus_same_data_without_spot']=prospective_lead_gate(paired,model)
            report['qualified_for_review']=report['versus_minute']['promote'] and report['versus_same_data_without_spot']['promote']
        write_json(directory/'status.json',report)
        self.last_report,self.last_status=now,report
        return report

    def run(self):
        # One lock shared by the optional helper and future in-app worker.
        import msvcrt
        directory=self.root/'artifacts/transfer';directory.mkdir(parents=True,exist_ok=True)
        lock=(directory/'collector.lock').open('a+b')
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        try:
            try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:return
            store=TransferStore(self.root/'data/transfer.sqlite3')
            try:
                while not self.stop.is_set():
                    try:self.step(store)
                    except Exception as exc:
                        write_json(directory/'error.json',{'at':time.time(),'error':type(exc).__name__,
                                   'effect':'Research paused; trading unaffected'})
                    self.stop.wait(max(.25,5-time.time()%5+.25))
            finally:store.db.close()
        finally:lock.close()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--watch',action='store_true')
    args=parser.parse_args();root=Path(__file__).resolve().parent.parent
    worker=TransferExperiment(root,threading.Event())
    if args.watch:worker.run()
    else:
        path=root/'artifacts/transfer/status.json'
        print(path.read_text() if path.exists() else json.dumps({'state':'not started','command':'python -m btc15.transfer --watch'}))


if __name__=='__main__':main()
