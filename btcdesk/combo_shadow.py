"""Prospective paper comparison of two fixed rules against a matched control."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
import csv
from datetime import datetime
import hashlib
import html
import io
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

import requests

from btc15.desktop_recovery import collector_slot
from .bucko_tracker import WorkspaceClient, ensure_workspace, write_text
from .combo_settlement import PLAN, SettlementPaper
from .combo_paper import SERIES_URL, UNITS, public_market
from .paper_control import control
from .paths import Paths

LOG = logging.getLogger(__name__)
VARIANTS = {'control':'Matched three-filter baseline',
            'max_two':'Maximum two entries per market',
            'lean_agreement':'Chart lean agrees with model'}
DIRECTORIES = {'control':'control','max_two':'max-two','lean_agreement':'lean-agreement'}
RULE_REASONS = {'control':set(),'max_two':{'market_entry_limit'},'lean_agreement':{'chart_lean_disagrees'}}


def metrics(rows):
    entered = [r for r in rows if r['entry_at'] is not None]
    complete = [r for r in entered if r['state']=='settled']
    batches = defaultdict(int)
    markets = defaultdict(lambda:dict(net=0,cost=0,count=0))
    for r in complete:
        batches[(r['settlement_at'],r['ticker'])] += r['pnl_units']
        markets[r['ticker']]['net'] += r['pnl_units']
        markets[r['ticker']]['cost'] += r['total_cost_units']
        markets[r['ticker']]['count'] += 1
    cumulative = high = drawdown = 0
    for key,pnl in sorted(batches.items()):
        cumulative += pnl
        high = max(high,cumulative)
        drawdown = max(drawdown,high-cumulative)
    events = []
    for r in entered:
        events.append((r['entry_at'],1,r['id'],r['total_cost_units']))
        if r['state']=='settled':
            events.append((r['settlement_at'],0,r['id'],-r['total_cost_units']))
    exposure = peak = 0
    for at,kind,key,change in sorted(events):
        exposure += change
        peak = max(peak,exposure)
    return dict(max_settled_pnl_drawdown=drawdown/UNITS,
                peak_open_entry_cost=peak/UNITS,
                worst_settled_market_net=min([0]+[g['net'] for g in markets.values()])/UNITS,
                maximum_stake_in_losing_market=max([0]+[g['cost'] for g in markets.values() if g['net']<0])/UNITS,
                maximum_entries_in_settled_market=max([0]+[g['count'] for g in markets.values()]))


def export_comparison(engines, output, metadata, now=None):
    now = time.time() if now is None else now
    output = Path(output)
    output.mkdir(parents=True,exist_ok=True)
    summaries, trades = {}, {}
    for name,engine in engines.items():
        summaries[name] = engine.summary(now)
        with engine.connect() as db:
            trades[name] = [dict(r) for r in db.execute('SELECT * FROM trades WHERE run_id=? ORDER BY id',(engine.run_id,))]
    baseline = {r['source_id']:r for r in trades.get('control',[]) if r['state']=='settled'}
    arms = {}
    for name,summary in summaries.items():
        skipped = [r for r in trades[name] if r['state']=='skipped' and r['reason'] in RULE_REASONS[name] and r['source_id'] in baseline]
        reference = [baseline[r['source_id']] for r in skipped]
        arms[name] = dict(label=VARIANTS[name],run_id=summary['run_id'],started_at=summary['started_at'],
            health=summary['health'],**summary['results'],**metrics(trades[name]),
            baseline_winners_skipped=sum(r['payout_units']>0 for r in reference),
            baseline_losers_avoided=sum(r['payout_units']==0 for r in reference),
            pnl_of_skipped_baseline_trades=sum(r['pnl_units'] for r in reference)/UNITS,
            matched_rule_skips_with_settlement=len(reference))
    settings = control(next(iter(engines.values())).state)
    stopped = all((arm['health'] or {}).get('state')=='Stopped' for arm in arms.values())
    result = dict(study_id=metadata['id'],registered_at=metadata['registered_at'],updated_at=now,
                  health=dict(state='Stopped' if stopped else 'Recording',checked_at=now),
                  definition=json.loads(metadata['definition_json']),control=settings,arms=arms,
                  limitations=['All accounts use one common start and first-observed input snapshots; each starts with $300.',
                    'These are alternative virtual accounts; they do not consume each other\'s displayed liquidity.',
                    'Drawdown is based on settled market P&L batches, not intratrade marked-to-market equity. Open stakes and peak exposure are separate.',
                    'Skipped-winner/loss comparisons use only matched control fills with confirmed official settlement.',
                    'Signals repeat within markets; evaluate market-level results as well as call totals. No rule is automatically promoted.'])
    write_text(output/'summary.json',json.dumps(result,indent=2,allow_nan=False))
    write_text(output/'plan.json',json.dumps(dict(study_id=metadata['id'],registered_at=metadata['registered_at'],
                                               **result['definition']),indent=2))
    fields=['variant','label','entries','settled','wins','losses','realized_pnl','cash','open','open_cost',
            'max_settled_pnl_drawdown','peak_open_entry_cost','worst_settled_market_net',
            'baseline_winners_skipped','baseline_losers_avoided','pnl_of_skipped_baseline_trades','skipped']
    buffer=io.StringIO(newline='')
    writer=csv.DictWriter(buffer,fieldnames=fields,extrasaction='ignore')
    writer.writeheader()
    writer.writerows(dict(variant=name,**arm) for name,arm in arms.items())
    write_text(output/'comparison.csv',buffer.getvalue())
    write_text(output/'live.html',render(result))
    write_text(output/'report.html',render(result,embedded=True))
    return result


class ShadowStudy:
    def __init__(self,state,output,model_id,*,now=None):
        self.state,self.output=Path(state),Path(output)
        self.state.mkdir(parents=True,exist_ok=True)
        self.output.mkdir(parents=True,exist_ok=True)
        self.path=self.state/'combo-shadow.sqlite3'
        self.definition=dict(version='combo-shadow-v1',model_id=model_id,base_plan=PLAN,
            variants={'control':dict(extra_rule=None),
                      'max_two':dict(maximum_filled_entries_per_market=2,count_both_directions=True),
                      'lean_agreement':dict(require_first_observed_directional_lean=True)},
            initial_cash_per_variant=300,selection='Future calls only; fixed rules until the shared entry cutoff',
            decision_data='Same source-call batch, quote snapshot, clock, and one-second entry reaction for all variants')
        encoded=json.dumps(self.definition,sort_keys=True)
        self.study_id=hashlib.sha256(encoded.encode()).hexdigest()[:16]
        cursor=0
        source=self.state/'bucko-tracker.sqlite3'
        if source.is_file():
            with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
                cursor=db.execute('SELECT COALESCE(MAX(id),0) FROM cases').fetchone()[0]
        now=time.time() if now is None else now
        with closing(sqlite3.connect(self.path,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            with db:
                db.execute('''CREATE TABLE IF NOT EXISTS studies
                    (id TEXT PRIMARY KEY,registered_at REAL,source_cursor INTEGER,definition_json TEXT)''')
                db.execute('INSERT OR IGNORE INTO studies VALUES(?,?,?,?)',(self.study_id,now,cursor,encoded))
                self.metadata=dict(db.execute('SELECT * FROM studies WHERE id=?',(self.study_id,)).fetchone())
        self.engines={name:SettlementPaper(self.state,self.output/DIRECTORIES[name],model_id,
                          now=self.metadata['registered_at'],source_cursor=self.metadata['source_cursor'],
                          study_variant=name,study_id=self.study_id) for name in VARIANTS}

    def source_batch(self,now):
        with closing(sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
            cursors=[db.execute('SELECT source_cursor FROM runs WHERE id=?',(e.run_id,)).fetchone()[0] for e in self.engines.values()]
        source=self.state/'bucko-tracker.sqlite3'
        if not source.is_file():
            return []
        with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
            db.row_factory=sqlite3.Row
            return [dict(r) for r in db.execute('SELECT * FROM cases WHERE id>? AND observed_at<=? ORDER BY id',(min(cursors),now))]

    def tick(self,quote,now,settlements=None):
        batch=self.source_batch(now)
        for engine in self.engines.values():
            engine.tick(quote,now,settlements,source_rows=batch)

    def expired_tickers(self,now):
        return sorted({t for engine in self.engines.values() for t in engine.expired_tickers(now)})

    def export(self,now=None,*,include_csv=True):
        for engine in self.engines.values():
            engine.export(now,include_csv=include_csv)
        return export_comparison(self.engines,self.output,self.metadata,now)


def render(result,embedded=False):
    esc=lambda v:html.escape(str(v))
    def local(at):
        return datetime.fromtimestamp(at,ZoneInfo('America/Los_Angeles')).strftime('%b %d %I:%M:%S %p PT') if at else '—'
    headings=['Variant','Entries','Settled','Wins','Losses','Net P&L','Cash','Open','Open cost',
              'Max settled-P&L drawdown','Peak open stake','Worst market net','Control winners skipped','Control losers avoided']
    rows=[]
    for name,a in result['arms'].items():
        values=[a['label'],a['entries'],a['settled'],a['wins'],a['losses'],f"${a['realized_pnl']:+.4f}",
                f"${a['cash']:.4f}",a['open'],f"${a['open_cost']:.4f}",f"${a['max_settled_pnl_drawdown']:.4f}",
                f"${a['peak_open_entry_cost']:.4f}",f"${a['worst_settled_market_net']:+.4f}",
                a['baseline_winners_skipped'],a['baseline_losers_avoided']]
        rows.append('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in values)+'</tr>')
    details=''.join('<p><b>'+esc(a['label'])+'</b> · '+esc((a['health'] or {}).get('state','Starting'))+
                    '<br>Skipped: '+esc(json.dumps(a['skip_reasons']))+'</p>' for a in result['arms'].values())
    links='' if embedded else '<p><a href="comparison.csv">Comparison CSV</a> · <a href="summary.json">Summary JSON</a> · <a href="control/live.html">Control ledger</a> · <a href="max-two/live.html">Exposure-limit ledger</a> · <a href="lean-agreement/live.html">Lean-agreement ledger</a></p>'
    notes=''.join('<li>'+esc(s)+'</li>' for s in result['limitations'])
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10"><title>Prospective combo shadow comparison</title>
<style>body{{font:15px/1.6 system-ui;background:#10191f;color:#e0e9ec;max-width:1550px;margin:30px auto;padding:0 20px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse}}th,td{{text-align:left;padding:10px;border-bottom:1px solid #2c3b44;white-space:nowrap}}p,li{{color:#a0b2bc}}a{{color:#80cde5}}</style>
<h1>Three-filter combo · prospective shadow tests</h1><p><b>{esc(result['health']['state'])}</b> · Checked {esc(local(result['updated_at']))}</p>
<p>Shared start: {esc(local(result['registered_at']))}. Entry cutoff: {esc(local(result['control'].get('stop_at')))}.</p>
<p>Three independent $300 paper accounts. Every version uses the model + three filters, up to $10 including fees, whole contracts, a maximum 85¢ ask, displayed liquidity, and official-settlement exits. One version caps filled entries at two per market; another requires the chart lean to agree. Rules are fixed for this study.</p>
<div class="scroll"><table><tr>{''.join('<th>'+esc(v)+'</th>' for v in headings)}</tr>{''.join(rows)}</table></div>
{details}<p>Winners skipped and losers avoided refer to the matched control's filled, officially settled calls. They are recorded only after settlement and never affect entry decisions.</p>
<ul>{notes}</ul>{links}<small>Study {esc(result['study_id'])}. Per-account ledgers are durable; CSV exports refresh every five minutes and at finalization.</small></html>'''


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path)
    parser.add_argument('--state-dir',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--url',default='http://127.0.0.1:8787')
    parser.add_argument('--model-id',default='6dbc33ae9f3a6f53')
    parser.add_argument('--report',action='store_true')
    args=parser.parse_args(argv)
    paths=Paths.discover(args.source_root,args.state_dir)
    paths.state.mkdir(parents=True,exist_ok=True)
    output=args.output or paths.source/'data/reports/combo-shadow'
    if args.report:
        print(json.dumps(ShadowStudy(paths.state,output,args.model_id).export()['arms']))
        return 0
    with collector_slot(paths.state/'combo-shadow.lock') as acquired:
        if not acquired:
            print('Shadow paper comparison is already running')
            return 0
        handler=RotatingFileHandler(paths.state/'combo-shadow.log',maxBytes=500000,backupCount=2,encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logging.basicConfig(level=logging.INFO,handlers=[handler])
        client=WorkspaceClient(args.url,paths.state)
        try:
            ensure_workspace(paths,args.url)
            response=requests.get(SERIES_URL,timeout=5)
            response.raise_for_status()
            series=response.json()['series']
            if series.get('fee_type')!='quadratic' or series.get('fee_multiplier')!=PLAN['fee_multiplier']:
                raise ValueError('BTC15 fee model changed; verify fees before starting')
            client.snapshot()
            study=ShadowStudy(paths.state,output,args.model_id)
            LOG.info('Started fixed shadow comparison %s',study.study_id)
            last_export=last_csv=last_settlement=0.
            while True:
                try:
                    response=client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    if response.status_code==401:
                        client.snapshot()
                        response=client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    response.raise_for_status()
                    quote=response.json()['quote']
                except (requests.RequestException,ValueError,KeyError):
                    quote={}
                    LOG.warning('Workspace quote unavailable')
                now=time.time()
                settlements={}
                if now-last_settlement>=10:
                    for ticker in study.expired_tickers(now):
                        try:
                            settlements[ticker]=public_market(ticker)
                        except (requests.RequestException,ValueError,KeyError):
                            LOG.warning('Official settlement pending for %s',ticker)
                    last_settlement=now
                study.tick(quote,now,settlements)
                if now-last_export>=10:
                    include_csv=now-last_csv>=300
                    try:
                        result=study.export(now,include_csv=include_csv)
                    except OSError:
                        LOG.exception('Export unavailable; paper ledgers remain durable')
                    else:
                        if include_csv:
                            last_csv=now
                        if result['health']['state']=='Stopped':
                            study.export(now,include_csv=True)
                            return 0
                    last_export=now
                time.sleep(1)
        except KeyboardInterrupt:
            return 0
        finally:
            client.close()


if __name__=='__main__':
    raise SystemExit(main())
