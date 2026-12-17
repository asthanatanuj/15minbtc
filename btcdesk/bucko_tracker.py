"""Record live model calls, Bucko confluence and the existing +60s outcomes.

Run python -B -m btcdesk.bucko_tracker from the comprehensive site checkout.
The tracker reads the loopback workspace API and its existing feedback database.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import csv
from datetime import datetime, timezone
import hashlib
import html
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit

import requests

from btc15.desktop_recovery import collector_slot
from . import bucko_combinations
from .paths import ROOT, Paths


RULES = {
    'version': 'bucko-model-confirmed-v1',
    'chart_timeframe_seconds': 10,
    'model_call_max_age_seconds': 10,
    'max_confirmed_setup_age_seconds': 30,
    'chart_bar_max_age_seconds': 20,
    'minimum_model_confidence': .5,
    'minimum_timeframe_sum': 2,
    'require_15m_bias': True,
    'minimum_range_60s_dollars': 25,
    'minimum_efficiency_3m': .15,
    'minimum_volume_30s_dollars': 30000,
    'minimum_flow_ratio_30s': 1.5,
    'minimum_opposing_zone_room_dollars': 15,
    'accepted_setup_grades': ['A', 'B'],
    'minimum_setup_score': 7,
    'horizon_seconds': 60,
    'endpoint': 'Original model call +60s; Coinbase price at/above strike for UP, below for DOWN',
}
RULE_ID = hashlib.sha256(json.dumps(RULES,sort_keys=True).encode()).hexdigest()[:16]
LOG = logging.getLogger(__name__)


def number(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def finite(value):
    """Keep the saved snapshot JSON valid without inventing missing numbers."""
    if isinstance(value,dict):
        return {str(k):finite(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)):
        return [finite(v) for v in value]
    if isinstance(value,float) and not math.isfinite(value):
        return None
    return value


def utc(at):
    return datetime.fromtimestamp(float(at),timezone.utc).isoformat()


def evaluate(snapshot,now):
    """Freeze indicators from the first fresh observation of one model call."""
    model=snapshot.get('strike_minute') or {}
    market=snapshot.get('market') or {}
    if model.get('state')!='ready':
        return None,'model_not_ready'
    fields=('created_at','due_at','close_time','strike','spot','p_up')
    if any(not number(model.get(k)) for k in fields):
        return None,'invalid_model_fields'
    if model.get('side') not in ('UP','DOWN') or not model.get('ticker') or not model.get('model_id'):
        return None,'invalid_call_identity'
    created,due=model['created_at'],model['due_at']
    if not 0<=now-created<=RULES['model_call_max_age_seconds'] or due<=now:
        return None,'call_observed_too_late'
    if abs(due-created-60)>.001 or due>model['close_time'] or model['strike']<=0 or model['spot']<=0:
        return None,'invalid_call_deadline'
    if market.get('ticker')!=model['ticker'] or not number(market.get('strike')) or abs(market['strike']-model['strike'])>1e-6:
        return None,'contract_mismatch'
    if not 0<=model['p_up']<=1:
        return None,'invalid_probability'
    side=model['side']
    if side!=('UP' if model['p_up']>=.5 else 'DOWN'):
        return None,'probability_side_mismatch'
    confidence=max(model['p_up'],1-model['p_up'])
    oracle=snapshot.get('oracle') or {}
    flow=oracle.get('flow') or {}
    chop=oracle.get('chop') or {}
    tf=oracle.get('tf') or {}
    health=snapshot.get('feed_health') or {}
    sign=1 if side=='UP' else -1
    expected_side='YES' if side=='UP' else 'NO'
    expected_lean='BULLISH' if side=='UP' else 'BEARISH'
    # The renderer can include a partial bar. Confirmed setup timestamps remain
    # the admission gate and are never accepted before their continuation closes.
    bar_at=oracle.get('bar_close_ts')
    chart_fresh=number(bar_at) and -RULES['chart_timeframe_seconds']<=now-bar_at<=RULES['chart_bar_max_age_seconds']
    chart_fresh=chart_fresh and not health.get('bars_stale',False) and not snapshot.get('error')
    room=oracle.get('room_up' if sign==1 else 'room_down')
    zone_key='supply_zones' if sign==1 else 'demand_zones'
    price=oracle.get('price')
    into_fresh=False
    opposing_zones=snapshot.get(zone_key) or []
    if number(price):
        into_fresh=any(number(z.get('level')) and not z.get('weakened') and
            0<sign*(z['level']-price)<=15 for z in opposing_zones)
    def direction(period):
        d=(tf.get(period) or {}).get('dir')
        return int(d) if d in (-1,0,1) else None
    dirs=[direction(period) for period in ('15s','1m','3m','15m')]
    alignment=all(d is not None for d in dirs) and sign*sum(dirs)>=RULES['minimum_timeframe_sum']
    directional_flow=[]
    for seconds in (15,30,60):
        buy,sell=flow.get(f'buy_{seconds}s'),flow.get(f'sell_{seconds}s')
        if not number(buy) or not number(sell) or min(buy,sell)<0:
            directional_flow.append(False)
        elif seconds==30:
            directional_flow.append((buy>RULES['minimum_flow_ratio_30s']*sell) if sign==1 else
                                    (sell>RULES['minimum_flow_ratio_30s']*buy))
        else:
            directional_flow.append(buy>=sell if sign==1 else sell>=buy)
    volume=flow.get('buy_30s',0)+flow.get('sell_30s',0) if all(number(flow.get(k)) for k in ('buy_30s','sell_30s')) else None
    current_flags={
        'chart_fresh':bool(chart_fresh),
        'model_confidence':confidence>=RULES['minimum_model_confidence'],
        'directional_lean':oracle.get('lean')==expected_lean,
        'timeframe_alignment':bool(alignment),
        'bias_15m':direction('15m')==sign,
        'range_60s':number(chop.get('range_60s')) and chop['range_60s']>=RULES['minimum_range_60s_dollars'],
        'efficiency_3m':number(chop.get('efficiency_3m')) and chop['efficiency_3m']>=RULES['minimum_efficiency_3m'],
        'volume_30s':number(volume) and volume>=RULES['minimum_volume_30s_dollars'],
        'flow_30s':directional_flow[1],
        'flow_15s_60s':directional_flow[0] and directional_flow[2],
        'room':room is None or (number(room) and room>=RULES['minimum_opposing_zone_room_dollars']),
        'fresh_zone_clear':not into_fresh and not oracle.get('into_fresh_zone',False),
    }
    candidates=[]
    for signal in snapshot.get('signals') or []:
        close=signal.get('close_ts')
        if (signal.get('side')==expected_side and number(close) and 0<=now-close<=RULES['max_confirmed_setup_age_seconds']
                and close>=created-RULES['max_confirmed_setup_age_seconds']):
            candidates.append(signal)
    setup=max(candidates,key=lambda s:s['close_ts']) if candidates else None
    setup_flags={
        'confirmed_zone_setup':bool(setup and setup.get('setup') in ('break_supply','reject_demand','break_demand','reject_supply')),
        'grade_ab':bool(setup and setup.get('grade') in RULES['accepted_setup_grades']),
        'setup_score':bool(setup and number(setup.get('score')) and setup['score']>=RULES['minimum_setup_score']),
        'continuation':bool(setup and setup.get('continuation')),
        'setup_fresh_zone_clear':bool(setup and not setup.get('fresh_zone_blocked',False)),
    }
    flags=current_flags|setup_flags
    context_ok=all(current_flags.values())
    bucko_ok=context_ok and all(setup_flags.values())
    saved={k:snapshot.get(k) for k in ('tf_seconds','oracle','market','supply_zones','demand_zones','fvgs','analytics','feed_health','session')}
    saved['signals']=(snapshot.get('signals') or [])[-12:]
    saved['model_call']={k:model.get(k) for k in ('ticker','model_id',*fields,'side','confidence')}
    saved['selected_setup']=setup
    return dict(ticker=model['ticker'],model_id=model['model_id'],created_at=created,observed_at=now,due_at=due,
        strike=model['strike'],spot=model['spot'],side=side,p_up=model['p_up'],confidence=confidence,
        context_ok=int(context_ok),bucko_ok=int(bucko_ok),flags=flags,snapshot=finite(saved),
        failed=[key for key,value in flags.items() if not value],setup=setup),None


class Tracker:
    def __init__(self,state,output):
        self.state=Path(state)
        self.output=Path(output)
        self.state.mkdir(parents=True,exist_ok=True)
        self.output.mkdir(parents=True,exist_ok=True)
        self.db_path=self.state/'bucko-tracker.sqlite3'
        self.feedback_path=self.state/'strike-minute-feedback.sqlite3'
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS cases (
                    id INTEGER PRIMARY KEY, rule_id TEXT NOT NULL, ticker TEXT NOT NULL, model_id TEXT NOT NULL,
                    created_at REAL NOT NULL, observed_at REAL NOT NULL, due_at REAL NOT NULL,
                    strike REAL, spot REAL, side TEXT, p_up REAL, confidence REAL,
                    context_ok INTEGER, bucko_ok INTEGER, flags_json TEXT, snapshot_json TEXT,
                    state TEXT DEFAULT 'pending', success INTEGER, current_side_success INTEGER,
                    outcome_price REAL, outcome_at REAL, detail TEXT,
                    UNIQUE(rule_id,ticker,model_id,created_at));
                CREATE INDEX IF NOT EXISTS tracker_pending ON cases(rule_id,state,due_at);
                CREATE TABLE IF NOT EXISTS rules (id TEXT PRIMARY KEY, definition TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS coverage (rule_id TEXT PRIMARY KEY, started_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS health (id INTEGER PRIMARY KEY CHECK(id=1), checked_at REAL, state TEXT, detail TEXT);
            ''')
            db.execute('INSERT OR IGNORE INTO rules VALUES(?,?)',(RULE_ID,json.dumps(RULES,sort_keys=True)))
            db.execute('INSERT OR IGNORE INTO coverage VALUES(?,?)',(RULE_ID,time.time()))
            bucko_combinations.initialize(db)

    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.db_path,timeout=10)
        db.row_factory=sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self,snapshot,now):
        case,reason=evaluate(snapshot,now)
        if case is None:
            return False,reason
        with self.connect() as db:
            cursor=db.execute('''INSERT OR IGNORE INTO cases(rule_id,ticker,model_id,created_at,observed_at,due_at,
                strike,spot,side,p_up,confidence,context_ok,bucko_ok,flags_json,snapshot_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (RULE_ID,case['ticker'],case['model_id'],case['created_at'],case['observed_at'],case['due_at'],
                 case['strike'],case['spot'],case['side'],case['p_up'],case['confidence'],case['context_ok'],case['bucko_ok'],
                 json.dumps(case['flags'],sort_keys=True),json.dumps(case['snapshot'],allow_nan=False)))
            return cursor.rowcount==1,None

    def resolve(self,now):
        changed=0
        source=None
        if self.feedback_path.is_file():
            source=sqlite3.connect(self.feedback_path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
            source.row_factory=sqlite3.Row
        try:
            with self.connect() as db:
                rows=db.execute("SELECT * FROM cases WHERE rule_id=? AND state='pending' AND due_at<=?",(RULE_ID,now)).fetchall()
                for row in rows:
                    original=source.execute('SELECT * FROM calls WHERE ticker=? AND model_id=? AND created_at=?',
                        (row['ticker'],row['model_id'],row['created_at'])).fetchone() if source else None
                    if original and original['state']=='scored':
                        valid=(original['due_at']==row['due_at'] and original['strike']==row['strike'] and
                               original['side']==row['side'] and number(original['outcome_price']) and original['outcome_price']>0 and
                               number(original['outcome_at']) and row['due_at']-5<=original['outcome_at']<=row['due_at'])
                        if not valid:
                            db.execute("UPDATE cases SET state='unobserved',detail='source_outcome_conflict' WHERE id=?",(row['id'],))
                        else:
                            above=original['outcome_price']>=row['strike']
                            success=int(above if row['side']=='UP' else not above)
                            baseline=int(above==(row['spot']>=row['strike']))
                            db.execute("UPDATE cases SET state='scored',success=?,current_side_success=?,outcome_price=?,outcome_at=? WHERE id=?",
                                       (success,baseline,original['outcome_price'],original['outcome_at'],row['id']))
                        changed+=1
                    elif (original and original['state']=='unobserved') or now-row['due_at']>30:
                        db.execute("UPDATE cases SET state='unobserved',detail='endpoint_not_observed' WHERE id=?",(row['id'],))
                        changed+=1
        finally:
            if source:
                source.close()
        return changed

    def heartbeat(self,state,detail,now):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO health VALUES(1,?,?,?)',(now,state,detail[:500]))

    def summary(self):
        now=time.time()
        with self.connect() as db:
            cases=[dict(r) for r in db.execute('SELECT * FROM cases WHERE rule_id=? ORDER BY created_at',(RULE_ID,))]
            health=db.execute('SELECT * FROM health WHERE id=1').fetchone()
            started=db.execute('SELECT started_at FROM coverage WHERE rule_id=?',(RULE_ID,)).fetchone()[0]
            studies=bucko_combinations.summarize(db,cases,RULE_ID,now)
        cohorts={}
        for name,selected in [('model_only',cases),('model_with_context',[r for r in cases if r['context_ok']]),
                              ('model_plus_bucko',[r for r in cases if r['bucko_ok']])]:
            scored=[r for r in selected if r['state']=='scored']
            correct=sum(r['success'] for r in scored)
            baseline=sum(r['current_side_success'] for r in scored)
            cohorts[name]=dict(calls=len(selected),scored=len(scored),correct=correct,incorrect=len(scored)-correct,
                success_rate=correct/len(scored) if scored else None,current_side_rate=baseline/len(scored) if scored else None,
                pending=sum(r['state']=='pending' for r in selected),unobserved=sum(r['state']=='unobserved' for r in selected),
                markets=len({r['ticker'] for r in selected}),
                by_side={side:dict(scored=sum(r['side']==side for r in scored),correct=sum(r['success'] for r in scored if r['side']==side)) for side in ('UP','DOWN')})
        failures=Counter(key for row in cases for key,value in json.loads(row['flags_json']).items() if not value)
        indicator_results={}
        for flag in sorted({k for row in cases for k in json.loads(row['flags_json'])}):
            groups={}
            for label,wanted in (('passed',True),('failed',False)):
                scored=[row for row in cases if row['state']=='scored' and json.loads(row['flags_json']).get(flag)==wanted]
                correct=sum(row['success'] for row in scored)
                groups[label]=dict(scored=len(scored),correct=correct,success_rate=correct/len(scored) if scored else None)
            indicator_results[flag]=groups
        source_calls=None
        if self.feedback_path.is_file():
            with closing(sqlite3.connect(self.feedback_path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as source:
                source_calls=source.execute('SELECT COUNT(*) FROM calls WHERE created_at>=?',
                                           (started-RULES['model_call_max_age_seconds'],)).fetchone()[0]
        return dict(rule_id=RULE_ID,rules=RULES,updated_at=now,health=dict(health) if health else None,
            cohorts=cohorts,filtered_out=len(cases)-cohorts['model_plus_bucko']['calls'],filter_failures=dict(failures),
            indicator_results=indicator_results,
            combination_studies=studies,
            coverage={'started_at':started,'source_calls_since_start':source_calls,'captured_fresh_calls':len(cases),
                      'not_captured':max(0,source_calls-len(cases)) if source_calls is not None else None},
            first_call_utc=utc(cases[0]['created_at']) if cases else None,
            latest=[{k:r[k] for k in ('ticker','created_at','due_at','side','confidence','context_ok','bucko_ok','state','success','outcome_price')} for r in cases[-20:]][::-1],
            measurement='Classification at original call +60s. Calls and conditions are recorded prospectively. Quote fills and trading P&L are outside this score.')

    def export(self):
        summary=self.summary()
        write_text(self.output/'summary.json',json.dumps(summary,indent=2,allow_nan=False))
        with self.connect() as db:
            rows=[dict(r) for r in db.execute('SELECT * FROM cases WHERE rule_id=? ORDER BY created_at',(RULE_ID,))]
        columns=['ticker','model_id','created_at','observed_at','due_at','side','confidence','strike','spot',
                 'context_ok','bucko_ok','state','success','current_side_success','outcome_price','outcome_at','detail','flags_json']
        buffer=io.StringIO(newline='')
        writer=csv.DictWriter(buffer,fieldnames=columns,extrasaction='ignore')
        writer.writeheader();writer.writerows(rows)
        write_text(self.output/'calls.csv',buffer.getvalue())
        write_text(self.output/'combinations.csv',bucko_combinations.export_csv(summary['combination_studies']))
        write_text(self.output/'combination-study.json',json.dumps(summary['combination_studies'],indent=2,allow_nan=False))
        write_text(self.output/'live.html',render_report(summary))
        write_text(self.output/'report.html',render_report(summary,embedded=True))
        return summary


def write_text(path,text):
    temporary=path.with_name(path.name+f'.{os.getpid()}.tmp')
    temporary.write_text(text,encoding='utf-8')
    for attempt in range(8):
        try:
            temporary.replace(path)
            return
        except PermissionError:
            if attempt==7:
                raise
            time.sleep(.02*(attempt+1))


def render_report(summary,embedded=False):
    def percent(value):
        return f'{100*value:.1f}%' if value is not None else '—'
    def escape(value):
        return html.escape(str(value))
    rows=[]
    labels={'model_only':'Model calls','model_with_context':'Model + aligned chart context','model_plus_bucko':'Model + confirmed Bucko setup'}
    for key,cohort in summary['cohorts'].items():
        values=[labels[key],cohort['calls'],cohort['scored'],cohort['correct'],cohort['incorrect'],
                percent(cohort['success_rate']),percent(cohort['current_side_rate']),cohort['pending'],cohort['unobserved']]
        rows.append('<tr>'+''.join('<td>'+escape(v)+'</td>' for v in values)+'</tr>')
    failures=''.join(f'<li>{escape(k.replace("_"," "))} · {v}</li>' for k,v in sorted(summary['filter_failures'].items(),key=lambda item:-item[1]))
    indicator_rows=[]
    for name,groups in summary['indicator_results'].items():
        passed,failed=groups['passed'],groups['failed']
        values=[name.replace('_',' '),passed['scored'],percent(passed['success_rate']),failed['scored'],percent(failed['success_rate'])]
        indicator_rows.append('<tr>'+''.join('<td>'+escape(v)+'</td>' for v in values)+'</tr>')
    latest=[]
    for row in summary['latest']:
        values=[utc(row['created_at']),row['ticker'],row['side'],percent(row['confidence']),
                'Qualified' if row['bucko_ok'] else 'Filtered',row['state'],
                ('Correct' if row['success'] else 'Incorrect') if row['success'] is not None else '—']
        latest.append('<tr>'+''.join('<td>'+escape(v)+'</td>' for v in values)+'</tr>')
    health=summary.get('health') or {}
    coverage=summary['coverage']
    heartbeat=utc(health['checked_at']) if health.get('checked_at') else 'Waiting'
    downloads=('<p>Full CSV and JSON downloads are available in the Desktop tracker report.</p>' if embedded else
               '<p><a href="calls.csv">Download calls CSV</a> · <a href="summary.json">Summary JSON</a> · <a href="http://127.0.0.1:8787/#chart">Open Live terminal</a></p>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="15"><title>Bucko model signal tracker</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;background:#10191f;color:#e0e9ec;max-width:1180px;margin:32px auto;padding:0 20px}}h1{{font-size:28px;margin-bottom:4px}}h2{{font-size:19px;margin-top:32px}}p{{color:#a0b2bc}}.scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}th,td{{text-align:left;padding:12px;border-bottom:1px solid #2c3b44;white-space:nowrap}}th{{color:#80cde5}}small{{color:#a0b2bc}}a{{color:#80cde5}}li{{margin:5px 0}}</style></head><body>
<h1>Bucko model signal tracker</h1><p>Model direction + zones + the chart’s existing confluence rules</p>
<p><b>{escape(health.get('state','Starting'))}</b> · Last check {escape(heartbeat)}<br>{escape(health.get('detail',''))}</p>
<div class="scroll"><table><thead><tr>{''.join('<th>'+v+'</th>' for v in ['Group','Calls','Scored','Correct','Incorrect','Success','Current-side baseline','Pending','Unobserved'])}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<p>Success means Coinbase is on the called side of the original strike at the model’s +60s deadline. UP includes equality. Conditions are frozen at the first fresh observation of each call.</p>
<p>The confirmed setup requires a matching, closed A/B supply/demand breakout or rejection within 30 seconds, continuation, aligned 15s/1m/3m/15m direction, matching 15m bias and lean, directional dollar flow, clear chop, sufficient volume and room, and clearance from a fresh opposing zone. The chart’s A/B grade includes its FVG and zone-touch scoring.</p>
<p>Missing endpoints remain unobserved. Repeated chart refreshes add no calls. These are signal-classification results. Calls in one market can be correlated.</p>
<p>Coverage since tracker start · {coverage['captured_fresh_calls']} fresh calls captured · {coverage['not_captured'] if coverage['not_captured'] is not None else '—'} source calls not captured. Capture gaps stay visible.</p>
{bucko_combinations.render_studies(summary.get('combination_studies',[]),downloads=not embedded)}
<h2>Recent calls</h2><div class="scroll"><table><thead><tr>{''.join('<th>'+v+'</th>' for v in ['Call time UTC','Market','Side','Confidence','Bucko filter','State','Result'])}</tr></thead><tbody>{''.join(latest) or '<tr><td colspan="7">Waiting for the next fresh model call</td></tr>'}</tbody></table></div>
<h2>Filter counts</h2><ul>{failures or '<li>No calls recorded yet</li>'}</ul>
<h2>Results by condition</h2><div class="scroll"><table><thead><tr><th>Condition</th><th>Passed · scored</th><th>Success</th><th>Failed · scored</th><th>Success</th></tr></thead><tbody>{''.join(indicator_rows)}</tbody></table></div>
<p>These condition groups overlap. Their rates describe the recorded calls and do not isolate the cause of a result.</p>
{downloads}
<small>Rules {escape(RULE_ID)} · Report refreshes every 15 seconds. {escape(summary['measurement'])}</small></body></html>'''


class WorkspaceClient:
    def __init__(self,url,state):
        parsed=urlsplit(url)
        if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost') or parsed.username or parsed.password or parsed.path not in ('','/'):
            raise ValueError('Use the local workspace URL on loopback')
        self.url=url.rstrip('/')
        self.state=Path(state)
        self.session=requests.Session()
        self.session.trust_env=False

    def snapshot(self):
        response=self.session.get(self.url+'/api/state?tf=10&show_c=1',timeout=12,allow_redirects=False)
        if response.status_code==401:
            credential=(self.state/'admin-login.txt').read_text().split('Password: ')[1].strip()
            login=self.session.post(self.url+'/api/login',json={'username':'admin','password':credential},timeout=8,allow_redirects=False)
            login.raise_for_status()
            if login.status_code!=200:
                raise ValueError('Local workspace login did not complete')
            response=self.session.get(self.url+'/api/state?tf=10&show_c=1',timeout=12,allow_redirects=False)
        response.raise_for_status()
        return response.json()

    def close(self):
        self.session.close()


def ensure_workspace(paths,url):
    parsed=urlsplit(url)
    if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost') or parsed.username or parsed.password:
        raise ValueError('Workspace must use loopback')
    try:
        response=requests.get(url.rstrip('/')+'/api/health',timeout=2)
        if response.ok and response.json().get('app')=='btc-workspace' and not response.json().get('demo'):
            return
        raise ValueError('The local address belongs to a different service or preview')
    except requests.ConnectionError:
        pass
    with (paths.state/'bucko-workspace.stdout.log').open('a') as output,(paths.state/'bucko-workspace.stderr.log').open('a') as error:
        subprocess.Popen([sys.executable,'-B','-m','btcdesk','--no-browser','--no-background-research',
                          '--port',str(parsed.port or 80),'--source-root',str(paths.source),'--state-dir',str(paths.state)],
            cwd=ROOT,stdout=output,stderr=error,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    for attempt in range(15):
        try:
            response=requests.get(url.rstrip('/')+'/api/health',timeout=2)
            if response.ok and response.json().get('app')=='btc-workspace':
                return
        except requests.RequestException:
            pass
        time.sleep(1)
    raise RuntimeError('Workspace did not become ready. Inspect bucko-workspace.stderr.log')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path)
    parser.add_argument('--state-dir',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--url',default='http://127.0.0.1:8787')
    parser.add_argument('--poll-seconds',type=float,default=2)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--report',action='store_true',help='Export the recorded results and exit')
    args=parser.parse_args(argv)
    if not 1<=args.poll_seconds<=60:
        parser.error('Polling must be between one and sixty seconds')
    paths=Paths.discover(args.source_root,args.state_dir)
    output=args.output or paths.source/'data/reports/bucko-tracker'
    tracker=Tracker(paths.state,output)
    if args.report:
        print(json.dumps(tracker.export()['cohorts']))
        return 0
    handler=RotatingFileHandler(paths.state/'bucko-tracker.log',maxBytes=500000,backupCount=1,encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logging.basicConfig(level=logging.INFO,handlers=[handler])
    with collector_slot(paths.state/'bucko-tracker.lock') as acquired:
        if not acquired:
            ensure_workspace(paths,args.url)
            print('Bucko tracker is already running')
            return 0
        client=WorkspaceClient(args.url,paths.state)
        try:
            ensure_workspace(paths,args.url)
            print('Bucko tracker is recording. Report: '+str(output/'live.html'),flush=True)
            LOG.info('Started tracker with rule set %s',RULE_ID)
            next_export=0.
            while True:
                changed=False
                now=time.time()
                try:
                    snapshot=client.snapshot()
                    now=time.time()
                    added,reason=tracker.record(snapshot,now)
                    changed=bool(added)
                    detail='Recorded new model call' if added else (reason or 'Waiting for the next model call')
                    tracker.heartbeat('Recording',detail,now)
                except (requests.RequestException,OSError,ValueError,KeyError) as exc:
                    tracker.heartbeat('Waiting',type(exc).__name__+': input unavailable',now)
                    LOG.warning('Waiting for workspace input: %s',type(exc).__name__)
                changed=bool(tracker.resolve(now)) or changed
                if changed or now>=next_export or args.once:
                    try:
                        summary=tracker.export()
                    except OSError:
                        LOG.exception('Report export is temporarily unavailable; recorded calls remain in SQLite')
                        summary=tracker.summary()
                    next_export=now+15
                    if changed:
                        LOG.info('Calls %s; confirmed Bucko %s',summary['cohorts']['model_only'],summary['cohorts']['model_plus_bucko'])
                if args.once:
                    print(json.dumps(summary['cohorts']))
                    return 0
                time.sleep(args.poll_seconds)
        except KeyboardInterrupt:
            tracker.heartbeat('Stopped','Tracker closed',time.time())
            tracker.export()
            return 0
        finally:
            client.close()


if __name__=='__main__':
    raise SystemExit(main())
