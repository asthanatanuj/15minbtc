"""Frozen forward study of uncertainty, selected reliability and entry delays."""
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime
from html import escape
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

from .forecast_validation import quote_valid
from .index_queue import IndexQueueReader, predict as queue_predict
from .index_queue_lab import TimingTrialStore, TrialSettings
from .model import model_hash, write_json
from .profitability import read_rows
from .profitability_lab import eligible
from .selection_validation import selection_reliability
from .uncertainty import UncertaintyReader, predict


class ExecutionStudyStore(TimingTrialStore):
    """The old execution engine with explicit, predeclared latency policies.

    Only the new store uses this override. The legacy/v2 engines are untouched.
    A policy's internal model alias lets their fill recheck retain every guard.
    """
    def attempt(self, trial, policy, emitted, quote, now, cfg):
        name, delay_name, horizon = policy.rsplit('_', 2)
        if delay_name not in ('d5', 'd15', 'd30') or horizon != '5' or emitted['model'] != name:
            raise ValueError('Unregistered research execution policy')
        if quote.get('ticker') != emitted['ticker']:
            return False
        if self.db.execute('SELECT 1 FROM trial_entries WHERE trial=? AND policy=? AND ticker=?',
                           (trial, policy, emitted['ticker'])).fetchone():
            return False
        if self.db.execute("SELECT 1 FROM attempts WHERE trial=? AND policy=? AND ticker=? AND state='pending'",
                           (trial, policy, emitted['ticker'])).fetchone():
            return False
        row = {**quote, 'created_at': emitted['created_at'], 'cutoff': emitted['cutoff'], 'close_time': emitted['close_time']}
        if (not 0 <= now-emitted['created_at'] <= 15 or not quote_valid(quote, now, cfg)
                or not 0 <= now-quote['received_at'] <= cfg.max_quote_age_seconds
                or not eligible(row, emitted['p_yes'], 5, cfg)):
            return False
        delay = int(delay_name[1:])
        due = now+delay
        deadline = min(emitted['cutoff']+cfg.entry_grace_seconds, emitted['close_time'])
        state = 'pending' if due < deadline else 'too_late'
        with self.db:
            result = self.db.execute('INSERT OR IGNORE INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (trial, policy, emitted['ticker'], emitted['slot'], emitted['model_id'], now, emitted['cutoff'],
                 emitted['close_time'], emitted['p_yes'], 'yes' if emitted['p_yes'] >= .5 else 'no', due,
                 deadline, state, None if state == 'pending' else f'Insufficient time for {delay}-second latency', None))
        return result.rowcount == 1 and state == 'pending'

    def selection_summary(self, trial, cfg, cutoff=None):
        rows = self.db.execute('''SELECT f.*,o.actual_yes,e.snapshot FROM trial_forecasts f
            JOIN trial_outcomes o ON f.ticker=o.ticker AND f.close_time=o.close_time
            JOIN emitted e ON f.trial=e.trial AND f.model=e.model AND f.ticker=e.ticker AND f.slot=e.slot
            WHERE f.trial=? AND f.close_time<=? ORDER BY f.observed''',
            (trial, float('inf') if cutoff is None else cutoff)).fetchall()
        groups = defaultdict(list)
        for raw in rows:
            r = dict(raw)
            s = json.loads(r.pop('snapshot'))
            r['volatility_surge'] = s['volatility_surge']
            groups[r['model']].append(r)
        return {name: selection_reliability(g, cfg) for name, g in groups.items()}

    def frozen_review(self, registry, now, cfg):
        review = self.fixed_review(registry, now)
        if review['state'] == 'review_frozen' and 'selection_reliability' not in review:
            review['selection_reliability'] = self.selection_summary(registry['trial_id'], cfg, registry['evaluation_end'])
            with self.db:
                self.db.execute('UPDATE trial_reviews SET payload=? WHERE trial=?',
                                (json.dumps(review), registry['trial_id']))
        return review


def latest_uncertainty(path, now):
    try:
        status = json.loads(Path(path).read_text())
        row = status.get('latest', {}).get('uncertainty')
        if row and row['created_at'] <= now < min(row['created_at']+15, row['cutoff']+60, row['close_time']):
            return dict(ticker=row['ticker'], slot=row['slot'], created_at=row['created_at'], cutoff=row['cutoff'],
                        baseline_created_at=row['baseline_created_at'], close_time=row['close_time'],
                        baseline_model_id=row['baseline_model_id'], baseline_p=None,
                        shadow_id=row['model_id'], shadow_p=row['p_yes'])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def render_report(root, status):
    write_json(root/'artifacts/uncertainty/status.json', status)
    p = root/'data/reports/uncertainty/live.html'
    p.parent.mkdir(parents=True, exist_ok=True)
    local = datetime.fromtimestamp(status['updated_at'], ZoneInfo('America/Los_Angeles')).strftime('%b %d %I:%M:%S %p PST')
    parts = ['<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="refresh" content="30">',
        '<title>BTC15 uncertainty and execution study</title><style>body{background:#0b131d;color:#eff5fc;font:16px/1.5 system-ui;max-width:1200px;margin:30px auto;padding:0 20px}a{color:#82c9ff}table{border-collapse:collapse;width:100%;margin:20px 0}th,td{text-align:right;padding:9px;border-bottom:1px solid #344357}th:first-child,td:first-child{text-align:left}pre{white-space:pre-wrap}small{color:#b7c4d3}.note{padding:15px;background:#142130}</style>',
        '<h1>Uncertainty, trade reliability and entry delays</h1>',
        '<p>'+escape(local)+' · '+escape(status.get('input_state', 'starting'))+'</p>',
        '<p class="note"><b>Research only.</b> Every policy has independent hypothetical $10 stakes. '
        'No real orders, account entries or buy alerts. No-trade control earns $0. '
        'The primary is uncertainty / 5-second delay / final five minutes. '
        'All other rows are diagnostic; their P&amp;L must not be added into one account.</p>',
        '<p><a href="../index-queue/live.html">Previous index + queue trial</a> · '
        '<a href="../profitability/live.html">Earlier comparison</a> · '
        '<a href="../uncertainty-2026-11-30/training/report.json">Historical training results</a> · '
        '<a href="../uncertainty-2026-11-30/historical_selection.json">Historical selected-signal reliability</a></p>']
    if status.get('error'):
        parts.append('<p>'+escape(status['error'])+'</p>')
    parts.append('<h2>Issued probabilities</h2><table><tr><th>Model</th><th>YES</th><th>NO</th></tr>')
    for name, r in status.get('latest', {}).items():
        parts.append(f"<tr><td>{escape(name)}</td><td>{r['p_yes']:.1%}</td><td>{1-r['p_yes']:.1%}</td></tr>")
    parts.append('</table><h2>First potential purchase per settled market</h2><p>These signals passed the initial price/value screen. They are not fills. Each row counts distinct markets; repeated ten-second observations do not add independent outcomes.</p><table><tr><th>Model</th><th>Markets</th><th>Mean forecast</th><th>Correct</th><th>Mean conservative cost</th><th>Market probability</th></tr>')
    for name, cells in status.get('selection_reliability', {}).items():
        r = cells.get('entry_candidates')
        if r:
            parts.append(f"<tr><td>{escape(name)}</td><td>{r['markets']}</td><td>{r['mean_forecast']:.1%}</td><td>{r['correct']}/{r['markets']} ({r['accuracy']:.1%})</td><td>{r['mean_assumed_cost']:.1%}</td><td>{r['mean_market_probability']:.1%}</td></tr>")
    parts.append('</table><h2>After-delay simulated entries</h2><table><tr><th>Policy</th><th>Settled</th><th>Open</th><th>Net</th><th>Extra 1c cost</th></tr>')
    for name in [status['trial']['primary_policy'], *status['trial']['diagnostic_policies']]:
        r = status.get('policies', {}).get(name, {})
        parts.append(f"<tr><td>{escape(name)}</td><td>{r.get('settled',0)}</td><td>{r.get('pending_or_open',0)}</td><td>${r.get('hypothetical_net',0):.2f}</td><td>${r.get('net_with_extra_1c_cost_per_contract',0):.2f}</td></tr>")
    parts.append('</table><p>Names d5 / d15 / d30 specify the entry delay in seconds. Fresh later source quotes and current-model rechecks are required. Positions expire at the next minute; a failed attempt may retry later, and only one filled position is allowed per policy and market.</p>')
    for title, key in [('Reliability by entry price, time, disagreement and volatility', 'selection_reliability'),
                       ('All-forecast probability scores and market benchmark', 'quote_paired_validation'),
                       ('Entry rejection reasons', 'attempt_reasons'), ('Fixed review', 'fixed_review')]:
        parts.append('<details><summary>'+escape(title)+'</summary><pre>'+escape(json.dumps(status.get(key, {}), indent=2))+'</pre></details>')
    parts.append('<p>'+escape(status['limitations'])+'</p><p>Model: '+escape(status['trial']['model_id'])+'</p></html>')
    p.write_text(''.join(parts), encoding='utf-8')


class UncertaintyLab(threading.Thread):
    def __init__(self, root, stop, cfg):
        super().__init__(daemon=True, name='btc15-uncertainty-study')
        self.root, self.stop, self.cfg = Path(root), stop, cfg

    def run(self):
        path = self.root/'artifacts/uncertainty_trial.json'
        if not path.exists():
            return
        registry = json.loads(path.read_text())
        model = json.loads((self.root/registry['model_path']).read_text())
        queue = json.loads((self.root/registry['queue_model_path']).read_text())
        if (model_hash(model) != registry['model_id'] or model['created_at'] > registry['created_at']
                or model_hash(queue) != registry['queue_model_id'] or queue['created_at'] > registry['created_at']):
            raise ValueError('Frozen uncertainty study model identity/availability mismatch')
        cfg = TrialSettings(**{**asdict(self.cfg), **registry['entry_settings']})
        store = ExecutionStudyStore(self.root/'data/uncertainty_trials.sqlite3')
        reader = UncertaintyReader(self.root/'data/research.sqlite3')
        queue_reader = IndexQueueReader(self.root/'data/research.sqlite3')
        status = dict(trial=registry, process_id=os.getpid(), automatic_promotion=False, latest={},
                      limitations='Public RH depth, achieved fills and order-review costs are unknown. '
                      'Independent fixed stakes have no account cash/daily-loss caps. Historical training reuses dates. '
                      'Reliability cells can overlap and are descriptive; repeated dashboard checks are not independent tests.')
        last_slot, last_report = None, 0
        try:
            while not self.stop.is_set():
                now = time.time()
                current = {}
                try:
                    raw = read_rows(self.root/'data/paper.sqlite3', 'SELECT details FROM minute_forecasts WHERE cutoff='
                                    +str(int(now)//60*60)+' ORDER BY cutoff DESC LIMIT 1')
                    f = json.loads(raw[0]['details']) if raw else None
                    if now < registry['evaluation_start']:
                        status['input_state'] = 'Waiting for first full contract at '+datetime.fromtimestamp(
                            registry['evaluation_start'], ZoneInfo('America/Los_Angeles')).strftime('%I:%M %p PST')
                    elif now >= registry['evaluation_end']:
                        status['input_state'] = 'Fixed collection window ended; awaiting/reviewing settlements'
                    elif (f and f['model_id'] == registry['baseline_model_id']
                            and f['close_time']-900 >= registry['evaluation_start']
                            and f['forecast_created_at'] <= now < f['close_time'] <= registry['evaluation_end']):
                        s = reader.snapshot(f, now)
                        q = queue_reader.snapshot(f, now)
                        s['index_queue_inputs'] = q
                        ps = dict(baseline=f['p_yes'], gaussian_index=s['hour_gaussian_p'],
                                  index_queue=queue_predict(queue, q), uncertainty=predict(model, s))
                        ids = dict(baseline=f['model_id'], gaussian_index=registry['gaussian_model_id'],
                                   index_queue=registry['queue_model_id'], uncertainty=model['model_id'])
                        created = time.time()
                        current = {(name+'_d'+str(delay), f['ticker']):dict(p_yes=p, created_at=created,
                                   cutoff=f['forecast_cutoff'], model_id=ids[name])
                                   for name, p in ps.items() for delay in registry['latencies']}
                        slot = int(created//10)*10
                        if slot != last_slot:
                            for name, p in ps.items():
                                store.emit(registry['trial_id'], name, ids[name], f, s, p, created)
                            live = store.db.execute('SELECT * FROM emitted WHERE trial=? AND slot=? AND ticker=?',
                                                    (registry['trial_id'], slot, f['ticker'])).fetchall()
                            status.update(updated_at=created, latest={r['model']:{k:r[k] for k in r.keys()
                                          if k != 'snapshot'} for r in live})
                            write_json(self.root/'artifacts/uncertainty/status.json', status)
                            last_slot = slot
                        status['input_state'] = 'Collecting matched index/volatility forecasts and later quotes'
                        status.pop('error', None)
                    else:
                        status['input_state'] = 'Waiting for current frozen minute context'
                    recent = read_rows(self.root/'data/lead.sqlite3', 'SELECT * FROM quotes WHERE received_at>='+str(now-40))
                    quotes = defaultdict(list)
                    for q in recent:
                        quotes[q['ticker']].append(q)
                    emitted = store.db.execute('SELECT * FROM emitted WHERE trial=? AND created_at>=? ORDER BY created_at',
                                               (registry['trial_id'], now-15)).fetchall()
                    for r in emitted:
                        r = dict(r)
                        choices = [q for q in quotes.get(r['ticker'], []) if quote_valid(q, now, cfg)
                                   and r['created_at'] <= q['quote_at'] and 0 <= now-q['received_at'] <= cfg.max_quote_age_seconds]
                        if not choices:
                            continue
                        q = min(choices, key=lambda q: q['received_at'])
                        store.forecast(registry['trial_id'], r['model'], r['model_id'], {**r, **q}, r['p_yes'], now)
                        for delay in registry['latencies']:
                            store.attempt(registry['trial_id'], r['model']+'_d'+str(delay)+'_5', r, q, now, cfg)
                    store.process(registry['trial_id'], quotes, current, time.time(), cfg)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                    status.update(input_state='Waiting for valid current inputs', error=type(exc).__name__+': '+str(exc)[:160])
                if time.time()-last_report >= 10:
                    try:
                        now = time.time()
                        first_open = store.db.execute("SELECT MIN(entry_at) FROM trial_entries WHERE state='open'").fetchone()[0]
                        all_quotes = defaultdict(list)
                        if first_open:
                            for q in read_rows(self.root/'data/lead.sqlite3', 'SELECT * FROM quotes WHERE received_at>='+str(first_open)):
                                all_quotes[q['ticker']].append(q)
                        store.settle(read_rows(self.root/'data/feedback.sqlite3', 'SELECT * FROM outcomes'), all_quotes, now, cfg)
                        review = store.frozen_review(registry, now, cfg)
                        policies = store.summary(registry['trial_id'], registry['primary_policy'])
                        for name, policy in policies.items():
                            policy['descriptive_screen_passed'] = policy['eligible_for_manual_review']
                            policy['eligible_for_manual_review'] = (name == registry['primary_policy'] and
                                review['state'] == 'review_frozen' and review['eligible_for_manual_review'])
                        latest = store.db.execute('SELECT * FROM emitted WHERE trial=? AND created_at>=? ORDER BY created_at',
                                                  (registry['trial_id'], now-15)).fetchall()
                        reasons = Counter((r[0], r[1], r[2]) for r in store.db.execute(
                            'SELECT policy,state,reason FROM attempts WHERE trial=?', (registry['trial_id'],)))
                        status.update(updated_at=now, latest={r['model']:{k:r[k] for k in r.keys() if k != 'snapshot'} for r in latest},
                                      issued_validation=store.issued_summary(registry['trial_id']),
                                      quote_paired_validation=store.prediction_summary(registry['trial_id']),
                                      selection_reliability=store.selection_summary(registry['trial_id'], cfg),
                                      policies=policies, fixed_review=review,
                                      development_review_due=now >= registry['development_review_at'],
                                      attempt_reasons=[dict(policy=p, state=s, reason=r, count=n) for (p, s, r), n in sorted(reasons.items())])
                        render_report(self.root, status)
                        last_report = now
                    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                        import logging
                        logging.exception('Uncertainty study report skipped a poll')
                self.stop.wait(1)
        finally:
            reader.close()
            queue_reader.close()
            store.db.close()
