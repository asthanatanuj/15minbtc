"""Corrected, separate prospective simulation of index/queue forecasts.

Issued forecasts precede quote pairing. Failed attempts never consume the
one-filled-position slot. The legacy trial and the account are not modified.
"""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from html import escape
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

from scipy.special import expit

from .fees import GOLD, sized_order
from .forecast_validation import quote_valid
from .index_queue import IndexQueueReader, predict, score
from .model import model_hash, write_json
from .paper import Settings
from .profitability import read_rows
from .profitability_lab import TrialStore, eligible


@dataclass(frozen=True)
class TrialSettings(Settings):
    """A full-minute research window without relaxing account configuration limits."""
    def __post_init__(self):
        if type(self.entry_grace_seconds) is not int or not 1<=self.entry_grace_seconds<=60:
            raise ValueError('Research entry validity must be 1 to 60 seconds')
        checked=asdict(self);checked['entry_grace_seconds']=min(self.entry_grace_seconds,30)
        Settings(**checked)  # Retain every other normal setting validation.


class TimingTrialStore(TrialStore):
    def __init__(self,path):
        super().__init__(path,GOLD)
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS emitted (
            trial TEXT,model TEXT,ticker TEXT,slot INTEGER,model_id TEXT,created_at REAL,
            cutoff REAL,close_time REAL,p_yes REAL,baseline_model_id TEXT,baseline_created_at REAL,
            snapshot TEXT,PRIMARY KEY(trial,model,ticker,slot));
          CREATE TABLE IF NOT EXISTS attempts (
            trial TEXT,policy TEXT,ticker TEXT,slot INTEGER,model_id TEXT,created REAL,cutoff REAL,
            close_time REAL,probability REAL,side TEXT,due REAL,deadline REAL,state TEXT,
            reason TEXT,recheck TEXT,PRIMARY KEY(trial,policy,ticker,slot));
        ''')

    def emit(self,trial,name,model_id,forecast,snapshot,p,created):
        if (not 0<=p<=1 or not math.isfinite(p) or not snapshot['as_of']<=created
                or not forecast['forecast_created_at']<=snapshot['as_of']
                or not forecast['forecast_cutoff']<=created<min(forecast['forecast_cutoff']+60,forecast['close_time'])):
            return False
        with self.db:
            result=self.db.execute('INSERT OR IGNORE INTO emitted VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (trial,name,forecast['ticker'],int(created//10)*10,model_id,created,
                 forecast['forecast_cutoff'],forecast['close_time'],p,forecast['model_id'],
                 forecast['forecast_created_at'],json.dumps(snapshot,allow_nan=False)))
        return result.rowcount==1

    def attempt(self,trial,policy,emitted,quote,now,cfg):
        if quote.get('ticker')!=emitted['ticker']:return False
        if self.db.execute('SELECT 1 FROM trial_entries WHERE trial=? AND policy=? AND ticker=?',
                           (trial,policy,emitted['ticker'])).fetchone():return False
        if self.db.execute("SELECT 1 FROM attempts WHERE trial=? AND policy=? AND ticker=? AND state='pending'",
                           (trial,policy,emitted['ticker'])).fetchone():return False
        horizon=int(policy.rsplit('_',1)[-1]);p=emitted['p_yes']
        row={**quote,'created_at':emitted['created_at'],'cutoff':emitted['cutoff'],'close_time':emitted['close_time']}
        if (not 0<=now-emitted['created_at']<=15 or not quote_valid(quote,now,cfg)
                or not 0<=now-quote['received_at']<=cfg.max_quote_age_seconds
                or not eligible(row,p,horizon,cfg)):return False
        due=now+5;deadline=min(emitted['cutoff']+cfg.entry_grace_seconds,emitted['close_time'])
        state='pending' if due<deadline else 'too_late'
        with self.db:
            result=self.db.execute('INSERT OR IGNORE INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (trial,policy,emitted['ticker'],emitted['slot'],emitted['model_id'],now,emitted['cutoff'],
                 emitted['close_time'],p,'yes' if p>=.5 else 'no',due,deadline,state,
                 None if state=='pending' else 'Insufficient time for five-second latency',None))
        return result.rowcount==1 and state=='pending'

    def process(self,trial,quotes,current,now,cfg):
        pending=self.db.execute("SELECT * FROM attempts WHERE trial=? AND state='pending'",(trial,)).fetchall()
        for a in pending:
            key=(trial,a['policy'],a['ticker'],a['slot'])
            def finish(state,reason,recheck=None):
                with self.db:self.db.execute('UPDATE attempts SET state=?,reason=?,recheck=? WHERE trial=? AND policy=? AND ticker=? AND slot=?',
                    (state,reason,json.dumps(recheck,allow_nan=False) if recheck else None,*key))
            if now>=a['deadline']:
                finish('expired','No timely executable observation');continue
            if now<a['due']:continue
            name=a['policy'].rsplit('_',1)[0];check=current.get((name,a['ticker']))
            if (not check or not a['created']<=check['created_at']<=now
                    or now-check['created_at']>5 or check['cutoff']!=a['cutoff']
                    or check['model_id']!=a['model_id']):continue
            p=check['p_yes']
            if not math.isfinite(p) or not 0<=p<=1:continue
            if ('yes' if p>=.5 else 'no')!=a['side'] or max(p,1-p)<cfg.confidence_threshold:
                finish('invalidated','Direction or confidence changed',check);continue
            candidates=[q for q in quotes.get(a['ticker'],[]) if quote_valid(q,now,cfg)
                and a['due']<=q['quote_at']<=q['received_at']<=now
                and 0<=now-q['received_at']<=cfg.max_quote_age_seconds]
            if not candidates:continue
            quote=max(candidates,key=lambda q:q['received_at'])
            row={**quote,'created_at':a['created'],'cutoff':a['cutoff'],'close_time':a['close_time']}
            if not eligible(row,p,int(a['policy'].rsplit('_',1)[-1]),cfg):
                finish('invalidated','Price, spread or value failed the recheck',check);continue
            quantity,cost=sized_order(quote[a['side']+'_ask']+quote['slippage'],cfg.max_spend_per_trade,GOLD,quote['fee'])
            if not quantity:finish('invalidated','Insufficient hypothetical budget',check);continue
            # The filled-position key and attempt update share one transaction.
            with self.db:
                inserted=self.db.execute('''INSERT OR IGNORE INTO trial_entries
                    (trial,policy,ticker,model_id,created,cutoff,close_time,side,probability,state,due,deadline,
                     quantity,entry_at,cost,entry_probability,fee_profile)
                    VALUES(?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?)''',
                    (trial,a['policy'],a['ticker'],a['model_id'],a['created'],a['cutoff'],a['close_time'],
                     a['side'],a['probability'],a['due'],a['deadline'],quantity,now,cost,p,GOLD)).rowcount
                self.db.execute('UPDATE attempts SET state=?,reason=?,recheck=? WHERE trial=? AND policy=? AND ticker=? AND slot=?',
                    ('filled' if inserted else 'duplicate','One hypothetical position per market',
                     json.dumps({**check,'fill_quote':quote},allow_nan=False),*key))

    def issued_summary(self,trial):
        rows=self.db.execute('''SELECT e.*,o.actual_yes FROM emitted e JOIN trial_outcomes o
            ON e.ticker=o.ticker AND e.close_time=o.close_time WHERE e.trial=? ORDER BY e.created_at''',(trial,)).fetchall()
        groups=defaultdict(list)
        for r in rows:groups[r['model']].append(dict(r))
        output={}
        for name,g in groups.items():
            result=score(g,[r['p_yes'] for r in g])
            result['issued_snapshots']=result.pop('minute_forecasts')
            result['snapshot_accuracy']=result.pop('minute_accuracy')
            output[name]=result
        return output

    def fixed_review(self,registry,now):
        end=registry.get('evaluation_end',float('inf'))
        if now>=end and not self.db.execute('SELECT 1 FROM trial_reviews WHERE trial=?',(registry['trial_id'],)).fetchone():
            pending=self.db.execute('''SELECT COUNT(DISTINCT e.ticker) FROM emitted e
                LEFT JOIN trial_outcomes o ON e.ticker=o.ticker AND e.close_time=o.close_time
                WHERE e.trial=? AND e.close_time<=? AND o.ticker IS NULL''',(registry['trial_id'],end)).fetchone()[0]
            if pending:return {'state':'waiting_for_official_outcomes','unlabeled_emitted_markets':pending,
                               'eligible_for_manual_review':False}
        review=super().fixed_review(registry,now)
        if review['state']=='review_frozen' and 'issued_validation' not in review:
            review['issued_validation']=self.issued_summary(registry['trial_id'])
            with self.db:self.db.execute('UPDATE trial_reviews SET payload=? WHERE trial=?',
                (json.dumps(review),registry['trial_id']))
        return review


def latest_index_queue(path,now):
    try:
        status=json.loads(Path(path).read_text())
        row=status.get('latest',{}).get('index_queue')
        if row and row['created_at']<=now<min(row['created_at']+15,row['cutoff']+60,row['close_time']):
            return {'ticker':row['ticker'],'slot':row['slot'],'created_at':row['created_at'],
                'cutoff':row['cutoff'],'baseline_created_at':row['baseline_created_at'],'close_time':row['close_time'],
                'baseline_model_id':row['baseline_model_id'],'baseline_p':None,'shadow_id':row['model_id'],
                'shadow_p':row['p_yes']}
    except (OSError,ValueError,TypeError,KeyError):pass
    return None


def write_report(root,status):
    write_json(root/'artifacts/index_queue/status.json',status)
    destination=root/'data/reports/index-queue/live.html';destination.parent.mkdir(parents=True,exist_ok=True)
    destination.write_text("<!doctype html><meta charset='utf-8'><title>Index and queue trial</title>"
        "<style>body{font:16px system-ui;max-width:1100px;margin:35px auto}pre{white-space:pre-wrap}</style>"
        '<h1>Index + queue model and corrected entries</h1>'
        '<p>Separate hypothetical trials. No real orders, account debits or buy alerts. '
        'Predictions are issued every ten seconds, with a current-input recheck at hypothetical entry. '
        'Five-second latency and fresh later source quotes remain required. Entry validity ends at the next minute. '
        'Failed attempts do not block later attempts. Filled positions remain limited to one per market and policy.</p>'
        '<p><a href="../profitability/live.html">Legacy frozen comparison</a></p><pre>'
        +escape(json.dumps(status,indent=2))+'</pre>',encoding='utf-8')


class IndexQueueLab(threading.Thread):
    def __init__(self,root,stop,cfg):
        super().__init__(daemon=True,name='btc15-index-queue-v2')
        self.root,self.stop,self.cfg=Path(root),stop,cfg

    def run(self):
        path=self.root/'artifacts/index_queue_trial.json'
        if not path.exists():return
        registry=json.loads(path.read_text());model=json.loads((self.root/registry['model_path']).read_text())
        if (model_hash(model)!=registry['model_id'] or model['created_at']>registry['created_at']):
            raise ValueError('Index/queue trial model checksum or availability mismatch')
        cfg=TrialSettings(**{**asdict(self.cfg),**registry['entry_settings']})
        store=TimingTrialStore(self.root/'data/index_queue_trials.sqlite3')
        reader=IndexQueueReader(self.root/'data/research.sqlite3');last_slot=None;last_report=0
        status={'trial':registry,'mode':'Research only; new probabilities never control account entries',
            'latest':{},'automatic_promotion':False,'limitations':'Hypothetical fills; public RH depth/actual fills unknown; independent $10 stakes per policy, no account cash/daily-loss caps. Historical training is not prospective evidence.'}
        try:
            while not self.stop.is_set():
                now=time.time();current={}
                try:
                    rows=read_rows(self.root/'data/paper.sqlite3','SELECT details FROM minute_forecasts WHERE cutoff='+str(int(now)//60*60)+' ORDER BY cutoff DESC LIMIT 1')
                    f=json.loads(rows[0]['details']) if rows else None
                    if (f and f['model_id']==registry['baseline_model_id'] and f['forecast_created_at']<=now<f['close_time']
                            and f['close_time']<=registry['evaluation_end'] and now<registry['evaluation_end']):
                        snapshot=reader.snapshot(f,now)
                        probabilities={'baseline':f['p_yes'],'index_queue':predict(model,snapshot),
                            'gaussian_index':float(expit(snapshot['offset']))}
                        ids={'baseline':f['model_id'],'index_queue':model['model_id'],'gaussian_index':registry['gaussian_model_id']}
                        created=time.time();slot=int(created//10)*10
                        current={(name,f['ticker']):{'p_yes':p,'created_at':created,'cutoff':f['forecast_cutoff'],
                            'model_id':ids[name],'snapshot':snapshot} for name,p in probabilities.items()}
                        if slot!=last_slot:
                            for name,p in probabilities.items():store.emit(registry['trial_id'],name,ids[name],f,snapshot,p,created)
                            live=store.db.execute('SELECT * FROM emitted WHERE trial=? AND slot=? AND ticker=?',
                                (registry['trial_id'],slot,f['ticker'])).fetchall()
                            status.update(updated_at=created,latest={r['model']:{k:r[k] for k in r.keys() if k!='snapshot'} for r in live})
                            # Publish new probabilities immediately; larger metrics/HTML
                            # refresh independently, without delaying the live cards.
                            write_json(self.root/'artifacts/index_queue/status.json',status)
                            last_slot=slot
                        status['input_state']='index and queue' if snapshot['queue_available'] else 'index/trades fallback; queue coverage missing'
                        status.pop('error',None)
                    recent=read_rows(self.root/'data/lead.sqlite3','SELECT * FROM quotes WHERE received_at>='+str(now-20))
                    quotes=defaultdict(list)
                    for q in recent:quotes[q['ticker']].append(q)
                    emitted=store.db.execute('SELECT * FROM emitted WHERE trial=? AND created_at>=? ORDER BY created_at',
                        (registry['trial_id'],now-15)).fetchall()
                    for raw in emitted:
                        raw=dict(raw)
                        choices=[q for q in quotes.get(raw['ticker'],[]) if quote_valid(q,now,cfg)
                            and raw['created_at']<=q['quote_at'] and 0<=now-q['received_at']<=cfg.max_quote_age_seconds]
                        if not choices:continue
                        q=min(choices,key=lambda q:q['received_at']);row={**raw,**q}
                        store.forecast(registry['trial_id'],raw['model'],raw['model_id'],row,raw['p_yes'],now)
                        for horizon in (15,5):store.attempt(registry['trial_id'],raw['model']+'_'+str(horizon),raw,q,now,cfg)
                    store.process(registry['trial_id'],quotes,current,time.time(),cfg)
                except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                    status.update(input_state='waiting for valid inputs',error=type(exc).__name__+': '+str(exc)[:160])
                try:
                    if time.time()-last_report>=10:
                        now=time.time();pending=store.db.execute("SELECT MIN(entry_at) FROM trial_entries WHERE state='open'").fetchone()[0]
                        all_quotes=defaultdict(list)
                        if pending:
                            for q in read_rows(self.root/'data/lead.sqlite3','SELECT * FROM quotes WHERE received_at>='+str(pending)):
                                all_quotes[q['ticker']].append(q)
                        store.settle(read_rows(self.root/'data/feedback.sqlite3','SELECT * FROM outcomes'),all_quotes,now,cfg)
                        latest=store.db.execute('SELECT * FROM emitted WHERE trial=? AND created_at>=? ORDER BY created_at',
                            (registry['trial_id'],now-15)).fetchall()
                        review=store.fixed_review(registry,now)
                        policies=store.summary(registry['trial_id'],registry['primary_policy'])
                        for name,policy in policies.items():
                            policy['descriptive_screen_passed']=policy['eligible_for_manual_review']
                            policy['eligible_for_manual_review']=(name==registry['primary_policy']
                                and review['state']=='review_frozen' and review['eligible_for_manual_review'])
                        status.update(updated_at=now,latest={r['model']:{k:r[k] for k in r.keys() if k!='snapshot'} for r in latest},
                            issued_validation=store.issued_summary(registry['trial_id']),
                            quote_paired_validation=store.prediction_summary(registry['trial_id']),
                            policies=policies,
                            attempt_states=dict(Counter(r[0] for r in store.db.execute('SELECT state FROM attempts WHERE trial=?',(registry['trial_id'],)))),
                            development_review_due=now>=registry['development_review_at'],
                            fixed_review=review)
                        write_report(self.root,status);last_report=now
                except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
                    import logging
                    logging.exception('Index/queue report skipped a poll')
                self.stop.wait(1)
        finally:reader.close();store.db.close()
