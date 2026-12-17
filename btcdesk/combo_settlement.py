"""Paper trade each fresh three-filter call with a $10 budget and 85c limit.

Only GET requests access market data. Entries are virtual, overlapping calls
are allowed, and positions close only against matching official settlements.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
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
from .bucko_tracker import RULE_ID, WorkspaceClient, ensure_workspace, finite, number, write_text
from .combo_paper import FILTERS, FEE_SOURCE, SERIES_URL, UNITS, fee, public_market, units
from .paper_control import control, entries_paused
from .paths import Paths

LOG = logging.getLogger(__name__)
PLAN = dict(version='combo-settlement-v1', filters=list(FILTERS), source_rule_id=RULE_ID,
            initial_cash_dollars=300, budget_per_call_dollars=10,
            budget_includes_entry_fees=True, maximum_entry_price_dollars=.85,
            sizing='Maximum whole contracts within the per-call budget',
            overlapping_calls=True, exit_policy='official_settlement_only',
            entry_latency_seconds=1, entry_max_call_age_seconds=10,
            quote_max_age_seconds=2.5, entry_attempts=1,
            fee_coefficient=.07, fee_multiplier=1, settlement_fee_dollars=0,
            fee_source=FEE_SOURCE, fee_series_source=SERIES_URL,
            history='Only calls created and first recorded after registration',
            cutoff='Honor the persistent paper-control.json entry cutoff',
            quote_rule='Fresh matching Kalshi ask; displayed size covers the entire quantity')


def quantity_for_budget(price_units, budget_units=100000):
    if not isinstance(price_units, int) or not 0 < price_units < UNITS:
        return 0
    p = Decimal(price_units) / UNITS
    q = int((Decimal(budget_units) / UNITS / (p + Decimal('.07') * p * (1-p)))
            .to_integral_value(rounding=ROUND_FLOOR))
    while q and price_units*q + fee(price_units, q) > budget_units:
        q -= 1
    return q


def entry_quote(quote, trade, now):
    if quote.get('ticker') != trade['ticker']:
        return None, 'contract_mismatch'
    at = quote.get('updated_at')
    if (quote.get('source') not in ('kalshi_rest', 'kalshi_ws') or quote.get('stale', True)
            or not number(at) or not 0 <= now-at <= PLAN['quote_max_age_seconds']
            or at < trade['intent_at']):
        return None, 'stale_or_predecision_quote'
    if not number(quote.get('strike')) or abs(quote['strike']-trade['strike']) > 1e-6:
        return None, 'strike_mismatch'
    if (not number(quote.get('close_time')) or abs(quote['close_time']-trade['close_time']) > .001
            or now >= trade['close_time']):
        return None, 'closed_or_wrong_deadline'
    side = 'yes' if trade['side'] == 'UP' else 'no'
    bid, ask, depth = (quote.get(side+k) for k in ('_bid', '_ask', '_ask_size'))
    if not (number(bid) and number(ask) and 0 <= bid <= ask < 1 and ask > 0):
        return None, 'missing_or_crossed_book'
    if ask > PLAN['maximum_entry_price_dollars']:
        return None, 'entry_above_85c'
    price = units(ask)
    if abs(price/UNITS-ask) > 1e-8:
        return None, 'unsupported_price_precision'
    qty = quantity_for_budget(price)
    if qty < 1:
        return None, 'budget_cannot_buy_one_contract'
    if not number(depth) or depth < qty:
        return None, 'insufficient_displayed_size'
    return dict(price=price, quantity=qty, depth=depth), None


def settlement_matches(market, trade):
    if (market.get('ticker') != trade['ticker'] or market.get('status') not in ('settled', 'finalized')
            or market.get('result') not in ('yes', 'no') or not number(market.get('floor_strike'))
            or abs(market['floor_strike']-trade['strike']) > 1e-6):
        return False
    close = market.get('close_time')
    if isinstance(close, str):
        try:
            close = datetime.fromisoformat(close.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return False
    return number(close) and abs(close-trade['close_time']) <= .001


class SettlementPaper:
    def __init__(self, state, output, model_id, *, now=None, study_variant=None, study_id=None, source_cursor=None,
                 candle_experiment=None, trend_experiment=None):
        if study_variant not in (None,'control','max_two','lean_agreement'):
            raise ValueError('Unknown settlement study variant')
        if study_variant is not None and not study_id:
            raise ValueError('A shadow variant requires its registered study ID')
        if candle_experiment is not None and (study_variant is not None or
                candle_experiment.get('arm') not in ('one_entry','settlement','candles')):
            raise ValueError('Unknown candle experiment arm')
        if trend_experiment is not None and (study_variant is not None or candle_experiment is not None or
                trend_experiment.get('arm') not in ('control','trend')):
            raise ValueError('Unknown trend experiment arm')
        self.state, self.output = Path(state), Path(output)
        self.state.mkdir(parents=True, exist_ok=True)
        self.output.mkdir(parents=True, exist_ok=True)
        self.source = self.state/'bucko-tracker.sqlite3'
        self.path = self.state/('combo-shadow.sqlite3' if study_variant else 'combo-settlement.sqlite3')
        self.plan = dict(PLAN, model_id=model_id)
        if trend_experiment is not None:
            self.path = self.state/'trend-paper.sqlite3'
            self.plan.update(trend_experiment=trend_experiment, maximum_entries_per_market=1,
                             overlapping_calls=False, study_version='trend-paper-v1',
                             extra_rule='One entry per ticker; matched trend settlement study')
        if candle_experiment is not None:
            self.path = self.state/'candle-paper.sqlite3'
            self.plan.update(candle_experiment=candle_experiment, maximum_entries_per_market=1,
                             overlapping_calls=False, extra_rule='One funded entry per ticker; frozen candle study',
                             study_version='candle-paper-v1')
        if study_variant:
            self.plan.update(study_version='combo-shadow-v1',study_id=study_id,study_variant=study_variant)
            self.plan['extra_rule'] = {'control':'Unchanged three-filter control',
                'max_two':'Maximum two filled entries per market, counting both directions',
                'lean_agreement':'First-observed chart lean must agree with the model'}[study_variant]
            if study_variant=='max_two':
                self.plan['maximum_entries_per_market'] = 2
            if study_variant=='lean_agreement':
                self.plan['require_chart_lean_agreement'] = True
        encoded = json.dumps(self.plan, sort_keys=True)
        self.run_id = hashlib.sha256(encoded.encode()).hexdigest()[:16]
        now = time.time() if now is None else now
        cursor = 0 if source_cursor is None else source_cursor
        if source_cursor is None and self.source.is_file():
            with closing(sqlite3.connect(self.source.as_uri()+'?mode=ro', uri=True, timeout=5)) as db:
                cursor = db.execute('SELECT COALESCE(MAX(id),0) FROM cases').fetchone()[0]
        with self.connect() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, started_at REAL NOT NULL, plan_json TEXT NOT NULL,
                    cash_units INTEGER NOT NULL, source_cursor INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS signals (
                    run_id TEXT, source_id INTEGER, ticker TEXT, created_at REAL, side TEXT,
                    quality_ok INTEGER, combo_ok INTEGER, flags_json TEXT, snapshot_json TEXT,
                    PRIMARY KEY(run_id,source_id));
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY, run_id TEXT, source_id INTEGER,
                    ticker TEXT, side TEXT, strike REAL, created_at REAL, observed_at REAL,
                    close_time REAL, intent_at REAL, entry_due_at REAL, state TEXT, reason TEXT,
                    attempted_at REAL, quantity INTEGER, entry_at REAL, entry_price_units INTEGER,
                    entry_fee_units INTEGER, total_cost_units INTEGER, entry_quote_json TEXT,
                    settlement_at REAL, settlement_result TEXT, settlement_json TEXT,
                    payout_units INTEGER, pnl_units INTEGER,
                    UNIQUE(run_id,source_id));
                CREATE TABLE IF NOT EXISTS health (
                    run_id TEXT PRIMARY KEY, checked_at REAL, state TEXT, detail TEXT);
            ''')
            db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?)',
                       (self.run_id, now, encoded, units(PLAN['initial_cash_dollars']), cursor))
            self.started = db.execute('SELECT started_at FROM runs WHERE id=?', (self.run_id,)).fetchone()[0]

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _ingest(self, db, now, source_rows=None):
        if source_rows is None and not self.source.is_file():
            return
        cursor = db.execute('SELECT source_cursor FROM runs WHERE id=?', (self.run_id,)).fetchone()[0]
        if source_rows is None:
            with closing(sqlite3.connect(self.source.as_uri()+'?mode=ro', uri=True, timeout=5)) as source:
                source.row_factory = sqlite3.Row
                rows = source.execute('SELECT * FROM cases WHERE id>? ORDER BY id', (cursor,)).fetchall()
        else:
            rows = [row for row in source_rows if row['id']>cursor]
        for row in rows:
            if (row['rule_id'] != RULE_ID or row['model_id'] != self.plan['model_id']
                    or row['created_at'] < self.started or row['observed_at'] < self.started):
                continue
            snapshot, flags = json.loads(row['snapshot_json']), json.loads(row['flags_json'])
            quality = snapshot.get('tf_seconds') == 10 and all(flags.get(k) is True for k in ('chart_fresh','model_confidence'))
            combo = quality and all(flags.get(k) is True for k in FILTERS)
            inserted = db.execute('INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?,?,?,?,?)',
                (self.run_id,row['id'],row['ticker'],row['created_at'],row['side'],int(quality),int(combo),
                 row['flags_json'],row['snapshot_json'])).rowcount
            if not combo or not inserted:
                continue
            market = snapshot.get('market') or {}
            close = market.get('close_time')
            reason = None
            if (market.get('ticker') != row['ticker'] or not number(market.get('strike'))
                    or abs(market['strike']-row['strike']) > 1e-6 or row['side'] not in ('UP','DOWN')
                    or not number(close) or row['due_at'] > close):
                reason = 'invalid_call_identity'
            elif not 0 <= now-row['created_at'] <= PLAN['entry_max_call_age_seconds']:
                reason = 'call_seen_too_late'
            elif self.plan.get('study_variant')=='lean_agreement' and flags.get('directional_lean') is not True:
                reason = 'chart_lean_disagrees'
            db.execute('''INSERT INTO trades
                (run_id,source_id,ticker,side,strike,created_at,observed_at,close_time,
                 intent_at,entry_due_at,state,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (self.run_id,row['id'],row['ticker'],row['side'],row['strike'],row['created_at'],row['observed_at'],
                 close,now,now+PLAN['entry_latency_seconds'],'skipped' if reason else 'intent',reason))
        if rows:
            db.execute('UPDATE runs SET source_cursor=? WHERE id=?', (rows[-1]['id'],self.run_id))

    def tick(self, quote, now, settlements=None, *, source_rows=None):
        settlements = settlements or {}
        paused = entries_paused(self.state, now)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not paused:
                self._ingest(db, now, source_rows)
            else:
                db.execute("UPDATE trades SET state='skipped',reason='paper_trading_stopped' WHERE run_id=? AND state='intent'", (self.run_id,))
            for row in db.execute("SELECT * FROM trades WHERE run_id=? AND state='open' AND close_time<=?", (self.run_id,now)).fetchall():
                market = settlements.get(row['ticker']) or {}
                if not settlement_matches(market, row):
                    continue
                won = (market['result']=='yes') == (row['side']=='UP')
                payout = row['quantity']*UNITS if won else 0
                db.execute('''UPDATE trades SET state='settled',settlement_at=?,settlement_result=?,
                    settlement_json=?,payout_units=?,pnl_units=? WHERE id=?''',
                    (now,market['result'],json.dumps(finite(market),sort_keys=True),payout,payout-row['total_cost_units'],row['id']))
                db.execute('UPDATE runs SET cash_units=cash_units+? WHERE id=?', (payout,self.run_id))
            used = Counter()
            for row in db.execute("SELECT * FROM trades WHERE run_id=? AND state='intent' AND entry_due_at<=? ORDER BY id", (self.run_id,now)).fetchall():
                reason = None
                fill = None
                if not 0 <= now-row['created_at'] <= PLAN['entry_max_call_age_seconds']:
                    reason = 'entry_window_expired'
                else:
                    fill, reason = entry_quote(quote, row, now)
                if fill is not None:
                    key = (row['ticker'],row['side'],quote['updated_at'],fill['price'])
                    if used[key]+fill['quantity'] > fill['depth']:
                        reason = 'displayed_size_already_used'
                    cost = fill['price']*fill['quantity']+fee(fill['price'],fill['quantity'])
                    cash = db.execute('SELECT cash_units FROM runs WHERE id=?', (self.run_id,)).fetchone()[0]
                    if reason is None and cash < cost:
                        reason = 'insufficient_virtual_cash'
                    if reason is None and self.plan.get('maximum_entries_per_market'):
                        count = db.execute('SELECT COUNT(*) FROM trades WHERE run_id=? AND ticker=? AND entry_at IS NOT NULL',
                                           (self.run_id,row['ticker'])).fetchone()[0]
                        if count >= self.plan['maximum_entries_per_market']:
                            reason = 'market_entry_limit'
                    if reason is None:
                        reason = self.entry_reason(db, row, fill)
                saved_quote = json.dumps(finite(quote), sort_keys=True)
                if reason:
                    db.execute("UPDATE trades SET state='skipped',reason=?,attempted_at=?,entry_quote_json=? WHERE id=?",
                               (reason,now,saved_quote,row['id']))
                    continue
                used[key] += fill['quantity']
                db.execute('UPDATE runs SET cash_units=cash_units-? WHERE id=?', (cost,self.run_id))
                db.execute('''UPDATE trades SET state='open',attempted_at=?,quantity=?,entry_at=?,entry_price_units=?,
                    entry_fee_units=?,total_cost_units=?,entry_quote_json=? WHERE id=?''',
                    (now,fill['quantity'],now,fill['price'],fee(fill['price'],fill['quantity']),cost,saved_quote,row['id']))
            opened = db.execute("SELECT COUNT(*) FROM trades WHERE run_id=? AND state='open'", (self.run_id,)).fetchone()[0]
            stamp = quote.get('updated_at')
            fresh = number(stamp) and 0 <= now-stamp <= PLAN['quote_max_age_seconds'] and not quote.get('stale', True)
            state = ('Finishing settlements' if opened else 'Stopped') if paused else 'Paper trading' if fresh else 'Waiting for quotes'
            detail = ('Entries stopped; existing positions await official settlement' if opened else 'All paper entries stopped') if paused else 'Three filters; $10 budget; entry <= 85c; hold to official settlement'
            db.execute('INSERT OR REPLACE INTO health VALUES(?,?,?,?)', (self.run_id,now,state,detail))

    def entry_reason(self, db, row, fill):
        """Additional admission policy for explicitly registered experiments."""
        return None

    def expired_tickers(self, now):
        with self.connect() as db:
            return [r[0] for r in db.execute("SELECT DISTINCT ticker FROM trades WHERE run_id=? AND state='open' AND close_time<=?", (self.run_id,now))]

    def summary(self, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            run = db.execute('SELECT * FROM runs WHERE id=?', (self.run_id,)).fetchone()
            trades = [dict(r) for r in db.execute('SELECT * FROM trades WHERE run_id=? ORDER BY id', (self.run_id,))]
            signals = db.execute('SELECT quality_ok,combo_ok FROM signals WHERE run_id=?', (self.run_id,)).fetchall()
            health = db.execute('SELECT * FROM health WHERE run_id=?', (self.run_id,)).fetchone()
        complete = [r for r in trades if r['state']=='settled']
        opened = [r for r in trades if r['state']=='open']
        profit = sum(r['pnl_units'] for r in complete)
        cost = sum(r['total_cost_units'] for r in trades if r['entry_at'] is not None)
        try:
            cutoff = control(self.state)
        except (OSError,ValueError,TypeError,AttributeError):
            cutoff = {'error':'Invalid control; entries paused'}
        return dict(run_id=self.run_id,plan=self.plan,started_at=self.started,updated_at=now,control=cutoff,
            health=dict(health) if health else None,
            results=dict(captured_model_calls=len(signals),eligible_calls=sum(r['combo_ok'] for r in signals),
                entries=sum(r['entry_at'] is not None for r in trades),intents=sum(r['state']=='intent' for r in trades),
                settled=len(complete),wins=sum(r['payout_units']>0 for r in complete),losses=sum(r['payout_units']==0 for r in complete),
                win_rate=sum(r['payout_units']>0 for r in complete)/len(complete) if complete else None,
                open=len(opened),open_cost=sum(r['total_cost_units'] for r in opened)/UNITS,
                skipped=sum(r['state']=='skipped' for r in trades),
                skip_reasons=dict(Counter(r['reason'] for r in trades if r['state']=='skipped')),
                cash=run['cash_units']/UNITS,equity_floor=run['cash_units']/UNITS,
                realized_pnl=profit/UNITS,total_entry_cost=cost/UNITS,
                fees=sum(r['entry_fee_units'] or 0 for r in trades)/UNITS,
                payouts=sum(r['payout_units'] for r in complete)/UNITS,
                markets=len({r['ticker'] for r in trades if r['entry_at'] is not None})),
            recent=trades[-40:][::-1],measurement='Forward paper fills with fees; official settlement P&L. Open positions stay debited.')

    def export(self, now=None, *, include_csv=True):
        result = self.summary(now)
        write_text(self.output/'summary.json',json.dumps(result,indent=2,allow_nan=False))
        write_text(self.output/'plan.json',json.dumps(dict(run_id=self.run_id,started_at=self.started,**self.plan),indent=2))
        if include_csv:
            with self.connect() as db:
                for table in ('trades','signals'):
                    cursor = db.execute('SELECT * FROM '+table+' WHERE run_id=? ORDER BY '+('id' if table=='trades' else 'source_id'), (self.run_id,))
                    output = io.StringIO(newline='')
                    writer = csv.writer(output)
                    writer.writerow([r[0] for r in cursor.description])
                    writer.writerows(cursor.fetchall())
                    write_text(self.output/(table+'.csv'),output.getvalue())
        write_text(self.output/'live.html',render(result))
        write_text(self.output/'report.html',render(result,embedded=True))
        return result


def render(result, embedded=False):
    esc = lambda v:html.escape(str(v))
    def local(at):
        return datetime.fromtimestamp(at,ZoneInfo('America/Los_Angeles')).strftime('%b %d %I:%M:%S %p PT') if at else '—'
    row = result['results']
    health = result['health'] or {}
    variant_note = ''
    if result['plan'].get('study_variant'):
        variant_note = '<p><b>Shadow experiment:</b> '+esc(result['plan']['extra_rule'])+'. Independent $300 account; shared prospective start and input snapshots.</p>'
    headings = ['Entries','Settled','Wins','Losses','Net realized P&L','Cash','Open','Open entry cost','Skipped','Entry fees']
    values = [row['entries'],row['settled'],row['wins'],row['losses'],f"${row['realized_pnl']:+.4f}",
              f"${row['cash']:.4f}",row['open'],f"${row['open_cost']:.4f}",row['skipped'],f"${row['fees']:.4f}"]
    recent = []
    for trade in result['recent']:
        fields = [local(trade['created_at']),trade['ticker'],trade['side'],trade['state'],trade['quantity'] or '—',
                  trade['entry_price_units']/UNITS if trade['entry_price_units'] is not None else '—',
                  local(trade['close_time']),trade['settlement_result'] or '—',
                  f"${trade['pnl_units']/UNITS:+.4f}" if trade['pnl_units'] is not None else '—',trade['reason'] or '—']
        recent.append('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in fields)+'</tr>')
    downloads = '' if embedded else '<p><a href="trades.csv">Trades CSV</a> · <a href="signals.csv">Signals CSV</a> · <a href="summary.json">Summary JSON</a> · <a href="plan.json">Fixed plan</a></p>'
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10"><title>$10 combo settlement paper test</title>
<style>body{{font:15px/1.6 system-ui;background:#10191f;color:#e0e9ec;max-width:1450px;margin:30px auto;padding:0 20px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse}}th,td{{text-align:left;padding:10px;border-bottom:1px solid #2c3b44;white-space:nowrap}}p,small{{color:#a0b2bc}}a{{color:#80cde5}}</style>
<h1>$10 combo · hold to settlement</h1><p><b>{esc(health.get('state','Starting'))}</b> · Checked {esc(local(health.get('checked_at')))}</p>
{variant_note}
<p>Model direction + timeframe agreement + matching 15-minute bias + no fresh opposing zone within $15.</p>
<p>Up to $10 per call including entry fees. Whole contracts, ask at or below 85¢, displayed size covers the quantity. One-second reaction delay; call at most ten seconds old. Repeated and overlapping calls are allowed.</p>
<p>New calls only, from {esc(local(result['started_at']))}. Entries stop {esc(local(result['control'].get('stop_at')))}. Each position stays open until its official exchange result. Starting virtual cash: $300.</p>
<div class="scroll"><table><tr>{''.join('<th>'+esc(v)+'</th>' for v in headings)}</tr><tr>{''.join('<td>'+esc(v)+'</td>' for v in values)}</tr></table></div>
<p>Captured model calls: {row['captured_model_calls']} · Qualifying combo calls: {row['eligible_calls']} · Markets entered: {row['markets']}. Skipped entries: {esc(json.dumps(row['skip_reasons']))}.</p>
<p>Realized P&L includes <a href="{FEE_SOURCE}">entry fees</a>; settlement has no separate fee. Open entry costs remain debited; the displayed cash is also the equity floor if all open positions lose. Fills are simulated against observed quotes and size.</p>
<h2>Recent calls</h2><div class="scroll"><table><tr>{''.join('<th>'+v+'</th>' for v in ['Call time','Market','Direction','State','Contracts','Entry','Market close','Result','Net P&L','Skip reason'])}</tr>{''.join(recent) or '<tr><td colspan="10">Waiting for the next fresh qualifying call</td></tr>'}</table></div>
{downloads}<small>Run {esc(result['run_id'])} · {esc(result['measurement'])}</small></html>'''


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path)
    parser.add_argument('--state-dir',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--url',default='http://127.0.0.1:8787')
    parser.add_argument('--model-id',default='6dbc33ae9f3a6f53')
    parser.add_argument('--report',action='store_true')
    args = parser.parse_args(argv)
    paths = Paths.discover(args.source_root,args.state_dir)
    output = args.output or paths.source/'data/reports/combo-settlement'
    paths.state.mkdir(parents=True,exist_ok=True)
    output.mkdir(parents=True,exist_ok=True)
    if args.report:
        print(json.dumps(SettlementPaper(paths.state,output,args.model_id).export()['results']))
        return 0
    with collector_slot(paths.state/'combo-settlement.lock') as acquired:
        if not acquired:
            print('Settlement paper test is already running')
            return 0
        handler = RotatingFileHandler(paths.state/'combo-settlement.log',maxBytes=500000,backupCount=2,encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logging.basicConfig(level=logging.INFO,handlers=[handler])
        client = WorkspaceClient(args.url,paths.state)
        try:
            ensure_workspace(paths,args.url)
            response = requests.get(SERIES_URL,timeout=5)
            response.raise_for_status()
            series = response.json()['series']
            if series.get('fee_type') != 'quadratic' or series.get('fee_multiplier') != PLAN['fee_multiplier']:
                raise ValueError('BTC15 fee model changed; verify fees before starting entries')
            client.snapshot()
            engine = SettlementPaper(paths.state,output,args.model_id)
            LOG.info('Started settlement paper test %s',engine.run_id)
            last_export, last_settlement = 0., 0.
            while True:
                try:
                    response = client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    if response.status_code == 401:
                        client.snapshot()
                        response = client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    response.raise_for_status()
                    quote = response.json()['quote']
                except (requests.RequestException,ValueError,KeyError):
                    quote = {}
                    LOG.warning('Workspace quote unavailable')
                now = time.time()
                settlements = {}
                if now-last_settlement >= 10:
                    for ticker in engine.expired_tickers(now):
                        try:
                            settlements[ticker] = public_market(ticker)
                        except (requests.RequestException,KeyError,ValueError):
                            LOG.warning('Official settlement pending for %s',ticker)
                    last_settlement = now
                engine.tick(quote,now,settlements)
                if now-last_export >= 10:
                    try:
                        result = engine.export(now)
                    except OSError:
                        LOG.exception('Report unavailable; ledger remains recorded')
                        result = engine.summary(now)
                    last_export = now
                    if result['health']['state'] == 'Stopped':
                        LOG.info('Stopped; final results %s',result['results'])
                        return 0
                time.sleep(1)
        except KeyboardInterrupt:
            return 0
        finally:
            client.close()


if __name__ == '__main__':
    raise SystemExit(main())
