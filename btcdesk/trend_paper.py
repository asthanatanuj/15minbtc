"""Matched paper accounts for the rebuilt trend-aware settlement trader."""
import argparse
from contextlib import closing
import html
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from btc15.desktop_recovery import collector_slot
from .bucko_tracker import WorkspaceClient, ensure_workspace, write_text
from .candle_backtest import minute_history, write_csv
from .combo_paper import SERIES_URL, public_market
from .combo_settlement import PLAN, SettlementPaper, settlement_matches
from .combo_shadow import metrics
from .paper_control import control, entries_paused
from .paths import Paths
from .settlement_features import completed_minutes, probability
from .trend_backtest import forecasts
from .trend_model import SCHEMA, entry_reason, inputs, load_bundle, probabilities

LOG = logging.getLogger(__name__)
ARMS = {'control':'Matched old settlement model','trend':'Rebuilt trend settlement trader'}


class TrendAccount(SettlementPaper):
    def __init__(self,state,output,bundle,arm,**kwargs):
        self.bundle,self.arm = bundle,arm
        super().__init__(state,output,'6dbc33ae9f3a6f53',
                         trend_experiment=dict(arm=arm,artifact_id=bundle['id']),**kwargs)

    def entry_reason(self,db,row,fill):
        encoded = db.execute('SELECT snapshot_json FROM signals WHERE run_id=? AND source_id=?',
                             (self.run_id,row['source_id'])).fetchone()[0]
        frozen = json.loads(encoded).get('trend_study') or {}
        if frozen.get('error'):
            return frozen['error']
        saved = frozen.get('inputs')
        if not saved or saved.get('strike') != row['strike'] or saved.get('close_time') != row['close_time']:
            return 'missing_matching_trend_inputs'
        return entry_reason(self.bundle,self.arm,saved,row['side'],fill['price'])


class TrendStudy:
    def __init__(self,state,output,bundle=None,*,now=None):
        self.state,self.output = Path(state),Path(output)
        self.state.mkdir(parents=True,exist_ok=True)
        model_path = self.state/'trend-paper-model.json'
        if model_path.exists():
            saved = load_bundle(model_path)
            if bundle is not None and saved['id'] != bundle['id']:
                raise ValueError('Different model cannot replace registered trend study')
            bundle = saved
        elif bundle is not None:
            write_text(model_path,json.dumps(bundle,indent=2))
            bundle = load_bundle(model_path)
        else:
            raise ValueError('A backtested model is required for registration')
        metadata_path = self.state/'trend-study.json'
        if metadata_path.exists():
            self.metadata = json.loads(metadata_path.read_text())
        else:
            now = time.time() if now is None else now
            with closing(sqlite3.connect((self.state/'bucko-tracker.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
                cursor = db.execute('SELECT COALESCE(MAX(id),0) FROM cases').fetchone()[0]
            self.metadata = dict(id='trend-'+bundle['id'],artifact_id=bundle['id'],registered_at=now,
                                 source_cursor=cursor,initial_cash_each=300,rules=bundle['rules'],
                                 evaluation='Registration to shared December 18 noon Pacific entry cutoff',
                                 feature_rule='Both arms require identical frozen 61-minute history',
                                 model_rule='Frozen model; raw and bounded calibrated probabilities must each justify entry',
                                 candle_rule='First recorded complete candles are immutable; receipt time is recorded',
                                 comparison='Independent matched accounts on the same calls and quotes')
            write_text(metadata_path,json.dumps(self.metadata,indent=2))
        if self.metadata['artifact_id'] != bundle['id']:
            raise ValueError('Study/model mismatch')
        self.bundle,self.run_id = bundle,self.metadata['id']
        self.engines = {arm:TrendAccount(self.state,self.output/arm,bundle,arm,
                                         now=self.metadata['registered_at'],source_cursor=self.metadata['source_cursor'])
                        for arm in ARMS}
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS minute_candles (
                ts INTEGER PRIMARY KEY, first_seen REAL NOT NULL, source TEXT NOT NULL, bar_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS forecast_outcomes (
                ticker TEXT PRIMARY KEY, observed_at REAL NOT NULL, actual_yes INTEGER NOT NULL,
                settlement_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS frozen_cases (
                source_id INTEGER PRIMARY KEY, payload_json TEXT NOT NULL);''')

    def connect(self):
        return self.engines['control'].connect()

    def remember(self,minutes,observed_at,source):
        with self.connect() as db:
            for b in minutes:
                if b['close_ts'] <= observed_at and b['close_ts'] == b['ts']+60:
                    db.execute('INSERT OR IGNORE INTO minute_candles VALUES(?,?,?,?)',
                               (b['ts'],observed_at,source,json.dumps(b,allow_nan=False)))

    def history(self,at,observed_at):
        cutoff = int(at)//60*60
        with self.connect() as db:
            rows = db.execute('SELECT * FROM minute_candles WHERE ts>=? AND ts<? AND first_seen<=? ORDER BY ts',
                              (cutoff-61*60,cutoff,observed_at)).fetchall()
        return [dict(json.loads(r['bar_json']),first_seen=r['first_seen'],source=r['source']) for r in rows]

    def remember_snapshot(self,snapshot,now):
        if snapshot is None or snapshot.get('error') or snapshot.get('feed_health',{}).get('bars_stale'):
            return
        self.remember(completed_minutes(snapshot.get('bars',[]),now,snapshot.get('tf_seconds',10),count=61),
                      now,'local Coinbase chart')

    def bootstrap(self,snapshot,now):
        self.remember_snapshot(snapshot,now)
        if len(self.history(now,now)) == 61:
            return
        cutoff = int(now)//60*60
        # Seed older context once. Recent bars continue to come from the chart.
        bars = minute_history(cutoff-65*60,cutoff-25*60,self.state/'trend-bootstrap-candles.json')
        self.remember([b for b in bars if b['close_ts'] <= cutoff-25*60],time.time(),'Coinbase REST bootstrap')

    def prepare(self,rows,now,snapshot):
        prepared = []
        for source in rows:
            row = dict(source)
            with self.connect() as db:
                existing = db.execute('SELECT payload_json FROM frozen_cases WHERE source_id=?',(row['id'],)).fetchone()
            if existing is not None:
                prepared.append(json.loads(existing[0]))
                continue
            saved = json.loads(row['snapshot_json'])
            try:
                if snapshot is None or snapshot.get('error') or snapshot.get('feed_health',{}).get('bars_stale'):
                    raise ValueError('stale_candle_feed')
                if not 0 <= now-row['created_at'] <= 10:
                    raise ValueError('call_seen_too_late')
                frozen = inputs(self.history(row['created_at'],now),row['created_at'],row['spot'],row['strike'],
                                saved['market']['close_time'])
                context = dict(inputs=frozen,captured_at=now,
                               estimates=probabilities(self.bundle['model'],frozen['values']),
                               control_yes=probability(self.bundle['control'],frozen['control_values']))
            except (ValueError,KeyError,TypeError) as exc:
                context = dict(error=str(exc),captured_at=now)
            saved['trend_study'] = context
            row['snapshot_json'] = json.dumps(saved,allow_nan=False)
            with self.connect() as db:
                db.execute('INSERT OR IGNORE INTO frozen_cases VALUES(?,?)',(row['id'],json.dumps(row,allow_nan=False)))
                persisted = db.execute('SELECT payload_json FROM frozen_cases WHERE source_id=?',(row['id'],)).fetchone()[0]
            prepared.append(json.loads(persisted))
        return prepared

    def source_batch(self,now,snapshot):
        if entries_paused(self.state,now) or snapshot is None:
            return []
        with self.connect() as db:
            cursor = db.execute('SELECT MIN(source_cursor) FROM runs').fetchone()[0]
        with closing(sqlite3.connect((self.state/'bucko-tracker.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('SELECT * FROM cases WHERE id>? AND observed_at<=? ORDER BY id',(cursor,now)).fetchall()
        return self.prepare(rows,now,snapshot)

    def tick(self,quote,now,settlements=None,*,snapshot=None):
        if not entries_paused(self.state,now):
            self.remember_snapshot(snapshot,now)
        batch = self.source_batch(now,snapshot)
        for engine in self.engines.values():
            engine.tick(quote,now,settlements,source_rows=batch)
        with self.connect() as db:
            for ticker,market in (settlements or {}).items():
                row = db.execute('SELECT * FROM trades WHERE ticker=? AND close_time<=? ORDER BY id LIMIT 1',
                                 (ticker,now)).fetchone()
                if row is not None and settlement_matches(market,row):
                    db.execute('INSERT OR IGNORE INTO forecast_outcomes VALUES(?,?,?,?)',
                               (ticker,now,int(market['result']=='yes'),json.dumps(market,allow_nan=False)))

    def expired_tickers(self,now):
        with self.connect() as db:
            # Score eligible forecasts even when neither account funded a trade.
            return [r[0] for r in db.execute('''SELECT DISTINCT t.ticker FROM trades t
                LEFT JOIN forecast_outcomes o ON o.ticker=t.ticker
                WHERE t.close_time<=? AND t.reason IS NOT 'invalid_call_identity' AND o.ticker IS NULL''',(now,))]

    def summary(self,now=None):
        arms = {}
        for arm,engine in self.engines.items():
            summary = engine.summary(now)
            with engine.connect() as db:
                trades = [dict(r) for r in db.execute('SELECT * FROM trades WHERE run_id=? ORDER BY id',(engine.run_id,))]
            arms[arm] = dict(summary['results'],label=ARMS[arm],health=summary['health'],**metrics(trades))
        with self.connect() as db:
            cases = []
            for r in db.execute('''SELECT s.*,o.actual_yes FROM signals s JOIN forecast_outcomes o ON o.ticker=s.ticker
                WHERE s.run_id=? AND s.combo_ok=1 ORDER BY s.created_at,s.source_id''',(self.engines['control'].run_id,)):
                frozen = (json.loads(r['snapshot_json']).get('trend_study') or {}).get('inputs')
                if frozen:
                    cases.append(dict(ticker=r['ticker'],at=r['created_at'],actual_yes=r['actual_yes'],trend_inputs=frozen))
            directions = {arm:dict(db.execute('SELECT side,COUNT(*) FROM trades WHERE run_id=? AND entry_at IS NOT NULL GROUP BY side',
                                              (engine.run_id,)).fetchall()) for arm,engine in self.engines.items()}
        return dict(study=self.metadata,updated_at=time.time() if now is None else now,control=control(self.state),
                    arms=arms,entry_directions=directions,forecast_quality=forecasts(cases,self.bundle),
                    pending_official_forecast_results=len(self.expired_tickers(time.time() if now is None else now)))

    def export(self,now=None,*,include_csv=True):
        for engine in self.engines.values():
            engine.export(now,include_csv=include_csv)
        result = self.summary(now)
        write_text(self.output/'summary.json',json.dumps(result,indent=2,allow_nan=False))
        if include_csv:
            with self.connect() as db:
                rows = [dict(r) for r in db.execute('SELECT * FROM forecast_outcomes ORDER BY observed_at,ticker')]
            write_csv(self.output/'forecast-outcomes.csv',rows)
        table = []
        for arm,r in result['arms'].items():
            values = [r['label'],r['settled'],r['wins'],r['losses'],f"${r['realized_pnl']:+.2f}",
                      f"${r['cash']:.2f}",r['open'],f"${r['open_cost']:.2f}",
                      json.dumps(result['entry_directions'][arm])]
            table.append('<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in values)+'</tr>')
        started = datetime.fromtimestamp(self.metadata['registered_at'],ZoneInfo('America/Los_Angeles')).isoformat()
        stamp = datetime.fromtimestamp(result['updated_at'],ZoneInfo('America/Los_Angeles')).isoformat()
        page = ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="10">'
                '<title>Trend settlement paper test</title><style>body{font:15px system-ui;max-width:1100px;'
                'margin:30px auto;padding:20px}pre{white-space:pre-wrap}td,th{padding:10px;text-align:left}'
                '.scroll{overflow:auto}</style>'
                '<h1>Trend settlement paper test</h1><p>Independent matched $300 accounts. One entry per market, '
                'up to $10 including fees, ask at most 85¢, hold to official settlement. The rebuilt trader requires '
                'both raw and bounded calibrated probabilities to justify a price one cent worse. '
                'Both accounts use the same frozen complete candle history and quote.</p>'
                '<p>Started '+html.escape(started)+'. Updated '+html.escape(stamp)+'.</p>'
                '<div class="scroll"><table><tr><th>Account</th><th>Settled</th><th>Wins</th><th>Losses</th>'
                '<th>Net P&amp;L</th><th>Cash</th><th>Open</th><th>Open cost</th><th>Entry directions</th></tr>'+
                ''.join(table)+'</table></div><p><a href="backtest/report.html">Historical replay</a> · '
                '<a href="summary.json">Full current results</a></p>'
                '<p>The historical replay lost money with entry prices one cent worse. This paper test measures fresh results.</p>')
        write_text(self.output/'live.html',page)
        write_text(self.output/'report.html',page.replace('<meta http-equiv="refresh" content="10">',''))
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path)
    parser.add_argument('--state-dir',type=Path)
    parser.add_argument('--model',type=Path)
    args = parser.parse_args()
    paths = Paths.discover(args.source_root,args.state_dir)
    with collector_slot(paths.state/'trend-paper.lock') as acquired:
        if not acquired:
            print('Trend study already running')
            return
        handler = RotatingFileHandler(paths.state/'trend-paper.log',maxBytes=500000,backupCount=2,encoding='utf-8')
        logging.basicConfig(level=logging.INFO,handlers=[handler],format='%(asctime)s %(levelname)s %(message)s')
        client = WorkspaceClient('http://127.0.0.1:8787',paths.state)
        try:
            ensure_workspace(paths,client.url)
            response = requests.get(SERIES_URL,timeout=5)
            response.raise_for_status()
            series = response.json()['series']
            if series.get('fee_type') != 'quadratic' or series.get('fee_multiplier') != PLAN['fee_multiplier']:
                raise ValueError('Series fee model changed')
            snapshot = client.snapshot()
            study = TrendStudy(paths.state,paths.source/'data/reports/trend-settlement',
                               load_bundle(args.model) if args.model else None)
            last_export = last_csv = last_settlement = last_bootstrap = 0.
            while True:
                snapshot,quote = None,{}
                try:
                    snapshot = client.snapshot()
                    response = client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    response.raise_for_status()
                    quote = response.json()['quote']
                except (requests.RequestException,ValueError,KeyError):
                    LOG.warning('Workspace inputs unavailable; settlement checks continue',exc_info=True)
                try:
                    now,settlements = time.time(),{}
                    if snapshot is not None and not entries_paused(paths.state,now) and now-last_bootstrap >= 60:
                        try:
                            study.bootstrap(snapshot,now)
                        except (requests.RequestException,ValueError,KeyError):
                            LOG.warning('Older candle context pending; retrying bootstrap',exc_info=True)
                        last_bootstrap = now
                        now = time.time()
                    if now-last_settlement >= 10:
                        for ticker in study.expired_tickers(now):
                            try:
                                settlements[ticker] = public_market(ticker)
                            except (requests.RequestException,ValueError,KeyError):
                                LOG.warning('Official result pending for %s',ticker)
                        last_settlement = now
                    # Network settlement checks can outlive a quote's validity.
                    now = time.time()
                    study.tick(quote,now,settlements,snapshot=snapshot)
                    if now-last_export >= 10:
                        csv_due = now-last_csv >= 300
                        study.export(now,include_csv=csv_due)
                        last_export = now
                        if csv_due:
                            last_csv = now
                except (requests.RequestException,ValueError,KeyError,sqlite3.OperationalError):
                    LOG.exception('Trend study waiting for valid inputs; retrying')
                time.sleep(.5)
        finally:
            client.close()


if __name__ == '__main__':
    main()
