"""Offline, fixed-rule 60-second resale screen; source databases are read-only."""
import argparse
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time

from .fees import GOLD, SOURCE, fee_total, sized_order


def read_rows(path, sql, parameters=()):
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=5) as database:
        database.row_factory = sqlite3.Row
        return [dict(row) for row in database.execute(sql, parameters)]


def valid_quote(quote):
    return (0<=quote['received_at']-quote['quote_at']<=5
            and all(quote[side+'_bid'] is not None and quote[side+'_ask'] is not None
                    and 0<quote[side+'_bid']<=quote[side+'_ask']<1 for side in ('yes','no')))


def first_quote(quotes, times, due, deadline):
    for quote in quotes[bisect_left(times, due):]:
        if quote['received_at']>deadline:
            break
        if quote['quote_at']>=due and valid_quote(quote):
            return quote
    return None


def evaluate(signals, books, *, policy, slippage):
    trades, skipped, busy = [], defaultdict(int), defaultdict(float)
    for signal in signals:
        ticker = signal['ticker']
        if signal['confidence']<.8:
            continue
        if signal['observed_at']<busy[ticker]:
            skipped['position_still_open'] += 1
            continue
        quotes = books.get(ticker, [])
        times = [quote['received_at'] for quote in quotes]
        due = signal['observed_at']+5
        deadline = min(signal['cutoff']+60-1e-6, signal['close_time']-76)
        entry = first_quote(quotes, times, due, min(due+10, deadline))
        if entry is None:
            skipped['no_timely_entry_quote'] += 1
            continue
        side = signal['side']
        ask, bid = entry[side+'_ask'], entry[side+'_bid']
        if policy=='value80' and (ask>=.90 or ask-bid>.05+1e-9
                                  or signal['confidence']-ask-.02-slippage<.03-1e-9):
            skipped['entry_filter'] += 1
            continue
        if ask+slippage>=1:
            skipped['entry_price_with_slippage_at_least_one'] += 1
            continue
        quantity, cost = sized_order(ask+slippage, 10, GOLD)
        if not quantity:
            skipped['quantity_zero'] += 1
            continue
        exit_due = entry['received_at']+60
        exit_quote = first_quote(quotes, times, exit_due, min(exit_due+15, signal['close_time']-1e-6))
        trade = dict(ticker=ticker, signal_id=signal['id'], entry_at=entry['received_at'],
                     side=side, confidence=signal['confidence'], quantity=quantity, cost=cost, entry_ask=ask)
        if exit_quote is None:
            trade['state'] = 'missing_exit'
            busy[ticker] = signal['close_time']
        else:
            exit_bid = exit_quote[side+'_bid']
            exit_price = max(0, exit_bid-slippage)
            exit_fee = fee_total(exit_price, quantity, GOLD) if exit_price>0 else quantity*.01
            trade.update(state='closed', exit_at=exit_quote['received_at'], exit_bid=exit_bid,
                         gross=quantity*(exit_bid-ask),
                         fees=fee_total(ask+slippage, quantity, GOLD)+exit_fee,
                         net=quantity*exit_price-exit_fee-cost)
            busy[ticker] = exit_quote['received_at']
        trades.append(trade)
    return trades, dict(skipped)


def summarize(trades):
    closed = [trade for trade in trades if trade['state']=='closed']
    missing = [trade for trade in trades if trade['state']=='missing_exit']
    gross = sum(trade['gross'] for trade in closed)
    net = sum(trade['net'] for trade in closed)
    days = defaultdict(float)
    for trade in closed:
        days[datetime.fromtimestamp(trade['entry_at'], timezone.utc).strftime('%Y-%m-%d')] += trade['net']
    quantity = sum(trade['quantity'] for trade in closed)
    return dict(entries=len(trades), completed=len(closed), missing_exits=len(missing),
                markets=len({trade['ticker'] for trade in trades}),
                wins=sum(trade['net']>0 for trade in closed),
                gross=round(gross, 4), fees=round(sum(trade['fees'] for trade in closed), 4),
                net=round(net, 4), net_per_completed_trade=round(net/len(closed), 4) if closed else None,
                gross_cents_per_contract=round(100*gross/quantity, 4) if quantity else None,
                net_cents_per_contract=round(100*net/quantity, 4) if quantity else None,
                net_if_all_missing_lose_stake=round(net-sum(trade['cost'] for trade in missing), 4),
                net_upper_bound_missing_pay_one=round(net+sum(trade['quantity']-trade['cost'] for trade in missing), 4),
                daily_net={day:round(value, 4) for day,value in sorted(days.items())})


def run(root, output):
    as_of = time.time()
    trial = json.loads((root/'artifacts/uncertainty_trial.json').read_text())
    model_id = trial['baseline_model_id']
    signals = read_rows(root/'data/quote_audit.sqlite3',
                        'SELECT * FROM signals WHERE model_id=? AND observed_at<=? ORDER BY observed_at,id',
                        (model_id, as_of-90))
    if not signals:
        raise ValueError('No current-model audit signals')
    all_quotes = read_rows(root/'data/lead.sqlite3',
                           'SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at,quote_at',
                           (signals[0]['observed_at'], as_of))
    books = defaultdict(list)
    for quote in all_quotes:
        books[quote['ticker']].append(quote)
    markets = list(dict.fromkeys(signal['ticker'] for signal in signals))
    later_markets = set(markets[int(len(markets)*.7):])
    results = {}
    for policy in ('confidence80','value80'):
        for slippage in (0, .01):
            trades, skipped = evaluate(signals, books, policy=policy, slippage=slippage)
            key = policy+('_quoted' if slippage==0 else '_1c_slippage_each_leg')
            results[key] = dict(all=summarize(trades),
                                earlier70=summarize([trade for trade in trades if trade['ticker'] not in later_markets]),
                                later30=summarize([trade for trade in trades if trade['ticker'] in later_markets]),
                                skipped=skipped, trades=trades)
    report = dict(as_of=as_of, model_id=model_id, input_signals=len(signals), input_markets=len(markets),
                  input_quotes=len(all_quotes), later_markets=len(later_markets),
                  fee_source=SOURCE, fee_profile=GOLD,
                  protocol='Fixed two policies, 80% settlement-confidence signals, $10 independent budgets, five-second '
                           'delay from signal observation, next fresh quote within ten seconds and current minute; '
                           'sell at first fresh bid 60-75s after entry. One position at a time per market. '
                           'No missing-exit position is silently replaced. Gold commission order rounding, 1c exchange '
                           'fee per contract per leg; quoted and 1c/leg slippage scenarios. No parameter selection.',
                  limitations=['Historical descriptive screen; dates have been examined before. Later 30% is a '
                               'chronological check, not an untouched prospective test.',
                               'Displayed quotes do not establish depth, actual fills or manual execution speed. '
                               'Missing exits are separate and bounded, not assumed profitable or zero.',
                               'Current minute-model settlement signals only; no new resale predictor was trained.',
                               'Repeated trades within a market are correlated. No portfolio cash or daily-loss constraints.',
                               'Entry history lacks full-book depth. Value80 uses existing 3c net-edge and 5c spread '
                               'gates; confidence80 omits these and the 90c cap.'],
                  results=results)
    output.mkdir(parents=True, exist_ok=True)
    (output/'report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({key:{section:value[section] for section in ('all','later30')} for key,value in results.items()},indent=2))
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=Path('data/reports/resale-60s-2026-12-01'))
    arguments = parser.parse_args()
    run(Path(__file__).resolve().parents[1], arguments.output)
