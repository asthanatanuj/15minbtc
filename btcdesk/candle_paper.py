"""Three isolated prospective accounts using frozen settlement/candle models."""
import argparse
from contextlib import closing
import hashlib
import html
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
import time

import requests

from btc15.desktop_recovery import collector_slot
from .bucko_tracker import WorkspaceClient, ensure_workspace, write_text
from .candle_backtest import admission
from .combo_paper import SERIES_URL, public_market
from .combo_settlement import PLAN, SettlementPaper
from .combo_shadow import metrics
from .paper_control import control, entries_paused
from .paths import Paths
from .settlement_features import SCHEMA, completed_minutes, features, probability

ARMS = {'one_entry':'One entry and hold', 'settlement':'Settlement model price check',
        'candles':'Settlement model with candles'}
LOG = logging.getLogger(__name__)


def load_bundle(path):
    bundle = json.loads(Path(path).read_text())
    encoded = {k:v for k,v in bundle.items() if k != 'id'}
    digest = hashlib.sha256(json.dumps(encoded, sort_keys=True).encode()).hexdigest()[:16]
    if bundle['schema'] != SCHEMA or digest != bundle['id']:
        raise ValueError('Frozen candle model integrity check failed')
    return bundle


class CandleAccount(SettlementPaper):
    def __init__(self, state, output, bundle, arm, **kwargs):
        self.bundle, self.arm = bundle, arm
        super().__init__(state, output, '6dbc33ae9f3a6f53',
                         candle_experiment=dict(arm=arm, artifact_id=bundle['id']), **kwargs)

    def entry_reason(self, db, row, fill):
        encoded = db.execute('SELECT snapshot_json FROM signals WHERE run_id=? AND source_id=?',
                             (self.run_id,row['source_id'])).fetchone()[0]
        saved = json.loads(encoded).get('candle_study') or {}
        inputs = saved.get('inputs')
        if not inputs or inputs.get('schema') != SCHEMA:
            return saved.get('error', 'missing_frozen_candles')
        if self.arm == 'one_entry':
            return None
        prob = probability(self.bundle['models'][self.arm], inputs['values'])
        return None if admission(fill['price'], row['side'], prob) else 'nonpositive_stressed_edge'


class CandleStudy:
    def __init__(self, state, output, bundle=None, *, now=None):
        self.state, self.output = Path(state), Path(output)
        self.state.mkdir(parents=True, exist_ok=True)
        model_path = self.state/'candle-paper-model.json'
        if model_path.exists():
            saved = load_bundle(model_path)
            if bundle is not None and saved['id'] != bundle['id']:
                raise ValueError('A different model cannot replace the registered study')
            bundle = saved
        elif bundle is not None:
            write_text(model_path, json.dumps(bundle, indent=2))
        else:
            raise ValueError('Backtest model required for initial registration')
        metadata_path = self.state/'candle-study.json'
        if metadata_path.exists():
            self.metadata = json.loads(metadata_path.read_text())
        else:
            now = time.time() if now is None else now
            with closing(sqlite3.connect((self.state/'bucko-tracker.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
                cursor = db.execute('SELECT COALESCE(MAX(id),0) FROM cases').fetchone()[0]
            self.metadata = dict(id='candle-'+bundle['id'], registered_at=now, source_cursor=cursor,
                                 artifact_id=bundle['id'], initial_cash_each=300,
                                 evaluation='From registration to shared paper-control cutoff; frozen models and rules',
                                 entry='First passing executable call per ticker, up to $10 including fees, ask <=85c',
                                 feature_rule='All arms require identical frozen complete 21-minute history',
                                 edge_rule='Model arms require positive expected dollars at ask +1c, still <=85c',
                                 exit='Official settlement only', candle_value_established=False)
            write_text(metadata_path, json.dumps(self.metadata, indent=2))
        if self.metadata['artifact_id'] != bundle['id']:
            raise ValueError('Study/model mismatch')
        self.bundle, self.run_id = bundle, self.metadata['id']
        self.engines = {arm:CandleAccount(self.state, self.output/arm, bundle, arm,
                                         now=self.metadata['registered_at'], source_cursor=self.metadata['source_cursor'])
                        for arm in ARMS}

    def source_batch(self, now, snapshot):
        if snapshot is None or entries_paused(self.state, now):
            return []
        with next(iter(self.engines.values())).connect() as db:
            cursor = db.execute('SELECT MIN(source_cursor) FROM runs').fetchone()[0]
        with closing(sqlite3.connect((self.state/'bucko-tracker.sqlite3').as_uri()+'?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(r) for r in db.execute('SELECT * FROM cases WHERE id>? AND observed_at<=? ORDER BY id', (cursor,now))]
        for row in rows:
            saved = json.loads(row['snapshot_json'])
            try:
                if snapshot.get('error') or snapshot.get('feed_health', {}).get('bars_stale'):
                    raise ValueError('stale_candle_feed')
                at = row['created_at']
                if not 0 <= now-at <= 10:
                    raise ValueError('call_seen_too_late')
                minutes = completed_minutes(snapshot.get('bars', []), at, snapshot.get('tf_seconds', 10))
                inputs = features(minutes, at, row['spot'], row['strike'], saved['market']['close_time'])
                frozen = dict(inputs=inputs, captured_at=now,
                              probabilities={k:probability(m, inputs['values']) for k,m in self.bundle['models'].items()})
            except (ValueError, KeyError, TypeError) as exc:
                frozen = dict(error=str(exc), captured_at=now)
            saved['candle_study'] = frozen
            row['snapshot_json'] = json.dumps(saved, allow_nan=False)
        return rows

    def tick(self, quote, now, settlements=None, *, snapshot=None):
        batch = self.source_batch(now, snapshot)
        for engine in self.engines.values():
            engine.tick(quote, now, settlements, source_rows=batch)

    def expired_tickers(self, now):
        return sorted({t for engine in self.engines.values() for t in engine.expired_tickers(now)})

    def summary(self, now=None):
        arms = {}
        for arm, engine in self.engines.items():
            summary = engine.summary(now)
            with engine.connect() as db:
                trades = [dict(r) for r in db.execute('SELECT * FROM trades WHERE run_id=? ORDER BY id', (engine.run_id,))]
            arms[arm] = dict(summary['results'], label=ARMS[arm], health=summary['health'], **metrics(trades))
        return dict(study=self.metadata, updated_at=time.time() if now is None else now,
                    control=control(self.state), arms=arms)

    def export(self, now=None, *, include_csv=True):
        for engine in self.engines.values():
            engine.export(now, include_csv=include_csv)
        result = self.summary(now)
        write_text(self.output/'summary.json', json.dumps(result, indent=2, allow_nan=False))
        rows = []
        for arm, r in result['arms'].items():
            values = [r['label'], r['settled'], r['wins'], r['losses'], f"{r['realized_pnl']:+.4f}",
                      r['open'], f"{r['open_cost']:.4f}", f"{r['cash']:.4f}"]
            rows.append('<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in values)+'</tr>')
        page = ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="10">'
                '<title>Settlement candle paper tests</title><style>body{font:15px system-ui;max-width:1100px;'
                'margin:30px auto;padding:20px}td,th{padding:10px;text-align:left}</style>'
                '<h1>Settlement candle paper tests</h1><p>Three independent $300 accounts. One filled entry '
                'per market, up to $10 including fees, ask at most 85¢, hold to official settlement. '
                'The model arms require positive expected profit at an ask one cent worse.</p>'
                '<p>The backtest lost money. These accounts measure fresh paper performance.</p>'
                '<table><tr><th>Account</th><th>Settled</th><th>Wins</th><th>Losses</th><th>Net $</th>'
                '<th>Open</th><th>Open cost $</th><th>Cash $</th></tr>'+''.join(rows)+'</table>'
                '<p><a href="backtest/report.html">Backtest</a> · <a href="summary.json">Current results</a></p>')
        write_text(self.output/'live.html', page)
        write_text(self.output/'report.html', page.replace('<meta http-equiv="refresh" content="10">', ''))
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path)
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--model', type=Path)
    args = parser.parse_args()
    paths = Paths.discover(args.source_root, args.state_dir)
    output = paths.source/'data/reports/settlement-candles'
    with collector_slot(paths.state/'candle-paper.lock') as acquired:
        if not acquired:
            print('Candle study already running')
            return
        handler = RotatingFileHandler(paths.state/'candle-paper.log', maxBytes=500000, backupCount=2, encoding='utf-8')
        logging.basicConfig(level=logging.INFO, handlers=[handler], format='%(asctime)s %(levelname)s %(message)s')
        client = WorkspaceClient('http://127.0.0.1:8787', paths.state)
        try:
            ensure_workspace(paths, client.url)
            response = requests.get(SERIES_URL, timeout=5)
            response.raise_for_status()
            series = response.json()['series']
            if series.get('fee_type') != 'quadratic' or series.get('fee_multiplier') != PLAN['fee_multiplier']:
                raise ValueError('Series fee model changed')
            client.snapshot()
            bundle = load_bundle(args.model) if args.model else None
            study = CandleStudy(paths.state, output, bundle)
            last_export = last_csv = last_settlement = 0.
            while True:
                snapshot = None
                try:
                    snapshot = client.snapshot()
                    response = client.session.get(client.url+'/api/paper', timeout=5, allow_redirects=False)
                    response.raise_for_status()
                    quote = response.json()['quote']
                except (requests.RequestException, ValueError, KeyError):
                    quote = {}
                    LOG.warning('Waiting for workspace inputs', exc_info=True)
                now, settlements = time.time(), {}
                if now-last_settlement >= 10:
                    for ticker in study.expired_tickers(now):
                        try:
                            settlements[ticker] = public_market(ticker)
                        except (requests.RequestException, ValueError, KeyError):
                            LOG.warning('Settlement pending for %s', ticker)
                    last_settlement = now
                study.tick(quote, now, settlements, snapshot=snapshot)
                if now-last_export >= 10:
                    csv_due = now-last_csv >= 300
                    study.export(now, include_csv=csv_due)
                    last_export = now
                    if csv_due:
                        last_csv = now
                time.sleep(.5)
        finally:
            client.close()


if __name__ == '__main__':
    main()
