"""Reconcile the nine paper ledgers and measure shared losses by market and source call."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import math
from pathlib import Path

from btc15.model import write_json
from .candle_backtest import readonly, write_csv
from .combo_paper import UNITS, fee, units
from .combo_settlement import settlement_matches
from .settlement_pricing import INDEX
from .settlement_retraining import ACCOUNTS, AS_OF, RUN, SOURCE_MODEL, TEST_START


def account_name(source, plan):
    if source == 'combo-settlement':
        return 'original_combo'
    if source == 'combo-shadow':
        return 'shadow_' + plan['study_variant']
    if source == 'candle-paper':
        return 'candle_' + plan['candle_experiment']['arm']
    return 'trend_' + plan['trend_experiment']['arm']


def recorded_estimate(snapshot, plan, intent):
    if 'trend_experiment' in plan:
        obs = snapshot.get('trend_study', {})
        if obs.get('captured_at', math.inf) <= intent:
            return (obs.get('control_yes') if plan['trend_experiment']['arm']=='control'
                    else obs.get('estimates',{}).get('calibrated_yes'))
    if 'candle_experiment' in plan:
        obs = snapshot.get('candle_study', {})
        if obs.get('captured_at', math.inf) <= intent:
            return obs.get('probabilities', {}).get(plan['candle_experiment']['arm'])
    return None


def ledger(state, as_of):
    with closing(readonly(state/'strike-minute-feedback.sqlite3')) as db:
        calls = {(r['ticker'], r['created_at']): r for r in db.execute('''SELECT ticker,created_at,side,strike,
                  spot,p_up,success,outcome_at,feature_json FROM calls WHERE model_id=? AND created_at<=?''',
                  (SOURCE_MODEL,as_of))}
    arms, pending = {}, {}
    for source in ACCOUNTS:
        with closing(readonly(state/f'{source}.sqlite3')) as db:
            db.execute('BEGIN')
            for run in db.execute('SELECT id,plan_json FROM runs'):
                plan = json.loads(run['plan_json'])
                name = account_name(source, plan)
                rows, open_costs, seen = [], [], Counter()
                if name in arms or plan['model_id'] != SOURCE_MODEL:
                    raise ValueError(f'Unexpected or duplicated arm {name}')
                for r in db.execute('''SELECT t.*,s.snapshot_json FROM trades t JOIN signals s USING(run_id,source_id)
                                WHERE t.run_id=? AND t.entry_at<=? ORDER BY t.entry_at,t.id''', (run['id'],as_of)):
                    if r['pnl_units'] is None or r['settlement_at'] > as_of:
                        open_costs.append(r['total_cost_units'])
                        continue
                    m = json.loads(r['settlement_json'])
                    call = calls[(r['ticker'],r['created_at'])]
                    if (not settlement_matches(m,r) or m.get('is_provisional')
                            or call['side'] != r['side'] or call['strike'] != r['strike']):
                        raise ValueError(f'Unverified contract or feature identity for trade {r["id"]}')
                    won = (r['side'] == 'UP') == (m['result'] == 'yes')
                    price, qty, cost, fees = (r[k] for k in
                        ('entry_price_units','quantity','total_cost_units','entry_fee_units'))
                    payout = qty*UNITS if won else 0
                    if (cost != qty*price+fees or fee(price,qty) != fees or r['payout_units'] != payout
                            or r['pnl_units'] != payout-cost or not 0 < cost <= 10*UNITS):
                        raise ValueError(f'Ledger and recomputed fee or payoff differ for {name}/{r["id"]}')
                    seen[r['ticker']] += 1
                    sign = 1 if r['side'] == 'UP' else -1
                    x = json.loads(call['feature_json'])
                    minutes_left = (r['close_time'] - r['entry_at'])/60
                    gap = sign*1e4*math.log(call['spot']/r['strike'])
                    sigma = max(.5,x[INDEX['volatility_59_bps']])
                    z = gap/(sigma*math.sqrt(max(1/3,minutes_left-2/3)))
                    at60 = call['success'] if call['outcome_at'] and call['outcome_at'] <= as_of else None
                    end = m.get('expiration_value')
                    sn = json.loads(r['snapshot_json'])
                    pre = sn['market']
                    prior_ask = pre.get('yes_ask' if sign==1 else 'no_ask')
                    move = None
                    if (prior_ask is not None and pre['ticker']==r['ticker'] and pre.get('quote_at')
                            and 0 <= r['intent_at']-pre['quote_at'] <= 2.5 and r['observed_at']<=r['intent_at']):
                        move = (price-units(prior_ask))/100
                    p = recorded_estimate(sn,plan,r['intent_at'])
                    rows.append(dict(account=name,ticker=r['ticker'],source_id=r['source_id'],side=r['side'],
                                     entry_at=r['entry_at'], close_time=r['close_time'], settled_at=r['settlement_at'],
                                     number_in_market=seen[r['ticker']], won=won, qty=qty, price=price,
                                     cost=cost, fee=fees, payout=payout, net=payout-cost,
                                     correct_at_60s=at60, win_p60=call['p_up'] if sign==1 else 1-call['p_up'],
                                     settlement_p_side=(p if sign==1 else 1-p) if p is not None else None,
                                     ask_change_cents=move,
                                     gap_bps=gap, buffer_vol=z, minutes_left=minutes_left, strike=r['strike'],
                                     settlement_gap_dollars=(float(end)-r['strike'])*sign if end is not None else None,
                                     conflict_3m_15m=x[INDEX['return_3_bps']]*x[INDEX['rolling_15m_return_bps']]<0))
                arms[name] = rows
                pending[name] = dict(count=len(open_costs),cost=sum(open_costs)/UNITS)
    return arms, pending


def totals(rows):
    wins = [r for r in rows if r['won']]
    losses = [r for r in rows if not r['won']]
    qty = sum(r['qty'] for r in rows)
    cost, fees, pnl, payout = (sum(r[k] for r in rows) for k in ('cost','fee','net','payout'))
    projections = [r for r in rows if r['settlement_p_side'] is not None]
    projected_qty = sum(r['qty'] for r in projections)
    return dict(trades=len(rows), markets=len({r['ticker'] for r in rows}), wins=len(wins), losses=len(losses),
                net=pnl/UNITS, cost=cost/UNITS, fees=fees/UNITS, gross_before_fees=(pnl+fees)/UNITS,
                won_dollars=sum(r['net'] for r in wins)/UNITS, lost_dollars=-sum(r['net'] for r in losses)/UNITS,
                avg_win=sum(r['net'] for r in wins)/UNITS/len(wins) if wins else None,
                avg_loss=-sum(r['net'] for r in losses)/UNITS/len(losses) if losses else None,
                contracts=qty, trade_win_rate=len(wins)/len(rows) if rows else None,
                priced_entries=len(projections), model_forecast_per_share=sum(r['qty']*r['settlement_p_side']
                        for r in projections)/projected_qty if projected_qty else None,
                share_win_rate=payout/UNITS/qty if qty else None,
                breakeven_per_share=cost/UNITS/qty if qty else None,
                avg_price_per_share=(cost-fees)/UNITS/qty if qty else None)


def group(rows, key):
    groups = defaultdict(list)
    for r in rows:
        groups[str(key(r))].append(r)
    return {k: totals(v) for k,v in sorted(groups.items())}


def breakdown(rows):
    return dict(order=group(rows,lambda r:'first' if r['number_in_market']==1 else 'repeat'),
                side=group(rows,lambda r:r['side']),
                time_to_close=group(rows,lambda r:'over_10m' if r['minutes_left']>10 else
                                    ('over_5_to_10m' if r['minutes_left']>5 else 'up_to_5m')),
                price=group(rows,lambda r:'up_to_50c' if r['price']<=5000 else ('over_50_to_65c' if r['price']<=6500
                            else ('over_65_to_75c' if r['price']<=7500 else 'over_75_to_85c'))),
                result_at_60s=group(rows,lambda r:r['correct_at_60s']),
                gap_bps=group(rows,lambda r:'opposite' if r['gap_bps']<0 else
                              ('0_to_3' if r['gap_bps']<3 else ('3_to_8' if r['gap_bps']<8 else '8_or_more'))),
                gap_vol=group(rows,lambda r:'opposite' if r['buffer_vol']<0 else
                              ('under_0.5' if r['buffer_vol']<.5 else ('0.5_to_1' if r['buffer_vol']<1 else '1_or_more'))),
                book_move=group(rows,lambda r:'unavailable' if r['ask_change_cents'] is None else
                                ('fell_2c_or_more' if r['ask_change_cents']<=-2 else
                                 ('rose_2c_or_more' if r['ask_change_cents']>=2 else 'within_2c'))),
                trend_conflict=group(rows,lambda r:r['conflict_3m_15m']))


def overlap(arms):
    pnl, calls = defaultdict(dict), defaultdict(set)
    original = arms['original_combo']
    for name, rows in arms.items():
        for r in rows:
            ticker = r['ticker']
            pnl[ticker][name] = pnl[ticker].get(name,0) + r['net']
            calls[r['source_id']].add(name)
    example = []
    for ticker, by_account in pnl.items():
        if len(by_account)>1:
            o = [r for r in original if r['ticker']==ticker]
            example.append(dict(ticker=ticker, accounts=len(by_account), losing_accounts=sum(v<0 for v in by_account.values()),
                          pnl_by_account={k:v/UNITS for k,v in by_account.items()},
                          original_entries=len(o), original_sides=dict(Counter(r['side'] for r in o))))
    example.sort(key=lambda r: (-r['losing_accounts'], r['pnl_by_account'].get('original_combo',0),r['ticker']))
    shared_loss = {}
    for name in arms:
        negative = [t for t,a in pnl.items() if a.get(name,0)<0]
        shared_loss[name] = dict(losing_markets=len(negative),
                                 also_losing_in_original=sum(pnl[t].get('original_combo',0)<0 for t in negative),
                                 also_losing_in_another_arm=sum(any(k!=name and v<0 for k,v in pnl[t].items())
                                                                for t in negative))
    return dict(total_settled_entries=sum(map(len,arms.values())), unique_source_calls=len(calls),
                reused_source_calls=sum(len(s)>1 for s in calls.values()), unique_tickers=len(pnl),
                tickers_traded_by_multiple_accounts=sum(len(a)>1 for a in pnl.values()),
                tickers_lost_by_multiple_accounts=sum(sum(v<0 for v in a.values())>1 for a in pnl.values()),
                tickers_lost_by_all_nine=sum(sum(v<0 for v in a.values())==9 for a in pnl.values()),
                losing_markets=shared_loss, examples=example[:8])


def audit(state, output, as_of=AS_OF):
    arms, pending = ledger(state,as_of)
    later = {k:[r for r in v if r['close_time']-900>=TEST_START] for k,v in arms.items()}
    original = arms['original_combo']
    subsets = dict(all=original,through_first_day=[r for r in original if r['close_time']<=TEST_START],
                   later=later['original_combo'])
    summary = dict(as_of=as_of, accounts={k:dict(**totals(v),open=pending[k]) for k,v in arms.items()},
                   common_period_accounts={k:totals(v) for k,v in later.items()}, overlap_all=overlap(arms),
                   overlap_common_period=overlap(later), account_buckets={k:breakdown(v) for k,v in arms.items()},
                   original_by_period={k:breakdown(v) for k,v in subsets.items()})
    write_json(output/'loss-audit.json',summary)
    write_csv(output/'reconciled-trades.csv',[r for rows in arms.values() for r in rows])
    return summary


if __name__=='__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--source-root',type=Path,required=True)
    cli.add_argument('--state',type=Path,default=Path('data/unified'))
    args=cli.parse_args()
    result=audit(args.state,args.source_root/'data/reports/settlement-pricing'/RUN)
    print(json.dumps(result['accounts'],indent=2))
