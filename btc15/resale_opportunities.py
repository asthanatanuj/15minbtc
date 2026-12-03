"""Read-only execution audit and model-free minute-by-minute resale census."""
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from .fees import GOLD, SOURCE, sized_order
from .resale_check import first_quote, read_rows, valid_quote
from .resale_train import exit_fee


WINNER_RUN = 'artifacts/resale_enrichment_runs/20261202T041559218214Z'


def round_trip(ask, bid, *, slippage=.01):
    """Independent $10 order; spread is already in ask/bid, never charged twice."""
    if not 0 < ask + slippage < 1 or not 0 <= bid <= 1:
        raise ValueError('Invalid executable price')
    quantity, cost = sized_order(ask + slippage, 10, GOLD)
    sale = max(0, bid - slippage)
    proceeds = quantity * sale - exit_fee(sale, quantity)
    # RH rejects a sale whose net proceeds are <=0. Do not simulate paying
    # extra money to liquidate. Zero recovery is a bound, not an actual fill.
    economical = proceeds > 1e-10
    net = max(0, proceeds) - cost
    return dict(quantity=quantity, cost=cost, net=round(net, 8),
                exit_economical=economical,net_proceeds=max(0,proceeds),
                net_per_contract=net / quantity if quantity else None)


def audit_winner(root):
    saved = json.loads((root/WINNER_RUN/'complete_quote_test.json').read_text())
    trades = [t for result in saved['results'].values() for t in result['trades']]
    trade = max(trades, key=lambda row: row['net'])
    quotes = read_rows(root/'data/lead.sqlite3',
                      'SELECT * FROM quotes WHERE ticker=? ORDER BY received_at,quote_at', (trade['ticker'],))
    signal = read_rows(root/'data/quote_audit.sqlite3', 'SELECT * FROM signals WHERE id=?', (trade['signal_id'],))[0]
    entry = next(q for q in quotes if q['received_at'] == trade['entry_at'])
    exit_quote = next(q for q in quotes if q['received_at'] == trade['exit_at'])
    side = trade['side']
    checks = dict(entry_fresh=valid_quote(entry), exit_fresh=valid_quote(exit_quote),
                  forecast_known_before_decision=signal['predicted_at'] <= signal['observed_at'],
                  entry_delayed_at_least_5s=entry['quote_at'] >= signal['observed_at']+5,
                  entry_received_within_15s=entry['received_at'] <= signal['observed_at']+15,
                  entry_in_same_decision_minute=signal['cutoff'] <= entry['received_at'] < signal['cutoff']+60,
                  exit_after_60s=exit_quote['quote_at'] >= entry['received_at']+60,
                  exit_within_75s=exit_quote['received_at'] <= entry['received_at']+75,
                  before_close=exit_quote['received_at'] < signal['close_time'],
                  prices_reproduce=(entry[side+'_ask'] == trade['entry_ask'] and
                                    exit_quote[side+'_bid'] == trade['exit_bid']))
    replica = round_trip(trade['entry_ask'], trade['exit_bid'])
    checks['quantity_and_net_reproduce'] = (replica['quantity'] == trade['quantity'] and
                                           abs(replica['net']-trade['net']) < 1e-8)
    history = [dict(q, seconds_from_entry=round(q['received_at']-trade['entry_at'], 3))
               for q in quotes if trade['entry_at']-16 <= q['received_at'] <= trade['exit_at']+16]
    forecasts = read_rows(root/'data/paper.sqlite3',
                         'SELECT details FROM minute_forecasts WHERE ticker=? AND cutoff=?',
                         (trade['ticker'], signal['cutoff']))
    target = json.loads(forecasts[0]['details']).get('target') if forecasts else None
    index = read_rows(root/'data/research.sqlite3',
                      'SELECT event_at,available_at,payload FROM samples WHERE source="brti" '
                      'AND event_at>=? AND event_at<=? AND available_at<=? ORDER BY event_at',
                      (trade['entry_at']-5, trade['exit_at']+5, trade['exit_at']+10))
    index = [dict(event_at=q['event_at'],available_at=q['available_at'],
                  value=json.loads(q['payload'])['value']) for q in index]
    def index_at(at):
        known=[q for q in index if q['event_at']<=at and q['available_at']<=at]
        return known[-1] if known else None
    return dict(trade=trade, checks=checks, reproduced=replica, target=target,
                index_known_at_entry=index_at(trade['entry_at']),index_known_at_exit=index_at(trade['exit_at']),
                entry_utc=datetime.fromtimestamp(trade['entry_at'],timezone.utc).isoformat(),
                exit_utc=datetime.fromtimestamp(trade['exit_at'],timezone.utc).isoformat(),
                quote_history=history, index_history=index,
                verdict='Recorded quote movement and simulation arithmetic reproduce; full-size execution is unverified.',
                execution_proven=False,
                missing_evidence=['No contract order-book sizes or depth at either leg.',
                                  'No actual orders, fills, queue positions, or execution acknowledgments.',
                                  'No retained raw response/contract tick grid or individual venue timestamps '
                                  'in this quote table; identity relies on the verified collector.',
                                  'One-cent slippage is an assumption, not proof 219 contracts could fill.'])


def minute_pairs(quotes, close_time, *, as_of):
    """Every observed contract-minute, independent of model confidence/features."""
    quotes = sorted((q for q in quotes if q['received_at'] <= as_of), key=lambda q: q['received_at'])
    times = [q['received_at'] for q in quotes]
    anchors = {}
    for quote in quotes:
        if valid_quote(quote):
            minute = int(quote['received_at']//60)*60
            anchors.setdefault(minute, quote)
    counts, pairs = Counter(), []
    for minute, anchor in sorted(anchors.items()):
        counts['observed_minutes'] += 1
        decision = anchor['received_at']
        if close_time-decision <= 81 or decision+90 > as_of:
            counts['too_late_or_not_mature'] += 1
            continue
        counts['eligible_minutes'] += 1
        due = decision+5
        entry = first_quote(quotes,times,due,min(due+10,minute+60-1e-6,close_time-76))
        if entry is None:
            counts['missing_entry_minutes'] += 1
            continue
        due = entry['received_at']+60
        exit_quote = first_quote(quotes,times,due,min(due+15,close_time-1e-6))
        if exit_quote is None:
            counts['missing_exit_minutes'] += 1
            continue
        counts['complete_minutes'] += 1
        for side in ('yes','no'):
            pairs.append(dict(ticker=entry['ticker'],side=side,minute=minute,decision_at=decision,
                              entry_at=entry['received_at'],exit_at=exit_quote['received_at'],
                              seconds_left=close_time-entry['received_at'],
                              entry_ask=entry[side+'_ask'],entry_bid=entry[side+'_bid'],
                              exit_bid=exit_quote[side+'_bid']))
    return pairs, counts


def price_bucket(price):
    return '<10c' if price<.10 else '10-30c' if price<.30 else '30-70c' if price<.70 else '70-90c' if price<.90 else '>=90c'


def time_bucket(seconds):
    return '<=3min' if seconds<=180 else '3-5min' if seconds<=300 else '>5min'


def describe(rows):
    if not rows:
        return dict(outcomes=0,contracts=0)
    moves = sorted(r['exit_bid']-r['entry_ask'] for r in rows)
    by_market = defaultdict(list)
    for row in rows:
        by_market[row['ticker']].append(row['stress']['net'])
    economical = [r for r in rows if r['stress']['exit_economical']]
    return dict(outcomes=len(rows),contracts=len(by_market),
                mean_bid_minus_ask_cents=100*sum(moves)/len(moves),
                median_bid_minus_ask_cents=100*(moves[(len(moves)-1)//2]+moves[len(moves)//2])/2,
                mean_spread_cents=100*sum(r['entry_ask']-r['entry_bid'] for r in rows)/len(rows),
                quoted_positive_fraction=sum(r['quoted']['net']>1e-8 for r in rows)/len(rows),
                stress_positive_fraction=sum(r['stress']['net']>1e-8 for r in rows)/len(rows),
                stress_2c_margin_fraction=sum(r['stress']['net_per_contract']>=.02-1e-10 for r in rows)/len(rows),
                stress_uneconomical_exit_outcomes=sum(not r['stress']['exit_economical'] for r in rows),
                stress_economical_exit_outcomes=len(economical),
                mean_stress_net_on_economical_exits_only=(sum(r['stress']['net'] for r in economical)/len(economical)
                                                         if economical else None),
                mean_quoted_net_dollars=sum(r['quoted']['net'] for r in rows)/len(rows),
                mean_stress_net_dollars=sum(r['stress']['net'] for r in rows)/len(rows),
                equal_contract_mean_stress_net_dollars=sum(sum(v)/len(v) for v in by_market.values())/len(by_market))


def run(root, *, as_of=None):
    as_of = time.time() if as_of is None else as_of
    if not 0 < as_of <= time.time():
        raise ValueError('Census cutoff must be a past timestamp')
    directory = root/'data/reports'/('resale-audit-census-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    directory.mkdir(parents=True,exist_ok=True)
    audit = audit_winner(root)
    (directory/'winner_audit.json').write_text(json.dumps(audit,indent=2),encoding='utf-8')
    print('WINNER', json.dumps(dict(verdict=audit['verdict'],checks=audit['checks'])),flush=True)
    quotes = read_rows(root/'data/lead.sqlite3',
                      'SELECT * FROM quotes WHERE received_at<=? ORDER BY ticker,received_at,quote_at',(as_of,))
    bounds = read_rows(root/'data/quote_audit.sqlite3',
                      'SELECT ticker,MIN(close_time) lo,MAX(close_time) hi FROM signals GROUP BY ticker')
    closes = {r['ticker']:r['lo'] for r in bounds if r['lo']==r['hi']}
    books = defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    rows, coverage = [],Counter()
    for ticker, book in books.items():
        close = closes.get(ticker)
        if close is None:
            coverage['contracts_without_verified_close'] += 1
            continue
        pairs, counts = minute_pairs(book,close,as_of=as_of)
        coverage.update(counts)
        for row in pairs:
            if row['entry_ask']+.01>=1:
                coverage['outcomes_unbuyable_with_slippage'] += 1
                continue
            row['quoted']=round_trip(row['entry_ask'],row['exit_bid'],slippage=0)
            row['stress']=round_trip(row['entry_ask'],row['exit_bid'])
            rows.append(row)
    grouped=defaultdict(list)
    for row in rows:
        grouped[price_bucket(row['entry_ask'])+' / '+time_bucket(row['seconds_left'])].append(row)
    hurdle=[]
    for ask in (.05,.20,.50,.80,.88):
        item=dict(ask=ask)
        for label,slippage,margin in [('quoted',0,0),('stress',.01,0),('stress_2c',.01,.02)]:
            for cents in range(1,100):
                bid=cents/100
                result=round_trip(ask,bid,slippage=slippage)
                if result['net_per_contract']>=margin-1e-10:
                    item[label]=dict(minimum_exit_bid=bid,gain_cents=round(100*(bid-ask),4),quantity=result['quantity'])
                    break
        hurdle.append(item)
    report=dict(as_of=as_of,fee_source=SOURCE,fee_profile=GOLD,
                protocol='First fresh recorded quote per contract-minute anchors a decision. Entry 5s later at '
                         'first fresh quote within 10s and same minute; first fresh selling bid 60-75s after entry. '
                         'Both outcomes, no model filters. $10 independent whole-contract budgets including '
                         'rounded Gold commission and 1c exchange fee/contract/leg. Quoted and 1c/leg slippage.',
                limitations=['Descriptive overlapping hypothetical opportunities, not portfolio P&L or a tradable hindsight strategy.',
                             'Conditional on recorded quotes; missing pairs counted separately. Quotes do not establish depth or fills.',
                             'Sales with nonpositive net proceeds cannot execute under the assumed fees. '
                             'They are flagged and assigned zero recovery (loss of entry cost) only for conservative valuation, not counted as proven exits.',
                             'Exchange fee uses upper bound; account-specific actual fees may be lower.',
                             'Only contracts with a consistent recorded close time in the signal audit are included.',
                             'No model was fitted or selected; results cannot establish predictability of the profitable subset.'],
                coverage=dict(coverage),all=describe(rows),
                by_price={b:describe([r for r in rows if price_bucket(r['entry_ask'])==b]) for b in sorted({price_bucket(r['entry_ask']) for r in rows})},
                by_time={b:describe([r for r in rows if time_bucket(r['seconds_left'])==b]) for b in sorted({time_bucket(r['seconds_left']) for r in rows})},
                by_price_and_time={b:describe(v) for b,v in sorted(grouped.items())},
                corrected_whole_cent_exit_hurdles=hurdle)
    (directory/'census.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    (directory/'opportunities.json').write_text(json.dumps(rows,indent=2,allow_nan=False),encoding='utf-8')
    print('CENSUS',json.dumps(dict(output=str(directory),coverage=report['coverage'],all=report['all'],by_price=report['by_price'])),flush=True)
    return directory


if __name__=='__main__':
    run(Path(__file__).resolve().parents[1])
