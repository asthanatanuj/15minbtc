"""Forward-only paper execution of the fixed three-filter Bucko combination.

Uses GET requests for market data and a separate SQLite simulation ledger.
There is no exchange order submission path.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import csv
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import hashlib
import html
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import math
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote as urlquote
from zoneinfo import ZoneInfo

import requests

from btc15.desktop_recovery import collector_slot
from .bucko_tracker import RULE_ID, WorkspaceClient, ensure_workspace, write_text
from .paths import Paths
from .paper_control import entries_paused

LOG = logging.getLogger(__name__)
UNITS = 10000
FILTERS = ('timeframe_alignment', 'bias_15m', 'fresh_zone_clear')
FEE_SOURCE = 'https://kalshi.com/docs/kalshi-fee-schedule.pdf'
SERIES_URL = 'https://api.elections.kalshi.com/trade-api/v2/series/KXBTC15M'
PLAN = dict(version='combo-paper-v1', filters=list(FILTERS), source_rule_id=RULE_ID,
            initial_cash_dollars=300, quantity=1, entry_latency_seconds=1,
            exit_latency_seconds=1, entry_max_call_age_seconds=10,
            quote_max_age_seconds=2.5, timely_exit_grace_seconds=5,
            minimum_room_before_close_seconds=5, duration_seconds=86400,
            fee_coefficient=.07, fee_multiplier=1, fee_quantum_dollars=.0001,
            fee_source=FEE_SOURCE, fee_series_source=SERIES_URL,
            sensitivity_slippage_dollars_per_leg=.01,
            take_profit_dollars=.10, stop_loss_dollars=.10,
            historical_calls='excluded; all entries follow simulation registration',
            quote_rule='Fresh matching Kalshi ask/bid and displayed size >= quantity',
            missing_exit='Keep position and cash debit; retry exit, then official settlement only')


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def units(value):
    return int((Decimal(str(value)) * UNITS).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def fee(price_units, quantity=1):
    """July 2026 schedule: round fee + position cost up to a centicent."""
    p = Decimal(price_units) / UNITS
    gross = p * quantity
    raw = Decimal('.07') * Decimal(str(PLAN['fee_multiplier'])) * quantity * p * (1-p)
    rounded = (gross + raw).quantize(Decimal('.0001'), rounding=ROUND_CEILING) - gross
    return units(rounded)


def public_market(ticker):
    if not re.fullmatch(r'KXBTC15M-[A-Z0-9-]+', ticker):
        raise ValueError('Unexpected contract ticker')
    response = requests.get('https://api.elections.kalshi.com/trade-api/v2/markets/' + urlquote(ticker, safe=''), timeout=3)
    response.raise_for_status()
    return response.json()['market']


def executable(quote, trade, now, *, buy, after):
    if quote.get('ticker') != trade['ticker']:
        return None, 'contract_mismatch'
    stamp = quote.get('updated_at')
    if (quote.get('source') not in ('kalshi_rest', 'kalshi_ws') or quote.get('stale', True)
            or not number(stamp) or not 0 <= now-stamp <= PLAN['quote_max_age_seconds'] or stamp < after):
        return None, 'stale_or_predecision_quote'
    if not number(quote.get('strike')) or abs(quote['strike']-trade['strike']) > 1e-6:
        return None, 'strike_mismatch'
    if not number(quote.get('close_time')) or abs(quote['close_time']-trade['close_time']) > .001 or now >= trade['close_time']:
        return None, 'market_closed_or_wrong_deadline'
    side = 'yes' if trade['side'] == 'UP' else 'no'
    bid, ask = quote.get(side+'_bid'), quote.get(side+'_ask')
    price, depth = quote.get(side+('_ask' if buy else '_bid')), quote.get(side+('_ask_size' if buy else '_bid_size'))
    if not (number(bid) and number(ask) and 0 <= bid <= ask <= 1 and number(price) and 0 <= price <= 1):
        return None, 'missing_or_crossed_book'
    if buy and not 0 < price < 1:
        return None, 'invalid_entry_price'
    if not number(depth) or depth < PLAN['quantity']:
        return None, 'insufficient_displayed_size'
    return units(price), None


class PaperTest:
    def __init__(self, state, output, model_id, *, exit_policy='60s', now=None, hours=24):
        if exit_policy not in ('60s', 'tp10', 'tp10_sl10'):
            raise ValueError('Unknown exit policy')
        if not number(hours) or not 0 < hours <= 168:
            raise ValueError('Simulation duration must be between zero and 168 hours')
        self.state, self.output = Path(state), Path(output)
        self.state.mkdir(parents=True, exist_ok=True)
        self.output.mkdir(parents=True, exist_ok=True)
        self.source = self.state/'bucko-tracker.sqlite3'
        self.path = self.state/'combo-paper.sqlite3'
        self.plan = dict(PLAN, model_id=model_id, exit_policy=exit_policy, duration_seconds=float(hours)*3600)
        encoded = json.dumps(self.plan, sort_keys=True)
        self.run_id = hashlib.sha256(encoded.encode()).hexdigest()[:16]
        now = time.time() if now is None else now
        with self.connect() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, started_at REAL NOT NULL, ends_at REAL NOT NULL, plan_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS accounts (run_id TEXT, arm TEXT, cash_units INTEGER NOT NULL, PRIMARY KEY(run_id,arm));
                CREATE TABLE IF NOT EXISTS signals (
                    run_id TEXT, source_id INTEGER, ticker TEXT, created_at REAL, due_at REAL, side TEXT,
                    chart_ok INTEGER, combo_ok INTEGER, flags_json TEXT, outcome_state TEXT, success INTEGER,
                    PRIMARY KEY(run_id,source_id));
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY, run_id TEXT, source_id INTEGER, arm TEXT, ticker TEXT, side TEXT,
                    created_at REAL, due_at REAL, close_time REAL, strike REAL, intent_at REAL, entry_due_at REAL,
                    state TEXT, reason TEXT, entry_at REAL, entry_price_units INTEGER, entry_fee_units INTEGER,
                    entry_quote_json TEXT, exit_trigger_at REAL, exit_reason TEXT, exit_at REAL,
                    exit_price_units INTEGER, exit_fee_units INTEGER, exit_quote_json TEXT,
                    pnl_units INTEGER, stressed_pnl_units INTEGER, mark_units INTEGER, mark_at REAL,
                    missed_deadline INTEGER DEFAULT 0, UNIQUE(run_id,arm,source_id));
                CREATE INDEX IF NOT EXISTS combo_open ON trades(run_id,state);
                CREATE TABLE IF NOT EXISTS health (run_id TEXT PRIMARY KEY, checked_at REAL, state TEXT, detail TEXT);
            ''')
            db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?)', (self.run_id, now, now+self.plan['duration_seconds'], encoded))
            run = db.execute('SELECT * FROM runs WHERE id=?', (self.run_id,)).fetchone()
            self.started, self.ends = run['started_at'], run['ends_at']
            for arm in ('combo', 'model'):
                db.execute('INSERT OR IGNORE INTO accounts VALUES(?,?,?)', (self.run_id, arm, units(PLAN['initial_cash_dollars'])))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _ingest(self, db, now):
        if not self.source.is_file():
            return
        last = db.execute('SELECT COALESCE(MAX(source_id),0) FROM signals WHERE run_id=?', (self.run_id,)).fetchone()[0]
        with closing(sqlite3.connect(self.source.resolve().as_uri()+'?mode=ro', uri=True, timeout=3)) as source:
            source.row_factory = sqlite3.Row
            rows = source.execute('''SELECT * FROM cases WHERE id>? AND rule_id=? AND model_id=?
                AND created_at>=? AND created_at<? ORDER BY id''',
                (last, RULE_ID, self.plan['model_id'], self.started, self.ends)).fetchall()
            for source_row in rows:
                row = dict(source_row)
                snapshot, flags = json.loads(row['snapshot_json']), json.loads(row['flags_json'])
                chart_ok = snapshot.get('tf_seconds') == 10 and flags.get('chart_fresh') is True and flags.get('model_confidence') is True
                combo_ok = chart_ok and all(flags.get(k) is True for k in FILTERS)
                db.execute('INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (self.run_id, row['id'], row['ticker'], row['created_at'], row['due_at'], row['side'],
                            int(chart_ok), int(combo_ok), row['flags_json'], row['state'], row['success']))
                close = (snapshot.get('market') or {}).get('close_time')
                for arm, eligible in (('model', chart_ok), ('combo', combo_ok)):
                    if not eligible:
                        continue
                    reason = None
                    if (not number(close) or not number(row['strike']) or row['strike'] <= 0
                            or abs(row['due_at']-row['created_at']-60) > .001 or row['side'] not in ('UP','DOWN')):
                        reason = 'invalid_call'
                    elif not 0 <= now-row['created_at'] <= PLAN['entry_max_call_age_seconds']:
                        reason = 'call_seen_too_late'
                    elif row['due_at'] > close-PLAN['minimum_room_before_close_seconds']:
                        reason = 'deadline_too_close_to_market_close'
                    db.execute('''INSERT OR IGNORE INTO trades
                        (run_id,source_id,arm,ticker,side,created_at,due_at,close_time,strike,intent_at,entry_due_at,state,reason)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (self.run_id,row['id'],arm,row['ticker'],row['side'],row['created_at'],row['due_at'],
                         close,row['strike'],now,now+PLAN['entry_latency_seconds'],'skipped' if reason else 'intent',reason))
            pending = db.execute("SELECT source_id FROM signals WHERE run_id=? AND outcome_state='pending'", (self.run_id,)).fetchall()
            for row in pending:
                result = source.execute('SELECT state,success FROM cases WHERE id=?', (row['source_id'],)).fetchone()
                if result:
                    db.execute('UPDATE signals SET outcome_state=?,success=? WHERE run_id=? AND source_id=?',
                               (result['state'],result['success'],self.run_id,row['source_id']))

    def _close(self, db, row, quote, now, price, *, settled=False):
        exit_fee = 0 if settled else fee(price)
        pnl = price-exit_fee-row['entry_price_units']-row['entry_fee_units']
        # Sensitivity only: one cent worse on each execution, with fee recalculation.
        stress_entry = min(UNITS, row['entry_price_units']+units(.01))
        stress_exit = price if settled else max(0, price-units(.01))
        stressed = stress_exit-(0 if settled else fee(stress_exit))-stress_entry-fee(stress_entry)
        db.execute('UPDATE accounts SET cash_units=cash_units+? WHERE run_id=? AND arm=?',
                   (price-exit_fee,self.run_id,row['arm']))
        db.execute('''UPDATE trades SET state=?,exit_at=?,exit_price_units=?,exit_fee_units=?,
            exit_quote_json=?,pnl_units=?,stressed_pnl_units=?,missed_deadline=? WHERE id=? AND state='open' ''',
            ('settled' if settled else 'closed',now,price,exit_fee,json.dumps(quote,sort_keys=True),pnl,stressed,
             int(settled or now > row['due_at']+PLAN['timely_exit_grace_seconds']),row['id']))

    def tick(self, quote, now, settlements=None):
        settlements = settlements or {}
        paused = entries_paused(self.state, now)
        with self.connect() as db:
            if not paused:
                self._ingest(db, now)
            else:
                db.execute("UPDATE trades SET state='skipped',reason='paper_trading_stopped' WHERE run_id=? AND state='intent'", (self.run_id,))
            # Resolve older positions first, before allowing a new entry in that arm.
            for original in db.execute("SELECT * FROM trades WHERE run_id=? AND state='open' ORDER BY id", (self.run_id,)).fetchall():
                row = dict(original)
                if now >= row['close_time']:
                    market = settlements.get(row['ticker']) or {}
                    if (market.get('ticker') == row['ticker'] and market.get('status') in ('settled','finalized')
                            and market.get('result') in ('yes','no')):
                        won = (market['result']=='yes') == (row['side']=='UP')
                        self._close(db,row,market,now,UNITS if won else 0,settled=True)
                        continue
                mark, mark_error = executable(quote,row,now,buy=False,after=row['entry_at'])
                if mark is not None:
                    db.execute('UPDATE trades SET mark_units=?,mark_at=? WHERE id=?', (mark,quote['updated_at'],row['id']))
                if row['exit_trigger_at'] is None:
                    trigger, reason = None, None
                    if now >= row['due_at']:
                        trigger, reason = row['due_at'], '60_second_deadline'
                    elif mark is not None and self.plan['exit_policy'] in ('tp10','tp10_sl10') and mark >= row['entry_price_units']+units(.10):
                        trigger, reason = now, 'take_profit_10c'
                    elif mark is not None and self.plan['exit_policy']=='tp10_sl10' and mark <= row['entry_price_units']-units(.10):
                        trigger, reason = now, 'stop_loss_10c'
                    if trigger is not None:
                        row.update(exit_trigger_at=trigger,exit_reason=reason)
                        db.execute('UPDATE trades SET exit_trigger_at=?,exit_reason=? WHERE id=?', (trigger,reason,row['id']))
                if row['exit_trigger_at'] is not None and now >= row['exit_trigger_at']+PLAN['exit_latency_seconds']:
                    price, error = executable(quote,row,now,buy=False,after=row['exit_trigger_at'])
                    if price is not None:
                        self._close(db,row,quote,now,price)
                        continue
                    db.execute('UPDATE trades SET reason=? WHERE id=?', (error,row['id']))
                if now > row['due_at']+PLAN['timely_exit_grace_seconds']:
                    db.execute('UPDATE trades SET missed_deadline=1 WHERE id=?', (row['id'],))
            for row in db.execute("SELECT * FROM trades WHERE run_id=? AND state='intent' AND entry_due_at<=? ORDER BY id", (self.run_id,now)).fetchall():
                reason = None
                price = None
                if now > row['created_at']+PLAN['entry_max_call_age_seconds']:
                    reason = 'entry_window_expired'
                elif db.execute("SELECT 1 FROM trades WHERE run_id=? AND arm=? AND state='open'", (self.run_id,row['arm'])).fetchone():
                    reason = 'previous_position_still_open'
                else:
                    price, reason = executable(quote,row,now,buy=True,after=row['intent_at'])
                cash = db.execute('SELECT cash_units FROM accounts WHERE run_id=? AND arm=?', (self.run_id,row['arm'])).fetchone()[0]
                if reason is None and cash < price+fee(price):
                    reason = 'insufficient_virtual_cash'
                if reason:
                    db.execute("UPDATE trades SET state='skipped',reason=? WHERE id=?", (reason,row['id']))
                    continue
                cost = price+fee(price)
                db.execute('UPDATE accounts SET cash_units=cash_units-? WHERE run_id=? AND arm=?', (cost,self.run_id,row['arm']))
                db.execute('''UPDATE trades SET state='open',entry_at=?,entry_price_units=?,entry_fee_units=?,entry_quote_json=?
                    WHERE id=? AND state='intent' ''', (now,price,fee(price),json.dumps(quote,sort_keys=True),row['id']))
                mark, _ = executable(quote,row,now,buy=False,after=row['intent_at'])
                if mark is not None:
                    db.execute('UPDATE trades SET mark_units=?,mark_at=? WHERE id=?', (mark,quote['updated_at'],row['id']))
            active = db.execute("SELECT COUNT(*) FROM trades WHERE run_id=? AND state IN ('intent','open')", (self.run_id,)).fetchone()[0]
            quote_fresh = (number(quote.get('updated_at')) and 0 <= now-quote['updated_at'] <= PLAN['quote_max_age_seconds']
                           and not quote.get('stale',True))
            status = 'Completed' if now >= self.ends and not active else 'Paper testing' if quote_fresh else 'Waiting for quotes'
            detail = 'Virtual fills only; original call deadline controls exits' if quote_fresh else 'Missing or stale quote; open cash exposure stays recorded'
            if paused:
                status = 'Finishing settlements' if active else 'Stopped'
                detail = 'Paper entry cutoff reached; existing positions remain recorded' if active else 'All paper entries stopped'
            db.execute('INSERT OR REPLACE INTO health VALUES(?,?,?,?)', (self.run_id,now,status,detail))

    def expired_tickers(self, now):
        with self.connect() as db:
            return [r[0] for r in db.execute("SELECT DISTINCT ticker FROM trades WHERE run_id=? AND state='open' AND close_time<=?", (self.run_id,now))]

    def summary(self, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            trades = [dict(r) for r in db.execute('SELECT * FROM trades WHERE run_id=? ORDER BY id', (self.run_id,))]
            signals = [dict(r) for r in db.execute('SELECT * FROM signals WHERE run_id=? ORDER BY source_id', (self.run_id,))]
            accounts = {r['arm']:r['cash_units'] for r in db.execute('SELECT * FROM accounts WHERE run_id=?', (self.run_id,))}
            health = db.execute('SELECT * FROM health WHERE run_id=?', (self.run_id,)).fetchone()
        arms = {}
        for arm in ('combo','model'):
            rows = [r for r in trades if r['arm']==arm]
            complete = [r for r in rows if r['state'] in ('closed','settled')]
            opened = [r for r in rows if r['state']=='open']
            qualifying = [r for r in signals if r['combo_ok' if arm=='combo' else 'chart_ok']]
            scored = [r for r in qualifying if r['outcome_state']=='scored' and r['success'] in (0,1)]
            profit = sum(r['pnl_units'] for r in complete)
            marked = 0
            unmarked = 0
            for row in opened:
                if row['mark_at'] is not None and now-row['mark_at'] <= PLAN['quote_max_age_seconds']:
                    marked += row['mark_units']-fee(row['mark_units'])
                else:
                    unmarked += 1
            values = dict(signals=len(qualifying),intents=sum(r['state']=='intent' for r in rows),
                          entries=sum(r['entry_at'] is not None for r in rows),completed=len(complete),
                          profitable=sum(r['pnl_units']>0 for r in complete),losing=sum(r['pnl_units']<0 for r in complete),
                          flat=sum(r['pnl_units']==0 for r in complete),open=len(opened),unmarked_positions=unmarked,
                          skipped=sum(r['state']=='skipped' for r in rows),
                          skip_reasons=dict(Counter(r['reason'] for r in rows if r['state']=='skipped')),
                          timely_exits=sum(r['state']=='closed' and not r['missed_deadline'] for r in rows),
                          late_exits=sum(r['state']=='closed' and r['missed_deadline'] for r in rows),
                          settlements=sum(r['state']=='settled' for r in rows),
                          missed_deadlines=sum(r['missed_deadline'] for r in rows),
                          cash=accounts[arm]/UNITS,realized_pnl=profit/UNITS,
                          stressed_realized_pnl=sum(r['stressed_pnl_units'] for r in complete)/UNITS,
                          fees=sum((r['entry_fee_units'] or 0)+(r['exit_fee_units'] or 0) for r in rows)/UNITS,
                          equity_conservative=(accounts[arm]+marked)/UNITS,
                          minimum_equity=accounts[arm]/UNITS,
                          open_cost=sum(r['entry_price_units']+r['entry_fee_units'] for r in opened)/UNITS,
                          trading_win_rate=sum(r['pnl_units']>0 for r in complete)/len(complete) if complete else None,
                          prediction_scored=len(scored),prediction_correct=sum(r['success'] for r in scored),
                          prediction_rate=sum(r['success'] for r in scored)/len(scored) if scored else None)
            arms[arm] = values
        return dict(run_id=self.run_id,plan=self.plan,started_at=self.started,ends_at=self.ends,updated_at=now,
                    health=dict(health) if health else None,arms=arms,captured_signals=len(signals),
                    chart_quality_excluded=sum(not r['chart_ok'] for r in signals),recent=trades[-30:][::-1],
                    measurement='Forward simulated ask-to-bid executions; cash P&L includes fees. Unpriced open positions are valued at zero.')

    def export(self, now=None):
        result = self.summary(now)
        write_text(self.output/'summary.json',json.dumps(result,indent=2,allow_nan=False))
        write_text(self.output/'plan.json',json.dumps(dict(run_id=self.run_id,started_at=self.started,ends_at=self.ends,**self.plan),indent=2))
        with self.connect() as db:
            for table in ('trades','signals'):
                cursor = db.execute('SELECT * FROM '+table+' WHERE run_id=? ORDER BY '+('id' if table=='trades' else 'source_id'), (self.run_id,))
                output = io.StringIO(newline=''); writer = csv.writer(output)
                writer.writerow([r[0] for r in cursor.description]);writer.writerows(cursor.fetchall())
                write_text(self.output/(table+'.csv'),output.getvalue())
        write_text(self.output/'live.html',render(result))
        write_text(self.output/'report.html',render(result,embedded=True))
        return result


def render(summary, embedded=False):
    esc = lambda value:html.escape(str(value))
    money = lambda value:f'${value:+.4f}'
    def local(at):
        return datetime.fromtimestamp(at,ZoneInfo('America/Los_Angeles')).strftime('%b %d %I:%M:%S %p PT') if at else '—'
    rows = []
    for arm, row in summary['arms'].items():
        values = [('Three-filter combo' if arm=='combo' else 'Model alone'),row['signals'],row['entries'],row['completed'],
                  row['profitable'],row['losing'],money(row['realized_pnl']),money(row['stressed_realized_pnl']),
                  money(row['cash']),money(row['equity_conservative']),row['open'],row['skipped'],row['missed_deadlines']]
        rows.append('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in values)+'</tr>')
    recent = []
    for row in summary['recent']:
        values = [local(row['created_at']),row['arm'],row['side'],row['state'],
                  row['entry_price_units']/UNITS if row['entry_price_units'] is not None else '—',
                  row['exit_price_units']/UNITS if row['exit_price_units'] is not None else '—',
                  money(row['pnl_units']/UNITS) if row['pnl_units'] is not None else '—',
                  row['exit_reason'] or row['reason'] or '—']
        recent.append('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in values)+'</tr>')
    health = summary['health'] or {}
    downloads = '' if embedded else '<p><a href="trades.csv">Trades CSV</a> · <a href="signals.csv">Signals CSV</a> · <a href="plan.json">Fixed plan</a> · <a href="summary.json">Summary JSON</a></p>'
    details = []
    for arm,row in summary['arms'].items():
        details.append('<p><b>'+esc(arm)+'</b> · Fees '+esc(money(row['fees']))+' · Timely exits '+str(row['timely_exits'])+
                       ' · Late exits '+str(row['late_exits'])+' · Settlements '+str(row['settlements'])+
                       ' · Open cost '+esc(money(row['open_cost']))+' · Unpriced positions '+str(row['unmarked_positions'])+
                       '<br>Skipped: '+esc(json.dumps(row['skip_reasons']))+'</p>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10"><title>Combo paper trading test</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;background:#10191f;color:#e0e9ec;max-width:1300px;margin:30px auto;padding:0 20px}}h1{{font-size:28px}}p,small{{color:#a0b2bc}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}th,td{{text-align:left;padding:10px;border-bottom:1px solid #2c3b44;white-space:nowrap}}th,a{{color:#80cde5}}</style></head><body>
<h1>Combo paper trading test</h1><p><b>{esc(health.get('state','Starting'))}</b> · Checked {esc(local(health.get('checked_at')))}</p>
<p>Fixed combo: model direction + three-of-four timeframe agreement + matching 15-minute bias + no fresh opposing zone within $15.</p>
<p>Two separate $300 virtual accounts. One contract per signal. Buy at a fresh ask with displayed size; sell at a fresh bid. Entry and exit each include one second of simulated reaction time.
Exit policy: {esc(summary['plan']['exit_policy'])}. The time exit targets the original call’s +60-second deadline. Only calls issued after {esc(local(summary['started_at']))} are eligible; entries end {esc(local(summary['ends_at']))}.</p>
<div class="scroll"><table><thead><tr>{''.join('<th>'+esc(v)+'</th>' for v in ['Strategy','Signals','Entries','Completed','Profitable','Losing','Net realized P&L','P&L with 1¢ extra slippage/leg','Cash','Conservative equity','Open','Skipped','Missed deadlines'])}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<p>All trading P&L includes entry and exit taker fees using the <a href="{FEE_SOURCE}">published Kalshi schedule</a> and the <a href="{SERIES_URL}">BTC15 series multiplier</a>.
The slippage column is a sensitivity calculation on completed trades. These fills are hypothetical; the spread is paid and displayed liquidity can change.</p>
<p>Missing exits keep the position open and the entry cash debited. The runner retries liquidation; after expiry it accepts only the exchange’s official result.
Unpriced positions count as zero in conservative equity. Late exits and settlement outcomes stay visible and are not presented as timely scalps. At most one open position per strategy.</p>
{''.join(details)}<h2>Recent simulated trades</h2><div class="scroll"><table><thead><tr>{''.join('<th>'+v+'</th>' for v in ['Signal time','Strategy','Side','State','Entry','Exit','Net P&L','Exit / skip reason'])}</tr></thead><tbody>{''.join(recent) or '<tr><td colspan="8">Waiting for fresh eligible calls</td></tr>'}</tbody></table></div>
{downloads}<small>Run {esc(summary['run_id'])} · {esc(summary['measurement'])}</small></body></html>'''


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',type=Path)
    parser.add_argument('--state-dir',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--url',default='http://127.0.0.1:8787')
    parser.add_argument('--model-id',default='6dbc33ae9f3a6f53')
    parser.add_argument('--exit-policy',choices=('60s','tp10','tp10_sl10'),default='60s')
    parser.add_argument('--hours',type=float,default=24)
    parser.add_argument('--report',action='store_true')
    args = parser.parse_args(argv)
    paths = Paths.discover(args.source_root,args.state_dir)
    paths.state.mkdir(parents=True,exist_ok=True)
    output = args.output or paths.source/'data/reports/combo-paper'
    if args.report:
        engine = PaperTest(paths.state,output,args.model_id,exit_policy=args.exit_policy,hours=args.hours)
        print(json.dumps(engine.export()['arms']));return 0
    with collector_slot(paths.state/'combo-paper.lock') as acquired:
        if not acquired:
            print('Combo paper test is already running');return 0
        handler = RotatingFileHandler(paths.state/'combo-paper.log',maxBytes=500000,backupCount=1,encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logging.basicConfig(level=logging.INFO,handlers=[handler])
        engine = PaperTest(paths.state,output,args.model_id,exit_policy=args.exit_policy,hours=args.hours)
        client = WorkspaceClient(args.url,paths.state)
        last_export, last_settlement = 0., 0.
        try:
            ensure_workspace(paths,args.url)
            response=requests.get(SERIES_URL,timeout=5);response.raise_for_status();series=response.json()['series']
            if series.get('fee_type')!='quadratic' or series.get('fee_multiplier')!=PLAN['fee_multiplier']:
                raise ValueError('BTC15 fee model changed; update the fixed simulation plan before new entries')
            client.snapshot()
            LOG.info('Started paper test %s with policy %s',engine.run_id,args.exit_policy)
            print('Combo paper test running: '+str(output/'live.html'),flush=True)
            while True:
                now = time.time()
                try:
                    response = client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    if response.status_code==401:
                        client.snapshot()
                        response = client.session.get(client.url+'/api/paper',timeout=5,allow_redirects=False)
                    response.raise_for_status();quote=response.json()['quote']
                except (requests.RequestException,ValueError,KeyError) as exc:
                    quote={};LOG.warning('Paper quote unavailable: %s',type(exc).__name__)
                now = time.time()
                settlements={}
                if now-last_settlement>=30:
                    for ticker in engine.expired_tickers(now):
                        try:settlements[ticker]=public_market(ticker)
                        except (requests.RequestException,KeyError,ValueError):LOG.warning('Settlement not yet available for %s',ticker)
                    last_settlement=now
                engine.tick(quote,now,settlements)
                if now-last_export>=10:
                    try:result=engine.export(now)
                    except OSError:
                        LOG.exception('Report export unavailable; simulation ledger remains recorded')
                        result=engine.summary(now)
                    last_export=now
                    if result['health']['state'] in ('Completed','Stopped'):
                        LOG.info('Completed paper test: %s',result['arms']);return 0
                time.sleep(1)
        except KeyboardInterrupt:
            engine.export();return 0
        finally:client.close()


if __name__=='__main__':
    raise SystemExit(main())
