"""Fit a frozen settlement pricing model and replay it on subsequent paper books."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import numpy as np
from scipy.special import expit
from threadpoolctl import threadpool_limits

from btc15.crossvenue import CROSS_NAMES
from btc15.data import market_window
from btc15.features import FEATURE_NAMES
from btc15.model import write_json
from btc15.strike_minute import NAMES as STRIKE_FEATURES
from .candle_backtest import admission, readonly, write_csv
from .combo_paper import UNITS, fee, units
from .combo_settlement import entry_quote, quantity_for_budget, settlement_matches
from .settlement_pricing import (INDEX, PARENT, PENALTY, PRIOR, SCHEMA, TERMS, book_mid,
                                 content_id, design, fit_output, load, market_weights, predict)


ARCHIVE_SPLIT = 1796803200  # December 9, 00:00 Pacific
TEST_START = 1797501600    # December 17, 02:00 Pacific, after the prior audit
TEST_END = 1797538500      # Last market closed by 12:15 Pacific
AS_OF = 1797538800         # Ledger receipts through 12:20 Pacific
RUN = '20261217-loss-audit-v1'
ACCOUNTS = ('combo-settlement', 'combo-shadow', 'candle-paper', 'trend-paper')
ARCHIVES = ('profitability_trials', 'uncertainty_trials', 'index_queue_trials')
SOURCE_MODEL = '6dbc33ae9f3a6f53'
LATEST_RUN = '20261217-through-1215-v1'
BS = [INDEX[n] for n in CROSS_NAMES]
PLAN = dict(parent=PARENT, archive_validation_split=ARCHIVE_SPLIT, test_first_open=TEST_START,
            test_last_close=TEST_END, as_of=AS_OF, penalty=PENALTY, prior=PRIOR.tolist(),
            decision='Existing three-filter side; one funded position per ticker; hold to settlement',
            pricing='Primary and matched parent must cover the ask +1c and fees at intent and at fill',
            execution='First recorded original runner attempt, fresh full-size ask, $10 including fees, 85c cap',
            control='Also score parent using only its historical fill-time admission on common input coverage',
            stress='Add 0c/1c/2c to the fill ask, keep decision-time predictions fixed; observed depth proxy',
            uncertainty='Paired circular block bootstrap of four consecutive eligible markets, including untraded markets',
            selection='One output-layer specification. No tuning on Dec 17 evaluation outcomes.')


def archive_rows(root, parent):
    """Pair the first fresh book per minute with the original, already issued 164-value forecast snapshot."""
    first = parent['deployment']['calibration_last_settlement']
    official = {}
    with closing(readonly(root/'data/history.sqlite3')) as db:
        for row in db.execute('SELECT raw FROM markets WHERE close_time BETWEEN ? AND ?', (first, TEST_START)):
            market = json.loads(row['raw'])
            try:
                _, close, strike = market_window(market)
            except (KeyError, ValueError, TypeError):
                continue
            if market.get('status') in ('settled', 'finalized') and not market.get('is_provisional') and market.get('result') in ('yes', 'no'):
                stamp = market.get('settlement_ts')
                published = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp() if stamp else close
                official[market['ticker']] = (close, strike, int(market['result'] == 'yes'), published)
    snapshots = {}
    with closing(readonly(root/'data/paper.sqlite3')) as db:
        for row in db.execute('SELECT ticker,cutoff,details FROM minute_forecasts WHERE cutoff>? AND cutoff<?',
                              (first, TEST_START)):
            s = json.loads(row['details'])
            key = (row['ticker'], row['cutoff'])
            identity = official.get(key[0])
            if (not identity or s.get('ticker') != key[0] or s.get('forecast_cutoff') != key[1]
                    or s.get('close_time') != identity[0] or s.get('target') != identity[1]
                    or s.get('feature_schema') != parent['schema'] or not s.get('forecast_created_at')):
                continue
            x = np.asarray(s.get('feature_snapshot'), dtype=float)
            if (x.shape == (len(FEATURE_NAMES),) and np.isfinite(x).all() and np.any(x[BS] != 0)
                    and x[-1] * 60 == identity[0] - key[1]):
                snapshots[key] = (s['forecast_created_at'], x)
    found, counts = {}, Counter()
    for archive in ARCHIVES:
        with closing(readonly(root/'data'/f'{archive}.sqlite3')) as db:
            for r in db.execute('''SELECT f.*,o.confirmed_at,o.actual_yes,o.close_time AS outcome_close
                FROM trial_forecasts f JOIN trial_outcomes o USING(ticker)
                WHERE f.model='baseline' AND f.cutoff>? AND f.observed<? AND f.observed<f.close_time
                AND f.observed-f.cutoff>=0 AND f.observed-f.cutoff<60
                AND f.quote_at BETWEEN f.cutoff AND f.observed AND f.observed-f.quote_at<=2.5
                AND f.received_at BETWEEN f.quote_at AND f.observed''', (first, TEST_START)):
                counts['quote_rows'] += 1
                key = (r['ticker'], r['cutoff'])
                if key not in snapshots:
                    counts['no_matching_original_feature_snapshot'] += 1
                    continue
                created, x = snapshots[key]
                close, _, y, published = official[key[0]]
                label_at = max(published, r['confirmed_at'])
                mid = book_mid(r)
                if (not key[1] <= created <= r['observed'] or r['source_created'] > r['observed']
                        or int(r['actual_yes']) != y or r['outcome_close'] != close or r['close_time'] != close
                        or not close <= label_at < TEST_START or mid is None):
                    counts['invalid_book_label_or_timing'] += 1
                    continue
                if key not in found or r['observed'] < found[key]['intent_at']:
                    found[key] = dict(ticker=key[0], at=created, intent_at=r['observed'], close_time=close,
                                      actual_yes=y, label_at=label_at, x=x, mid=mid, source=archive)
    rows = sorted(found.values(), key=lambda r: r['intent_at'])
    counts['unique_minutes'] = len(rows)
    counts['unique_markets'] = len({r['ticker'] for r in rows})
    return rows, dict(counts)


def official_receipts(root, state, start, end, as_of):
    found = {}

    def put(ticker, close, strike, y, receipt):
        identity = (close, strike, y)
        if ticker in found:
            if found[ticker][:3] != identity:
                raise ValueError(f'Conflicting settlement for {ticker}')
            receipt = min(receipt, found[ticker][3])
        if close <= receipt <= as_of:
            found[ticker] = (*identity, receipt)

    # The previous frozen review also verified official results for tickers
    # never bought by any account. Its file's freeze time bounds receipt.
    old = root/'data/reports/trend-settlement/backtest'
    frozen_at = json.loads((old/'report.json').read_text())['plan']['frozen_at']
    if start < frozen_at <= as_of:
        for row in json.loads((old/'frozen-replay-inputs.json').read_text())['cases']:
            if row['close_time'] - 900 >= start and row['close_time'] <= end:
                put(row['ticker'], row['close_time'], row['strike'], row['actual_yes'], frozen_at)
    for name in ACCOUNTS:
        with closing(readonly(state/f'{name}.sqlite3')) as db:
            for r in db.execute('''SELECT ticker,strike,close_time,settlement_at,settlement_json FROM trades
                WHERE close_time-900>=? AND close_time<=? AND settlement_at<=? AND settlement_json IS NOT NULL''',
                                (start, end, as_of)):
                m = json.loads(r['settlement_json'])
                if not m.get('is_provisional') and settlement_matches(m, r):
                    put(r['ticker'], r['close_time'], r['strike'], int(m['result'] == 'yes'), r['settlement_at'])
            if name == 'trend-paper':
                for r in db.execute('SELECT * FROM forecast_outcomes WHERE observed_at BETWEEN ? AND ?', (start, as_of)):
                    m = json.loads(r['settlement_json'])
                    _, close, strike = market_window(m)
                    identity = dict(ticker=r['ticker'], close_time=close, strike=strike)
                    if (close-900 >= start and close <= end and not m.get('is_provisional')
                            and settlement_matches(m, identity) and int(m['result']=='yes') == r['actual_yes']):
                        put(r['ticker'], close, strike, r['actual_yes'], r['observed_at'])
    return found


def attempted_rows(root, state, start, end, as_of):
    labels = official_receipts(root, state, start, end, as_of)
    with closing(readonly(state/'strike-minute-feedback.sqlite3')) as db:
        snapshots = {(r['ticker'], r['created_at']): r for r in db.execute(
            'SELECT ticker,created_at,side,strike,spot,feature_json FROM calls WHERE model_id=? AND created_at BETWEEN ? AND ?',
            (SOURCE_MODEL, start, end))}
    rows, excluded, markets = [], Counter(), set()
    with closing(readonly(state/'combo-settlement.sqlite3')) as db:
        db.execute('BEGIN')
        for raw in db.execute('''SELECT t.*,s.snapshot_json FROM trades t JOIN signals s USING(run_id,source_id)
                WHERE t.close_time-900>=? AND t.close_time<=? AND t.created_at<=?
                ORDER BY t.created_at,t.source_id''', (start, end, as_of)):
            r = dict(raw)
            markets.add(r['ticker'])
            if r['attempted_at'] is None or r['attempted_at'] > as_of:
                excluded['no_recorded_attempt'] += 1
                continue
            sn = json.loads(r['snapshot_json'])
            q = sn.get('market', {})
            model_call = sn.get('model_call', {})
            f = snapshots.get((r['ticker'], r['created_at']))
            if (not f or f['side'] != r['side'] or f['strike'] != r['strike']
                    or model_call.get('model_id') != SOURCE_MODEL or model_call.get('created_at') != r['created_at']):
                excluded['feature_identity'] += 1
                continue
            v = json.loads(f['feature_json'])
            if len(v) != len(STRIKE_FEATURES) or v[STRIKE_FEATURES.index('secondary_available')] != 1:
                excluded['no_verified_secondary_feed'] += 1
                continue
            x = np.array(v[:len(FEATURE_NAMES)], dtype=float)
            at = r['intent_at']
            mid = book_mid(q)
            if (q.get('ticker') != r['ticker'] or q.get('strike') != r['strike'] or q.get('close_time') != r['close_time']
                    or q.get('quote_source') not in ('kalshi_rest', 'kalshi_ws') or mid is None
                    or not isinstance(q.get('quote_at'), (float,int)) or not 0 <= at-q['quote_at'] <= 2.5
                    or not r['created_at'] <= r['observed_at'] <= at < r['close_time']
                    or not q['quote_at'] <= r['observed_at'] or not np.isfinite(x).all()
                    or x[-1]*60 != r['close_time'] - (int(r['created_at'])//60)*60):
                excluded['invalid_pre_intent_book_or_clock'] += 1
                continue
            if (r['attempted_at'] < r['entry_due_at'] or r['attempted_at']-r['created_at'] > 10
                    or r['attempted_at'] < at + 1):
                excluded['invalid_execution_clock'] += 1
                continue
            official = labels.get(r['ticker'])
            if official and (official[0] != r['close_time'] or official[1] != r['strike']):
                raise ValueError('Official result does not match the source contract')
            rows.append(dict(ticker=r['ticker'], source_id=r['source_id'], at=r['created_at'], intent_at=at,
                             cutoff_book=q, mid=mid, x=x, strike=r['strike'], close_time=r['close_time'],
                             side=r['side'], spot=f['spot'], quote=json.loads(r['entry_quote_json'] or '{}'),
                             attempted_at=r['attempted_at'], actual_yes=official[2] if official else None,
                             label_at=official[3] if official else None, source='combo-settlement'))
    return rows, dict(markets_seen=len(markets), common_markets=len({r['ticker'] for r in rows}),
                      common_rows=len(rows), missing_outcome_rows=sum(r['actual_yes'] is None for r in rows),
                      excluded=dict(excluded))


def columns(rows):
    return (np.stack([r['x'] for r in rows]), np.array([r['mid'] for r in rows]),
            np.array([(r['close_time']-r['intent_at'])/60 for r in rows]))


def cover(rows):
    return dict(rows=len(rows), markets=len({r['ticker'] for r in rows}),
                first_decision=min(r['intent_at'] for r in rows), last_decision=max(r['intent_at'] for r in rows),
                last_settlement=max(r['label_at'] for r in rows))


def metrics(rows, series):
    y = np.array([r['actual_yes'] for r in rows])
    w = market_weights([r['ticker'] for r in rows])
    out = {}
    for name, prob in series.items():
        p = np.clip(prob, 1e-10, 1-1e-10)
        out[name] = dict(brier=float(np.average((p-y)**2, weights=w)),
                         log_loss=float(np.average(-y*np.log(p)-(1-y)*np.log1p(-p), weights=w)),
                         accuracy=float(np.average((p >= .5) == y, weights=w)))
    return out


def publish_model(artifact, model):
    artifact.parent.mkdir(parents=True, exist_ok=True)
    # Publish a complete file once, even if two processes finish simultaneously.
    with NamedTemporaryFile(mode='w', dir=artifact.parent, encoding='utf-8', delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(model, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.link(temp, artifact)
    finally:
        temp.unlink(missing_ok=True)


def train(root, state, artifact, reports, *, include_latest=False):
    if artifact.exists():
        raise FileExistsError(f'Frozen artifact already exists: {artifact}')
    parent = json.loads((root/f'artifacts/previous/{PARENT}/minute_model.json').read_text())
    if parent['model_id'] != PARENT or parent['feature_names'] != list(FEATURE_NAMES):
        raise ValueError('Unexpected parent or feature order')
    archive, archive_counts = archive_rows(root, parent)
    cutoff = AS_OF if include_latest else TEST_START
    recent_end = TEST_END if include_latest else TEST_START
    recent, recent_counts = attempted_rows(root, state, 0, recent_end, cutoff)
    recent = [r for r in recent if r['actual_yes'] is not None and r['label_at'] < cutoff]
    if set(r['ticker'] for r in archive) & set(r['ticker'] for r in recent):
        raise ValueError('Archive overlaps the more recent quote sample')
    rows = archive + recent
    base, anchor, terms = design(parent, *columns(rows))
    ys = np.array([r['actual_yes'] for r in rows])
    groups = np.array([r['ticker'] for r in rows])
    early = np.array([r['source'] in ARCHIVES and r['label_at'] < ARCHIVE_SPLIT for r in rows])
    later = np.array([r['source'] in ARCHIVES and r['close_time']-900 >= ARCHIVE_SPLIT for r in rows])
    archive_coef = fit_output(anchor[early], terms[early], ys[early], groups[early])
    validation_rows = [r for r, ok in zip(rows, later) if ok]
    validation = metrics(validation_rows, dict(parent=base[later], market=np.array([r['mid'] for r in validation_rows]),
                         retrained=expit(anchor[later] + terms[later] @ archive_coef)))
    if any(r['label_at'] >= cutoff or r['intent_at'] >= r['close_time'] or r['label_at'] < r['close_time'] for r in rows):
        raise ValueError('Training crosses the evaluation boundary')
    coef = fit_output(anchor, terms, ys, groups)
    fingerprint = hashlib.sha256()
    for r in rows:
        fingerprint.update(json.dumps([r[k] for k in ('ticker','intent_at','close_time','label_at','mid','actual_yes')]).encode())
        fingerprint.update(np.asarray(r['x'], dtype='<f8').tobytes())
    plan = PLAN
    if include_latest:
        reversal = json.loads((root/'data/reports/settlement-guard/forward-plan.json').read_text())
        plan = dict(training_as_of=cutoff, training_last_close=recent_end, parent=PARENT, penalty=PENALTY,
                    prior=PRIOR.tolist(), basis_bps=reversal['basis_bps'], source='Original combo attempt times',
                    budget_and_execution=PLAN['execution'], pricing=PLAN['pricing'],
                    forward='Only markets opening strictly after this refit freezes, latest common quote cutoff',
                    arms=['called side, hold', 'choose either side before seeing execution, hold'],
                    exits='Matched counterfactual on the independent-side fills: adverse buffered cross and 3m return; '
                          'fresh full-size net bid exceeds both parent and updated hold estimates at a later saved call',
                    stress=PLAN['stress']+'; for matched exits also reduce bids by the same cents',
                    strategy_selected_on='All settled December 17 training data; prospective scoring only')
    model = dict(schema=SCHEMA, parent=parent, terms=list(TERMS), coefficients=coef.tolist(), plan=plan,
                 training=cover(rows), input_sha256=fingerprint.hexdigest(), frozen_at=time.time())
    model['id'] = content_id(model)
    publish_model(artifact,model)
    saved = load(artifact)
    _, restored = predict(saved, *columns(recent))
    np.testing.assert_allclose(restored, expit(anchor[-len(recent):] + terms[-len(recent):] @ coef), rtol=1e-12)
    report = dict(model_id=model['id'], parent=PARENT, plan=plan, frozen_at=model['frozen_at'],
                  training=cover(rows), archive=cover(archive), recent=cover(recent), archive_coverage=archive_counts,
                  recent_coverage=recent_counts, validation=validation, validation_coverage=cover(validation_rows),
                  archive_fit=cover([r for r, ok in zip(rows, early) if ok]), coefficients=dict(zip(TERMS, coef.tolist())),
                  training_sha256=model['input_sha256'])
    write_json(reports/'training.json', report)
    return report


def execute(row, probability, cents, require_prebook):
    side = 'yes' if row['side'] == 'UP' else 'no'
    if require_prebook and not admission(units(row['cutoff_book'][side+'_ask']), row['side'], probability):
        return None, 'insufficient_edge_at_decision'
    quote = dict(row['quote'])
    ask = quote.get(side+'_ask')
    if isinstance(ask, (int, float)):
        # Keep the forecast and its input book fixed while stressing execution.
        quote[side+'_ask'] = round(ask+cents/100, 4)
    fill, reason = entry_quote(quote, row, row['attempted_at'])
    if reason:
        return None, reason
    if not admission(fill['price'], row['side'], probability):
        return None, 'insufficient_edge_at_fill'
    return fill, None


def simulate(rows, forecasts, cents, require_prebook):
    cash = 300*UNITS
    filled, pending = set(), []
    decisions, reasons = [], Counter()
    markets = list(dict.fromkeys(r['ticker'] for r in sorted(rows, key=lambda r: (r['close_time'],r['ticker']))))
    per_market = dict.fromkeys(markets, 0.)
    for row, p in sorted(zip(rows, forecasts), key=lambda pair: (pair[0]['attempted_at'], pair[0]['source_id'])):
        now = row['attempted_at']
        cash += sum(value for stamp, value in pending if stamp <= now)
        pending = [(stamp, value) for stamp, value in pending if stamp > now]
        qty = price = cost = fees = 0
        pnl = won = None
        if row['ticker'] in filled:
            reason = 'market_entry_limit'
        elif row.get('decision_abstained'):
            reason = 'neither_side_has_after_fee_edge'
        else:
            fill, reason = execute(row, p, cents, require_prebook)
            if fill:
                qty, price = fill['quantity'], fill['price']
                fees = fee(price, qty)
                cost = qty*price + fees
                if not 0 < cost <= 10*UNITS:
                    raise ValueError('Invalid position size')
                if cash < cost:
                    reason = 'insufficient_virtual_cash'
                    qty = price = cost = fees = 0
                else:
                    cash -= cost
                    filled.add(row['ticker'])
                    if row['actual_yes'] is not None:
                        won = bool(row['actual_yes']) == (row['side']=='UP')
                        payout = qty*UNITS if won else 0
                        pnl = (payout-cost)/UNITS
                        pending.append((row['label_at'], payout))
                    per_market[row['ticker']] = pnl
        reasons[reason or 'filled'] += 1
        decisions.append(dict(ticker=row['ticker'], call=row['source_id'], side=row['side'],
                              signal_at=row['at'], decision_at=row['intent_at'], book_at=row['cutoff_book']['quote_at'],
                              attempt_at=now, execution_quote_at=row['quote'].get('updated_at'),
                              mid=row['mid'], p_yes=float(p), reason=reason or 'filled', quantity=qty,
                              price=price/UNITS if qty else None, fee=fees/UNITS, cost=cost/UNITS,
                              actual_yes=row['actual_yes'], label_at=row['label_at'], won=won, pnl=pnl))
    fills = [r for r in decisions if r['quantity']]
    closed = [r for r in fills if r['pnl'] is not None]
    net = sum(r['pnl'] for r in closed)
    all_cost = sum(r['cost'] for r in fills)
    closed_cost = sum(r['cost'] for r in closed)
    curve = np.cumsum([0.] + [v if v is not None else 0. for v in per_market.values()])
    result = dict(markets=len(markets), entries=len(fills), settled=len(closed), pending=len(fills)-len(closed),
                  wins=sum(r['won'] for r in closed), losses=sum(not r['won'] for r in closed),
                  net=round(net, 4), cost=round(all_cost, 4), fees=round(sum(r['fee'] for r in fills), 4),
                  pending_cost=round(all_cost-closed_cost, 4), roi=net/closed_cost if closed_cost else None,
                  max_drawdown=round(float(np.max(np.maximum.accumulate(curve)-curve)), 4),
                  cash=round(300+net-(all_cost-closed_cost), 4), decisions=dict(reasons))
    return result, decisions, per_market


def paired_difference(new, old):
    if list(new) != list(old):
        raise ValueError('Unmatched market sequence')
    keys = [k for k in new if new[k] is not None and old[k] is not None]
    v = np.asarray([new[k]-old[k] for k in keys])
    if not len(v):
        return dict(comparable_markets=0)
    rng = np.random.default_rng(20261217)
    starts = rng.integers(0, len(v), size=(5000, (len(v)+3)//4))
    ix = ((starts[:,:,None]+np.arange(4)) % len(v)).reshape(5000,-1)[:,:len(v)]
    lo, hi = np.quantile(v[ix].mean(axis=1), [.025,.975])
    return dict(comparable_markets=len(keys), difference_dollars=round(float(v.sum()), 4),
                mean_dollars_per_market=float(v.mean()), interval_95_per_market=[float(lo),float(hi)])


def evaluate(root, state, artifact, reports):
    model = load(artifact)
    if model['plan'] != PLAN or model['training']['last_settlement'] >= TEST_START:
        raise ValueError('Frozen model or test boundaries differ from the registered experiment')
    rows, coverage = attempted_rows(root, state, TEST_START, TEST_END, AS_OF)
    if not rows:
        raise ValueError('No later paper books found')
    parent, updated = predict(model, *columns(rows))
    labeled = np.array([r['actual_yes'] is not None for r in rows])
    known = [r for r in rows if r['actual_yes'] is not None]
    quality = metrics(known, dict(parent=parent[labeled], retrained=updated[labeled],
                                  market=np.array([r['mid'] for r in known]))) if known else {}
    scenarios, all_decisions = {}, []
    for cents in (0, 1, 2):
        pnl, arms = {}, {}
        for name, p, two_checks in [('parent_original',parent,False), ('parent_matched',parent,True),
                                    ('retrained',updated,True)]:
            arms[name], decisions, pnl[name] = simulate(rows, p, cents, two_checks)
            all_decisions.extend(dict(strategy=name, stress_cents=cents, **d) for d in decisions)
        arms['paired_vs_matched_parent'] = paired_difference(pnl['retrained'], pnl['parent_matched'])
        arms['paired_vs_cash'] = paired_difference(pnl['retrained'], dict.fromkeys(pnl['retrained'],0.))
        scenarios[str(cents)] = arms
    report = dict(model_id=model['id'], frozen_at=model['frozen_at'], plan=PLAN, coverage=coverage,
                  window=cover(known) if known else None, forecast_quality=quality, scenarios=scenarios)
    write_csv(reports/'holdout-decisions.csv', all_decisions)
    write_json(reports/'holdout.json', report)
    return report


def side_at_intent(book, p_yes):
    """Choose once, using only the pre-intent book. The next quote can veto the fill."""
    candidates = []
    for side, ask, p in [('UP',book['yes_ask'],p_yes),('DOWN',book['no_ask'],1-p_yes)]:
        price = units(ask)
        if price <= 0 or not admission(price, side, p_yes):
            continue
        stressed = price + 100
        qty = quantity_for_budget(stressed)
        cost = qty*stressed + fee(stressed,qty)
        candidates.append((p*qty*UNITS/cost-1,side))
    return max(candidates)[1] if candidates else None


def forward_exits(rows, decisions, parent, updated, cents, basis):
    from .settlement_guard_replay import exit_comparison

    closed = [d for d in decisions if d['quantity'] and d['pnl'] is not None]
    sides = {d['ticker']:d['side'] for d in closed}
    observations, estimates = [], {}
    for r, p1, p2 in zip(rows, parent, updated):
        held = sides.get(r['ticker'])
        if held is None:
            continue
        info = dict(spot=r['spot'], returns_bps={'3m': float(r['x'][INDEX['return_3_bps']])})
        observations.append(dict(r,trend_inputs=info))
        # The conservative hold estimate is the higher of the two probabilities
        # for the held side. exit_comparison takes a YES probability.
        estimates[r['source_id']] = max(p1,p2) if held=='UP' else min(p1,p2)
    fills = [dict(source_id=d['call'], pnl=d['pnl'],cost=d['cost']) for d in closed]
    return exit_comparison(observations,fills,None,basis,cents,predictions=estimates)


def forward(root, state, artifact, reports, as_of=None):
    model = load(artifact)
    if 'forward' not in model['plan'] or model['training']['last_settlement'] >= model['frozen_at']:
        raise ValueError('Expected the full-data prospective refit')
    now = time.time()
    as_of = now if as_of is None else as_of
    if not model['frozen_at'] <= as_of <= now:
        raise ValueError('Forward scoring must follow registration and cannot use future receipts')
    start, end = model['frozen_at'], int(as_of//900)*900
    rows, coverage = attempted_rows(root, state, start, end, as_of)
    summary = dict(model=model['id'], registered_at=start, as_of=as_of, through_close=end,
                   first_eligible_open=(int(start//900)+1)*900, coverage=coverage, scenarios={})
    all_decisions, checks = [], []
    if rows:
        if any(r['close_time']-900 <= start for r in rows):
            raise ValueError('Forward sample overlaps model registration')
        parent, updated = predict(model,*columns(rows))
        independent = []
        for r,p in zip(rows,updated):
            side = side_at_intent(r['cutoff_book'],p)
            independent.append(dict(r,side=side or r['side'],decision_abstained=side is None))
        for cents in (0,1,2):
            a, called, _ = simulate(rows,updated,cents,True)
            b, chosen, _ = simulate(independent,updated,cents,True)
            exits, audit = forward_exits(independent,chosen,parent,updated,cents,model['plan']['basis_bps'])
            summary['scenarios'][str(cents)] = dict(called_side=a,either_side=b,either_side_exit=exits)
            for arm, decisions in [('called_side',called),('either_side',chosen)]:
                all_decisions.extend(dict(strategy=arm,stress_cents=cents,**d) for d in decisions)
            checks.extend(dict(stress_cents=cents,**d) for d in audit)
    write_csv(reports/'forward-decisions.csv',all_decisions)
    write_csv(reports/'forward-exit-checks.csv',checks)
    write_json(reports/'forward.json',summary)
    return summary


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('fit','evaluate','refit','forward'))
    cli.add_argument('--source-root', type=Path, required=True)
    cli.add_argument('--state', type=Path, default=Path('data/unified'))
    args = cli.parse_args()
    run = LATEST_RUN if args.action in ('refit','forward') else RUN
    out = args.source_root/'data/reports/settlement-pricing'/run
    path = args.source_root/'artifacts/settlement_pricing'/run/'model.json'
    with threadpool_limits(limits=2):
        if args.action in ('fit','refit'):
            result = train(args.source_root,args.state,path,out,include_latest=args.action=='refit')
        else:
            result = (evaluate if args.action=='evaluate' else forward)(args.source_root,args.state,path,out)
    print(json.dumps(result, indent=2, allow_nan=False))
