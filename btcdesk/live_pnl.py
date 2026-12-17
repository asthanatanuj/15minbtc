"""Read-only P&L and accuracy aggregator across running bots, studies, and models."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
import math
import sqlite3
import time

from .live_models import _loads, readonly

UNITS = 10_000
MAX_CURVE_POINTS = 64

BOT_SPECS = {
    'combo_settlement': ('Combo settlement', 'Live bots',
        '3-filter combo · $10 budget · <=85c · hold to settlement'),
    'combo_shadow:control': ('Shadow · 3-filter control', 'Shadow comparison',
        'Matched three-filter control · $10 budget · <=85c'),
    'combo_shadow:max_two': ('Shadow · max 2 / market', 'Shadow comparison',
        'Maximum two filled entries per market across both directions'),
    'combo_shadow:lean_agreement': ('Shadow · chart lean agrees', 'Shadow comparison',
        'First-observed chart lean must agree with model direction'),
    'candle_paper:one_entry': ('Candle study · one entry', 'Model studies',
        'First passing call per market · $10 budget · <=85c'),
    'candle_paper:settlement': ('Candle study · settlement', 'Model studies',
        'Settlement model price check (+1c stressed edge required)'),
    'candle_paper:candles': ('Candle study · + candles', 'Model studies',
        'Settlement + completed candle shape (+1c stressed edge)'),
    'trend_paper:control': ('Trend study · prior control', 'Model studies',
        'Matched prior settlement model on 61-minute candle history'),
    'trend_paper:trend': ('Trend study · rebuilt trend', 'Model studies',
        'Rebuilt trend model (raw & calibrated stressed edge)'),
}


def _parse_ts(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _downsample(points, limit=MAX_CURVE_POINTS):
    if len(points) <= limit:
        return points
    last = len(points) - 1
    indices = sorted({0, last, *(int(round(i * last / (limit - 1))) for i in range(limit))})
    return [points[i] for i in indices]


def _drawdown_and_curve(events, started_at):
    """Build settled cumulative P&L batches and max drawdown."""
    batches = defaultdict(int)
    for ts, group_key, pnl_units in events:
        batches[(ts, group_key)] += pnl_units
    cum = high = drawdown = 0
    points = []
    if started_at is not None and math.isfinite(started_at):
        points.append([round(float(started_at), 2), 0.0])
    for (ts, _), pnl in sorted(batches.items()):
        cum += pnl
        high = max(high, cum)
        drawdown = max(drawdown, high - cum)
        points.append([round(float(ts), 2), round(cum / UNITS, 4)])
    return drawdown / UNITS, _downsample(points)


def _fresh_quote(quote, now):
    if not quote or quote.get('stale', True):
        return False
    at = quote.get('updated_at')
    close = quote.get('close_time')
    return (isinstance(at, (int, float)) and -2 <= now - at <= 5
            and (close is None or now < float(close)))


def _live_mark_units(side_label, qty, total_cost_units, ticker, quote, quote_fresh):
    if not quote_fresh or not ticker or quote.get('ticker') != ticker or qty <= 0:
        return total_cost_units / UNITS, False
    side_key = 'yes' if str(side_label).upper() in ('UP', 'YES') else 'no'
    bid = quote.get(side_key + '_bid')
    if isinstance(bid, (int, float)) and not isinstance(bid, bool) and 0 <= bid <= 1:
        return qty * float(bid), True
    return total_cost_units / UNITS, False


def _settlement_variant_key(source_name, plan):
    if source_name == 'combo-settlement.sqlite3':
        return 'combo_settlement'
    if plan.get('study_variant'):
        return f"combo_shadow:{plan['study_variant']}"
    if isinstance(plan.get('candle_experiment'), dict):
        return f"candle_paper:{plan['candle_experiment'].get('arm', 'arm')}"
    if isinstance(plan.get('trend_experiment'), dict):
        return f"trend_paper:{plan['trend_experiment'].get('arm', 'arm')}"
    return source_name.removesuffix('.sqlite3')


def _summarize_group(bots):
    initial = sum(b['initial_cash'] for b in bots)
    cash = sum(b['cash'] for b in bots)
    open_cost = sum(b['open_cost'] for b in bots)
    marked_open = sum(b['marked_open_value'] for b in bots)
    realized = sum(b['realized_pnl'] for b in bots)
    unrealized = sum(b['unrealized_pnl'] for b in bots)
    fees = sum(b['fees'] for b in bots)
    wagered = sum(b['total_entry_cost'] for b in bots)
    entries = sum(b['entries'] for b in bots)
    settled = sum(b['settled'] for b in bots)
    wins = sum(b['wins'] for b in bots)
    losses = sum(b['losses'] for b in bots)
    opened = sum(b['open'] for b in bots)
    return dict(
        bot_count=len(bots),
        initial_cash=round(initial, 4),
        cash=round(cash, 4),
        open_cost=round(open_cost, 4),
        marked_open_value=round(marked_open, 4),
        estimated_equity=round(cash + marked_open, 4),
        equity_floor=round(cash, 4),
        realized_pnl=round(realized, 4),
        unrealized_pnl=round(unrealized, 4),
        net_pnl=round(realized + unrealized, 4),
        fees=round(fees, 4),
        total_entry_cost=round(wagered, 4),
        roi_on_wagered=(realized / wagered) if wagered > 0 else None,
        entries=entries,
        settled=settled,
        wins=wins,
        losses=losses,
        win_rate=(wins / settled) if settled > 0 else None,
        open=opened,
    )


class LivePnlReader:
    """Summarize live virtual bot accounts and signal accuracy from read-only DBs."""

    def __init__(self, paths):
        self.source, self.state = paths.source, paths.state

    def _query(self, database, fn):
        path = self.state / database
        if not path.is_file():
            return None
        try:
            with closing(readonly(path)) as db:
                return fn(db)
        except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
            return None

    def _settlement_bots(self, database, quote, quote_fresh, now):
        def read(db):
            runs = [dict(r) for r in db.execute('SELECT * FROM runs ORDER BY started_at DESC, rowid DESC')]
            health_rows = {r['run_id']: dict(r) for r in db.execute('SELECT * FROM health')}
            seen_keys = set()
            items = []
            for run in runs:
                plan = _loads(run.get('plan_json'))
                bot_id = _settlement_variant_key(database, plan)
                if bot_id in seen_keys:
                    continue
                seen_keys.add(bot_id)
                trades = [dict(r) for r in db.execute(
                    'SELECT * FROM trades WHERE run_id=? ORDER BY id', (run['id'],))]
                label, group, default_rule = BOT_SPECS.get(
                    bot_id, (bot_id.replace('_', ' '), 'Paper bots', plan.get('extra_rule', '')))
                health = health_rows.get(run['id']) or {}
                checked_at = health.get('checked_at')
                status = health.get('state') or 'Unknown'
                active = (isinstance(checked_at, (int, float))
                          and now - checked_at <= 90
                          and status not in ('Stopped', 'Completed'))
                entered = [t for t in trades if t.get('entry_at') is not None]
                settled = [t for t in entered if t.get('state') == 'settled']
                opened = [t for t in entered if t.get('state') == 'open']
                skipped = sum(t.get('state') == 'skipped' for t in trades)
                wins = sum((t.get('payout_units') or 0) > 0 for t in settled)
                losses = len(settled) - wins
                realized_units = sum(t.get('pnl_units') or 0 for t in settled)
                fees_units = sum(t.get('entry_fee_units') or 0 for t in entered)
                payouts_units = sum(t.get('payout_units') or 0 for t in settled)
                wagered_units = sum(t.get('total_cost_units') or 0 for t in entered)
                open_cost_units = sum(t.get('total_cost_units') or 0 for t in opened)
                cash = int(run['cash_units']) / UNITS
                initial_cash = float(plan.get('initial_cash_dollars') or 300)
                marked_open_value = 0.0
                marked_live = 0
                for t in opened:
                    val, live = _live_mark_units(
                        t.get('side'), int(t.get('quantity') or 0),
                        int(t.get('total_cost_units') or 0),
                        t.get('ticker'), quote, quote_fresh)
                    marked_open_value += val
                    if live:
                        marked_live += 1
                events = [(t.get('settlement_at') or t.get('close_time') or t.get('created_at') or 0,
                           t.get('ticker') or '', int(t.get('pnl_units') or 0)) for t in settled]
                max_dd, curve = _drawdown_and_curve(events, run.get('started_at'))
                open_cost = open_cost_units / UNITS
                unrealized = marked_open_value - open_cost
                wagered = wagered_units / UNITS
                realized = realized_units / UNITS
                clean_id = bot_id.replace(':', '_')
                recent = [
                    dict(bot_id=clean_id, bot_label=label, ticker=t.get('ticker'), side=t.get('side'),
                         action='BUY', qty=t.get('quantity'),
                         price=(t['entry_price_units'] / UNITS) if t.get('entry_price_units') is not None else None,
                         fee=(t['entry_fee_units'] / UNITS) if t.get('entry_fee_units') is not None else None,
                         state=t.get('state'), result=t.get('settlement_result'),
                         pnl=(t['pnl_units'] / UNITS) if t.get('pnl_units') is not None else None,
                         at=t.get('settlement_at') or t.get('entry_at') or t.get('created_at'))
                    for t in entered[-10:][::-1]
                ]
                items.append(dict(
                    id=clean_id, label=label, group=group,
                    rule=plan.get('extra_rule') or default_rule, source=database,
                    run_id=run['id'], status=status, active=active,
                    started_at=run.get('started_at'), checked_at=checked_at,
                    initial_cash=round(initial_cash, 4), cash=round(cash, 4),
                    open_cost=round(open_cost, 4), marked_open_value=round(marked_open_value, 4),
                    marked_live=marked_live, estimated_equity=round(cash + marked_open_value, 4),
                    equity_floor=round(cash, 4), realized_pnl=round(realized, 4),
                    unrealized_pnl=round(unrealized, 4), net_pnl=round(realized + unrealized, 4),
                    fees=round(fees_units / UNITS, 4), payouts=round(payouts_units / UNITS, 4),
                    total_entry_cost=round(wagered, 4),
                    roi_on_wagered=(realized / wagered) if wagered > 0 else None,
                    entries=len(entered), settled=len(settled), wins=wins, losses=losses,
                    win_rate=(wins / len(settled)) if settled else None, open=len(opened),
                    skipped=skipped, markets=len({t.get('ticker') for t in entered if t.get('ticker')}),
                    max_drawdown=round(max_dd, 4), pnl_curve=curve, recent_trades=recent,
                ))
            return items

        return self._query(database, read) or []

    def _combo_paper_bots(self, now):
        def read(db):
            run = db.execute('SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1').fetchone()
            if not run:
                return []
            run = dict(run)
            plan = _loads(run.get('plan_json'))
            accounts = {r['arm']: int(r['cash_units']) for r in db.execute(
                'SELECT arm, cash_units FROM accounts WHERE run_id=?', (run['id'],))}
            health_row = db.execute('SELECT * FROM health WHERE run_id=?', (run['id'],)).fetchone()
            health = dict(health_row) if health_row else {}
            status = health.get('state') or 'Completed'
            checked_at = health.get('checked_at')
            active = (isinstance(checked_at, (int, float))
                      and now - checked_at <= 90
                      and status not in ('Stopped', 'Completed'))
            trades = [dict(r) for r in db.execute('SELECT * FROM trades WHERE run_id=? ORDER BY id', (run['id'],))]
            initial_cash = float(plan.get('initial_cash_dollars') or 300)
            policy = plan.get('exit_policy', '60s')
            items = []
            for arm, label in (('combo', '60s scalp · 3-filter combo'), ('model', '60s scalp · model alone')):
                if arm not in accounts:
                    continue
                rows = [t for t in trades if t.get('arm') == arm]
                entered = [t for t in rows if t.get('entry_at') is not None]
                complete = [t for t in rows if t.get('state') in ('closed', 'settled')]
                opened = [t for t in rows if t.get('state') == 'open']
                wins = sum((t.get('pnl_units') or 0) > 0 for t in complete)
                losses = sum((t.get('pnl_units') or 0) < 0 for t in complete)
                realized_units = sum(t.get('pnl_units') or 0 for t in complete)
                fees_units = sum((t.get('entry_fee_units') or 0) + (t.get('exit_fee_units') or 0) for t in entered)
                wagered_units = sum((t.get('entry_price_units') or 0) + (t.get('entry_fee_units') or 0) for t in entered)
                open_cost_units = sum((t.get('entry_price_units') or 0) + (t.get('entry_fee_units') or 0) for t in opened)
                events = [(t.get('exit_at') or t.get('created_at') or 0, t.get('id'), int(t.get('pnl_units') or 0))
                          for t in complete]
                max_dd, curve = _drawdown_and_curve(events, run.get('started_at'))
                cash = accounts[arm] / UNITS
                open_cost = open_cost_units / UNITS
                realized = realized_units / UNITS
                wagered = wagered_units / UNITS
                recent = [
                    dict(bot_id=f'combo_paper_{arm}', bot_label=label, ticker=t.get('ticker'), side=t.get('side'),
                         action='BUY/EXIT', qty=1,
                         price=(t['entry_price_units'] / UNITS) if t.get('entry_price_units') is not None else None,
                         fee=((t.get('entry_fee_units') or 0) + (t.get('exit_fee_units') or 0)) / UNITS,
                         state=t.get('state'), result=t.get('exit_reason') or t.get('reason'),
                         pnl=(t['pnl_units'] / UNITS) if t.get('pnl_units') is not None else None,
                         at=t.get('exit_at') or t.get('entry_at') or t.get('created_at'))
                    for t in entered[-10:][::-1]
                ]
                items.append(dict(
                    id=f'combo_paper_{arm}', label=label, group='Completed runs',
                    rule=f'1 contract/signal · {policy} timed exit · ask/bid with fees',
                    source='combo-paper.sqlite3', run_id=run['id'], status=status, active=active,
                    started_at=run.get('started_at'), checked_at=checked_at,
                    initial_cash=round(initial_cash, 4), cash=round(cash, 4),
                    open_cost=round(open_cost, 4), marked_open_value=round(open_cost, 4),
                    marked_live=0, estimated_equity=round(cash + open_cost, 4),
                    equity_floor=round(cash, 4), realized_pnl=round(realized, 4),
                    unrealized_pnl=0.0, net_pnl=round(realized, 4),
                    fees=round(fees_units / UNITS, 4), payouts=0.0,
                    total_entry_cost=round(wagered, 4),
                    roi_on_wagered=(realized / wagered) if wagered > 0 else None,
                    entries=len(entered), settled=len(complete), wins=wins, losses=losses,
                    win_rate=(wins / len(complete)) if complete else None, open=len(opened),
                    skipped=sum(t.get('state') == 'skipped' for t in rows),
                    markets=len({t.get('ticker') for t in entered if t.get('ticker')}),
                    max_drawdown=round(max_dd, 4), pnl_curve=curve, recent_trades=recent,
                ))
            return items

        return self._query('combo-paper.sqlite3', read) or []

    def _manual_bot(self, portfolio, demo, now):
        account = portfolio.get('account') or {}
        positions = portfolio.get('open_positions') or []
        db_name = 'demo-paper.sqlite3' if demo else 'paper.sqlite3'

        def read_orders(db):
            return [dict(r) for r in db.execute(
                'SELECT id, action, ticker, side, qty, price_units, gross_units, fee_units, '
                'realized_pnl_units, created_at FROM manual_orders ORDER BY id')]

        orders = self._query(db_name, read_orders) or []
        started_at = _parse_ts(orders[0]['created_at']) if orders else None
        fees_units = sum(int(o.get('fee_units') or 0) for o in orders)
        buy_gross = sum(int(o.get('gross_units') or 0) + int(o.get('fee_units') or 0)
                        for o in orders if o.get('action') == 'buy')
        events = []
        for o in orders:
            if o.get('realized_pnl_units') is not None:
                ts = _parse_ts(o.get('created_at')) or now
                events.append((ts, o['id'], int(o['realized_pnl_units'])))
        max_dd, curve = _drawdown_and_curve(events, started_at)
        closed_count = int(account.get('closed_count') or 0)
        wins = int(account.get('wins') or 0)
        losses = int(account.get('losses') or 0)
        open_cost = sum(float(p.get('cost') or 0) + float(p.get('entry_fees') or 0) for p in positions)
        marked_open = float(account.get('open_market_value') or 0)
        realized = float(account.get('realized_pnl') or 0)
        unrealized = float(account.get('unrealized_pnl') or 0)
        wagered = buy_gross / UNITS
        recent = [
            dict(bot_id='manual', bot_label='Manual paper portfolio', ticker=o.get('ticker'),
                 side=str(o.get('side', '')).upper(), action=str(o.get('action', '')).upper(),
                 qty=o.get('qty'), price=(o['price_units'] / UNITS),
                 fee=(o['fee_units'] / UNITS),
                 state='closed' if o.get('realized_pnl_units') is not None else 'open',
                 result=o.get('action'),
                 pnl=(o['realized_pnl_units'] / UNITS) if o.get('realized_pnl_units') is not None else None,
                 at=_parse_ts(o.get('created_at')))
            for o in orders[-10:][::-1]
        ]
        return dict(
            id='manual', label='Manual paper portfolio', group='Manual account',
            rule='Interactive workspace orders · live bids & settlements',
            source=db_name, run_id='manual', status='Ready' if not demo else 'Demo',
            active=False, started_at=started_at, checked_at=_parse_ts(account.get('updated_at')),
            initial_cash=round(float(account.get('total_deposited') or account.get('initial_budget') or 300), 4),
            cash=round(float(account.get('cash') or 0), 4),
            open_cost=round(open_cost, 4),
            marked_open_value=round(marked_open, 4),
            marked_live=sum(1 for p in positions if p.get('live_bid') is not None),
            estimated_equity=round(float(account.get('equity') or 0), 4),
            equity_floor=round(float(account.get('cash') or 0), 4),
            realized_pnl=round(realized, 4),
            unrealized_pnl=round(unrealized, 4),
            net_pnl=round(float(account.get('net_pnl') if account.get('net_pnl') is not None else realized + unrealized), 4),
            fees=round(fees_units / UNITS, 4), payouts=0.0,
            total_entry_cost=round(wagered, 4),
            roi_on_wagered=(realized / wagered) if wagered > 0 else None,
            entries=sum(1 for o in orders if o.get('action') == 'buy'),
            settled=closed_count, wins=wins, losses=losses,
            win_rate=(wins / closed_count) if closed_count > 0 else None,
            open=len(positions), skipped=0,
            markets=len({o.get('ticker') for o in orders if o.get('ticker')}),
            max_drawdown=round(max_dd, 4), pnl_curve=curve, recent_trades=recent,
        )

    def _model_accuracy(self, now):
        items = []

        def read_strike(db):
            rows = [dict(r) for r in db.execute('SELECT state, success, ticker, created_at FROM calls')]
            scored = [r for r in rows if r.get('state') == 'scored' and r.get('success') in (0, 1)]
            correct = sum(int(r['success']) for r in scored)
            latest = max((r['created_at'] for r in rows if r.get('created_at')), default=None)
            return dict(
                id='strike60', label='60-second strike model', horizon='+60s spot vs strike',
                source='strike-minute-feedback.sqlite3',
                status='Live' if latest and now - latest <= 180 else 'Idle',
                calls=len(rows), scored=len(scored), correct=correct, incorrect=len(scored) - correct,
                accuracy=(correct / len(scored)) if scored else None, baseline_rate=None,
                pending=sum(r.get('state') == 'pending' for r in rows),
                unobserved=sum(r.get('state') == 'unobserved' for r in rows),
                markets=len({r['ticker'] for r in rows if r.get('ticker')}),
                updated_at=latest,
            )

        strike = self._query('strike-minute-feedback.sqlite3', read_strike)
        if strike:
            items.append(strike)

        def read_bucko(db):
            health_row = db.execute('SELECT checked_at, state FROM health WHERE id=1').fetchone()
            checked_at = health_row['checked_at'] if health_row else None
            health_state = health_row['state'] if health_row else 'Idle'
            rows = [dict(r) for r in db.execute(
                'SELECT ticker, created_at, context_ok, bucko_ok, state, success, current_side_success '
                'FROM cases ORDER BY created_at')]
            cohorts = [
                ('bucko_model', 'Bucko tracker · all calls', rows),
                ('bucko_context', 'Bucko tracker · + chart context', [r for r in rows if r.get('context_ok')]),
                ('bucko_setup', 'Bucko tracker · confirmed setup', [r for r in rows if r.get('bucko_ok')]),
            ]
            out = []
            for key, label, subset in cohorts:
                scored = [r for r in subset if r.get('state') == 'scored' and r.get('success') in (0, 1)]
                correct = sum(int(r['success']) for r in scored)
                base_vals = [int(r['current_side_success']) for r in scored if r.get('current_side_success') in (0, 1)]
                out.append(dict(
                    id=key, label=label, horizon='+60s spot vs strike',
                    source='bucko-tracker.sqlite3', status=health_state,
                    calls=len(subset), scored=len(scored), correct=correct, incorrect=len(scored) - correct,
                    accuracy=(correct / len(scored)) if scored else None,
                    baseline_rate=(sum(base_vals) / len(base_vals)) if base_vals else None,
                    pending=sum(r.get('state') == 'pending' for r in subset),
                    unobserved=sum(r.get('state') == 'unobserved' for r in subset),
                    markets=len({r['ticker'] for r in subset if r.get('ticker')}),
                    updated_at=checked_at,
                ))
            return out

        items.extend(self._query('bucko-tracker.sqlite3', read_bucko) or [])

        def read_trend_forecasts(db):
            outcomes = {r['ticker']: int(r['actual_yes']) for r in db.execute(
                'SELECT ticker, actual_yes FROM forecast_outcomes WHERE actual_yes IN (0, 1)')}
            if not outcomes:
                return []
            rows = [dict(r) for r in db.execute('SELECT payload_json FROM frozen_cases ORDER BY source_id')]
            variants = {
                'trend_15m_control': ('Trend study · prior control (15m)', lambda s: s.get('control_yes')),
                'trend_15m_raw': ('Trend study · rebuilt raw (15m)', lambda s: (s.get('estimates') or {}).get('raw_yes')),
                'trend_15m_cal': ('Trend study · calibrated (15m)', lambda s: (s.get('estimates') or {}).get('calibrated_yes')),
            }
            stats = {k: dict(scored=0, correct=0, tickers=set(), latest=None) for k in variants}
            for r in rows:
                payload = _loads(r.get('payload_json'))
                ticker = payload.get('ticker')
                if ticker not in outcomes:
                    continue
                study = _loads(payload.get('snapshot_json')).get('trend_study') or {}
                if study.get('error'):
                    continue
                actual = outcomes[ticker]
                at = study.get('captured_at') or payload.get('created_at')
                for k, (_, extractor) in variants.items():
                    p = extractor(study)
                    if isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p) and 0 <= p <= 1:
                        stats[k]['scored'] += 1
                        stats[k]['correct'] += int((p >= 0.5) == bool(actual))
                        stats[k]['tickers'].add(ticker)
                        if at:
                            stats[k]['latest'] = max(stats[k]['latest'] or at, at)
            return [
                dict(
                    id=k, label=variants[k][0], horizon='15m official settlement',
                    source='trend-paper.sqlite3', status='Recording',
                    calls=s['scored'], scored=s['scored'], correct=s['correct'],
                    incorrect=s['scored'] - s['correct'],
                    accuracy=(s['correct'] / s['scored']) if s['scored'] else None,
                    baseline_rate=None, pending=0, unobserved=0,
                    markets=len(s['tickers']), updated_at=s['latest'],
                )
                for k, s in stats.items() if s['scored'] > 0
            ]

        items.extend(self._query('trend-paper.sqlite3', read_trend_forecasts) or [])

        def read_combo_signals(db):
            rows = [dict(r) for r in db.execute(
                'SELECT chart_ok, combo_ok, outcome_state, success, ticker, created_at FROM signals')]
            if not rows:
                return []
            out = []
            for key, label, col in (
                ('combo_paper_sig_combo', 'Scalp study · 3-filter signal', 'combo_ok'),
                ('combo_paper_sig_model', 'Scalp study · model signal', 'chart_ok'),
            ):
                subset = [r for r in rows if r.get(col)]
                scored = [r for r in subset if r.get('outcome_state') == 'scored' and r.get('success') in (0, 1)]
                correct = sum(int(r['success']) for r in scored)
                latest = max((r['created_at'] for r in subset if r.get('created_at')), default=None)
                out.append(dict(
                    id=key, label=label, horizon='+60s spot vs strike',
                    source='combo-paper.sqlite3', status='Completed',
                    calls=len(subset), scored=len(scored), correct=correct, incorrect=len(scored) - correct,
                    accuracy=(correct / len(scored)) if scored else None, baseline_rate=None,
                    pending=sum(r.get('outcome_state') == 'pending' for r in subset),
                    unobserved=sum(r.get('outcome_state') == 'unobserved' for r in subset),
                    markets=len({r['ticker'] for r in subset if r.get('ticker')}),
                    updated_at=latest,
                ))
            return out

        items.extend(self._query('combo-paper.sqlite3', read_combo_signals) or [])
        return items

    def demo(self, now):
        bots = [
            dict(
                id='combo_settlement', label='Combo settlement', group='Live bots',
                rule='3-filter combo · $10 budget · <=85c · hold to settlement',
                source='demo', run_id='demo-1', status='Paper trading', active=True,
                started_at=now - 7200, checked_at=now - 4, initial_cash=300.0, cash=298.4,
                open_cost=19.2, marked_open_value=21.1, marked_live=2, estimated_equity=319.5,
                equity_floor=298.4, realized_pnl=17.6, unrealized_pnl=1.9, net_pnl=19.5,
                fees=4.2, payouts=142.0, total_entry_cost=124.4, roi_on_wagered=17.6 / 124.4,
                entries=16, settled=14, wins=10, losses=4, win_rate=10 / 14, open=2,
                skipped=6, markets=8, max_drawdown=9.8,
                pnl_curve=[[round(now - 7200 + i * 900, 2), round(v, 2)]
                           for i, v in enumerate([0, -4.1, 2.3, 6.8, 4.9, 11.4, 15.2, 13.8, 17.6])],
                recent_trades=[
                    dict(bot_id='combo_settlement', bot_label='Combo settlement', ticker='DEMO-BTC15-1',
                         side='UP', action='BUY', qty=14, price=.68, fee=.21, state='settled',
                         result='yes', pnl=4.27, at=now - 180),
                    dict(bot_id='combo_settlement', bot_label='Combo settlement', ticker='DEMO-BTC15-2',
                         side='DOWN', action='BUY', qty=15, price=.64, fee=.22, state='open',
                         result=None, pnl=None, at=now - 35),
                ],
            ),
            dict(
                id='trend_paper_trend', label='Trend study · rebuilt trend', group='Model studies',
                rule='Rebuilt trend model (raw & calibrated stressed edge)',
                source='demo', run_id='demo-2', status='Paper trading', active=True,
                started_at=now - 7200, checked_at=now - 5, initial_cash=300.0, cash=291.6,
                open_cost=0.0, marked_open_value=0.0, marked_live=0, estimated_equity=291.6,
                equity_floor=291.6, realized_pnl=-8.4, unrealized_pnl=0.0, net_pnl=-8.4,
                fees=1.8, payouts=38.0, total_entry_cost=46.4, roi_on_wagered=-8.4 / 46.4,
                entries=5, settled=5, wins=3, losses=2, win_rate=0.6, open=0,
                skipped=11, markets=5, max_drawdown=12.3,
                pnl_curve=[[round(now - 7200 + i * 1440, 2), round(v, 2)]
                           for i, v in enumerate([0, 3.1, -6.4, -12.3, -9.8, -8.4])],
                recent_trades=[
                    dict(bot_id='trend_paper_trend', bot_label='Trend study · rebuilt trend',
                         ticker='DEMO-BTC15-0', side='UP', action='BUY', qty=12, price=.72,
                         fee=.17, state='settled', result='no', pnl=-8.81, at=now - 420),
                ],
            ),
        ]
        models = [
            dict(id='strike60', label='60-second strike model', horizon='+60s spot vs strike',
                 source='demo', status='Live', calls=120, scored=118, correct=101, incorrect=17,
                 accuracy=101 / 118, baseline_rate=None, pending=1, unobserved=1, markets=24, updated_at=now - 5),
            dict(id='bucko_setup', label='Bucko tracker · confirmed setup', horizon='+60s spot vs strike',
                 source='demo', status='Recording', calls=34, scored=33, correct=29, incorrect=4,
                 accuracy=29 / 33, baseline_rate=.58, pending=1, unobserved=0, markets=16, updated_at=now - 6),
        ]
        recent = sorted((t for b in bots for t in b['recent_trades']), key=lambda t: t['at'] or 0, reverse=True)
        active_bots = [b for b in bots if b['active']]
        return dict(
            server_ts=now, demo=True,
            summary=dict(active=_summarize_group(active_bots), all=_summarize_group(bots)),
            bots=bots, models=models, recent_trades=recent,
        )

    def snapshot(self, quote, portfolio, *, demo=False, now=None):
        now = time.time() if now is None else now
        if demo:
            return self.demo(now)
        quote = quote or {}
        portfolio = portfolio or {}
        quote_fresh = _fresh_quote(quote, now)
        bots = []
        for database in ('combo-settlement.sqlite3', 'combo-shadow.sqlite3',
                         'candle-paper.sqlite3', 'trend-paper.sqlite3'):
            bots.extend(self._settlement_bots(database, quote, quote_fresh, now))
        bots.extend(self._combo_paper_bots(now))
        bots.append(self._manual_bot(portfolio, demo, now))
        active_bots = [b for b in bots if b['active']]
        recent = []
        for b in bots:
            recent.extend(b.get('recent_trades') or [])
        recent.sort(key=lambda t: t.get('at') or 0, reverse=True)
        return dict(
            server_ts=now, demo=False,
            summary=dict(active=_summarize_group(active_bots), all=_summarize_group(bots)),
            bots=bots, models=self._model_accuracy(now), recent_trades=recent[:60],
        )
