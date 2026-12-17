"""Stop paper entries and export all paper ledgers for the scheduled report."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import sqlite3
import time

import requests

from .bucko_tracker import write_text
from .combo_paper import PaperTest, public_market
from .combo_settlement import SettlementPaper
from .paper_control import control
from .paths import Paths


def engines_for(paths):
    """Resume only experiments already present; never create a fresh experiment."""
    engines = []
    for name in ('combo-paper','combo-settlement','combo-shadow'):
        path = paths.state/(name+'.sqlite3')
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
            runs = db.execute('SELECT id,plan_json FROM runs').fetchall()
        for run_id,encoded in runs:
            plan = json.loads(encoded)
            output = paths.source/'data/reports'/name
            if name=='combo-shadow':
                from .combo_shadow import DIRECTORIES
                output = output/DIRECTORIES[plan['study_variant']]
            elif len(runs)>1:
                output = output/run_id
            output.mkdir(parents=True,exist_ok=True)
            if name=='combo-paper':
                engine = PaperTest(paths.state,output,plan['model_id'],exit_policy=plan['exit_policy'],
                                   hours=plan['duration_seconds']/3600)
            else:
                engine = SettlementPaper(paths.state,output,plan['model_id'],
                    study_variant=plan.get('study_variant'),study_id=plan.get('study_id'))
            if engine.run_id != run_id:
                raise ValueError('Saved plan no longer matches implementation; preserve the existing ledger')
            engines.append((name,engine))
    if (paths.state/'candle-study.json').is_file():
        from .candle_paper import CandleStudy
        study = CandleStudy(paths.state, paths.source/'data/reports/settlement-candles')
        engines.append(('candle-paper', study))
    if (paths.state/'trend-study.json').is_file():
        from .trend_paper import TrendStudy
        study = TrendStudy(paths.state, paths.source/'data/reports/trend-settlement')
        engines.append(('trend-paper', study))
    return engines


def stop_and_export(paths, *, wait_seconds=45):
    now = time.time()
    settings = control(paths.state)
    settings.update(stop_at=min(settings.get('stop_at',now),now),stopped_at=now,
                    stopped_at_utc=datetime.fromtimestamp(now,timezone.utc).isoformat(),
                    reason='All paper entries stopped for the scheduled final report')
    write_text(paths.state/'paper-control.json',json.dumps(settings,indent=2))
    engines = engines_for(paths)
    manual = None
    manual_path = paths.state/'paper.sqlite3'
    if manual_path.is_file():
        from btc15.manual_paper import ManualPaperLedger
        manual = ManualPaperLedger(manual_path)
    deadline = time.monotonic()+wait_seconds
    while True:
        now = time.time()
        expired = {ticker for name,engine in engines for ticker in engine.expired_tickers(now)}
        if manual is not None:
            expired.update(manual.open_position_tickers())
        settlements = {}
        for ticker in sorted(expired):
            try:
                settlements[ticker] = public_market(ticker)
            except (requests.RequestException,ValueError,KeyError):
                pass
        for name,engine in engines:
            engine.tick({},now,settlements)
        if manual is not None:
            for market in settlements.values():
                manual.settle_from_market(market)
        still_open = any(engine.summary(now).get('results',{}).get('open',0) or
                         any(row['open'] for row in engine.summary(now).get('arms',{}).values())
                         for name,engine in engines)
        if manual is not None:
            still_open = still_open or bool(manual.open_position_tickers())
        if not still_open or time.monotonic()>=deadline:
            break
        time.sleep(2)
    reports = {}
    for name,engine in engines:
        reports[name+' / '+engine.run_id] = engine.export()
    shadow_groups = {}
    for name,engine in engines:
        if name=='combo-shadow':
            shadow_groups.setdefault(engine.plan['study_id'],{})[engine.plan['study_variant']] = engine
    for study_id,group in shadow_groups.items():
        from .combo_shadow import export_comparison
        with closing(sqlite3.connect((paths.state/'combo-shadow.sqlite3').as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
            db.row_factory = sqlite3.Row
            metadata = dict(db.execute('SELECT * FROM studies WHERE id=?',(study_id,)).fetchone())
        reports['combo-shadow-comparison / '+study_id] = export_comparison(group,paths.source/'data/reports/combo-shadow',metadata)
    if manual is not None:
        reports['manual-paper'] = manual.state_snapshot()
    result = dict(stopped_at=now,entry_control=settings,paper_tests=reports,
                  unresolved_positions=bool(still_open),
                  result_note='Open positions retain their cost and are reported separately until an official result exists.')
    output = paths.source/'data/reports/paper-final'
    output.mkdir(parents=True,exist_ok=True)
    write_text(output/'report.json',json.dumps(result,indent=2,allow_nan=False))
    body = '<h1>Final paper trading results</h1><p>All new paper entries are stopped.</p>'
    for name,report in reports.items():
        summary = report.get('results') or report.get('arms') or report
        body += '<h2>'+html.escape(name)+'</h2><pre>'+html.escape(json.dumps(summary,indent=2))+'</pre>'
    if still_open:
        body += '<p>Some official settlements remain unresolved. Open costs stay recorded; no estimated outcome has been substituted.</p>'
    write_text(output/'report.html','<!doctype html><meta charset="utf-8"><title>Final paper results</title><style>body{font:16px/1.6 system-ui;max-width:1100px;margin:30px auto;padding:20px;background:#10191f;color:#e0e9ec}pre{white-space:pre-wrap}</style>'+body)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path)
    parser.add_argument('--state-dir',type=Path)
    parser.add_argument('--wait-seconds',type=float,default=45)
    args = parser.parse_args(argv)
    if not 0<=args.wait_seconds<=300:
        parser.error('Wait must be between zero and 300 seconds')
    paths = Paths.discover(args.source_root,args.state_dir)
    result = stop_and_export(paths,wait_seconds=args.wait_seconds)
    print(json.dumps({'report':str(paths.source/'data/reports/paper-final/report.html'),
                      'unresolved_positions':result['unresolved_positions'],
                      'tests':{name:report.get('results') or report.get('arms') or report
                               for name,report in result['paper_tests'].items()}}))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
