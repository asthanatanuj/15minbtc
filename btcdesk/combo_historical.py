"""Fixed-combo crosscheck on saved out-of-training historical predictions."""
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

import numpy as np

from btc15.terminal_pressure import TerminalState
from btc15.terminal_backtest import _rollup_5s_buckets

ROOT=Path(r'C:\Users\prate\Desktop\15minbtc')
RUN=ROOT/'artifacts/strike_minute/runs/20261215-at60-v1'
OUT=ROOT/'data/reports/combo-historical'


def select_calls(data):
    """One nonoverlapping call stream, selected before testing any filter."""
    chosen=[];next_at={}
    for i,at in enumerate(data['at']):
        close=float(data['close'][i])
        if at>=next_at.get(close,0) and at+60<=close:
            chosen.append(i);next_at[close]=at+60
    return chosen


def qualifies(oracle, up):
    sign=1 if up else -1
    return (sign*sum(oracle['dirs'])>=2 and oracle['dirs'][3]==sign
            and not oracle['fresh_up' if up else 'fresh_down'])


def summary(rows):
    n=len(rows);wins=sum(r['correct'] for r in rows)
    return dict(calls=n,correct=wins,incorrect=n-wins,accuracy=wins/n if n else None,
                markets=len({r['close'] for r in rows}),
                current_side_accuracy=sum(r['current_correct'] for r in rows)/n if n else None)


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    data=dict(np.load(RUN/'held_out_predictions.npz'))
    selected=select_calls(data)
    begin,end=float(data['at'].min()),float(data['at'].max())
    raw=np.load(ROOT/'artifacts/scalp_runs/20261214-exit-coverage-v2/coinbase_5s.npz')
    buckets={int(at-5):list(bar) for at,bar in zip(raw['known_at'],raw['bars'])
             if begin-10800<=at<=end and np.isfinite(bar).all()}
    ten,fifteen=_rollup_5s_buckets(sorted(buckets),buckets)
    # Incomplete aggregates must never masquerade as completed candles.
    ten=[b for b in ten if all(t in buckets for t in range(b['ts'],b['close_ts'],5))]
    fifteen=[b for b in fifteen if all(t in buckets for t in range(b['ts'],b['close_ts'],5))]
    ft=[b['close_ts'] for b in fifteen]
    state=TerminalState(10);cursor=0;rows=[];excluded=Counter()
    print('Replaying closed historical candles',len(ten),'candidate calls',len(selected),flush=True)
    for k,i in enumerate(selected):
        at=float(data['at'][i])
        while cursor<len(ten) and ten[cursor]['close_ts']<=at:
            state.push(ten[cursor],fifteen,ft);cursor+=1
        o=state.oracle
        if not o or not 0<=at-o['bar_close_ts']<10:
            excluded['missing_fresh_15m_chart_context']+=1;continue
        up=bool(data['p_up'][i]>=.5)
        rows.append(dict(at=at,close=float(data['close'][i]),up=int(up),p_up=float(data['p_up'][i]),
                         strike=float(data['strike'][i]),spot=float(data['spot'][i]),
                         endpoint=float(data['endpoint'][i]),correct=int(up==bool(data['actual_up'][i])),
                         current_correct=int((data['spot'][i]>=data['strike'][i])==bool(data['actual_up'][i])),
                         chart_at=o['bar_close_ts'],combo=int(qualifies(o,up))))
        if k%1000==0:print('Calls checked',k,flush=True)
    # Archived quotes come from the legacy Robinhood feed. This is explicitly a
    # quote-only sensitivity with recorded costs, not reconstructed Kalshi fills.
    with closing(sqlite3.connect((ROOT/'data/lead.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        quotes=[dict(r) for r in db.execute('SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at',(begin,end+66))]
    groups=defaultdict(list)
    for q in quotes:groups[q['ticker']].append(q)
    lookup={}
    for ticker,qs in groups.items():
        # A historical ticker's close is encoded in verified market metadata.
        lookup[ticker]=(qs,[q['received_at'] for q in qs])
    with closing(sqlite3.connect((ROOT/'data/history.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
        from btc15.data import market_window
        markets={}
        for (encoded,) in db.execute("SELECT raw FROM markets WHERE ticker LIKE 'KXBTC15M-%'"):
            m=json.loads(encoded)
            try:_,close,strike=market_window(m)
            except (ValueError,KeyError,TypeError):continue
            markets[(float(close),round(float(strike),6))]=m['ticker']
    def quote_after(ticker,due):
        qs,times=lookup.get(ticker,([],[]))
        for q in qs[bisect_left(times,due):bisect_left(times,due+4)+1]:
            if due<=q['quote_at']<=q['received_at']<=due+4 and q['received_at']-q['quote_at']<=2.5:
                return q
        return None
    for row in rows:
        ticker=markets.get((row['close'],round(row['strike'],6)))
        entry=quote_after(ticker,row['at']+1);exit=quote_after(ticker,row['at']+61)
        row['quote_proxy_pnl']=None
        if entry and exit and exit['received_at']<row['close']:
            side='yes' if row['up'] else 'no'
            ask,bid=entry[side+'_ask'],exit[side+'_bid']
            if 0<ask<1 and 0<=bid<=1:
                row['quote_proxy_pnl']=bid-ask-entry['fee']-exit['fee']-entry['slippage']-exit['slippage']
    combo=[r for r in rows if r['combo']]
    def pnl(group):
        covered=[r['quote_proxy_pnl'] for r in group if r['quote_proxy_pnl'] is not None]
        return dict(quote_matched_calls=len(covered),missing_quote_pairs=len(group)-len(covered),
                    net_dollars=sum(covered) if covered else None,profitable=sum(p>0 for p in covered),
                    mean_net_dollars=sum(covered)/len(covered) if covered else None,
                    coverage=len(covered)/len(group) if group else None)
    daily={}
    for day in sorted({datetime.fromtimestamp(r['at'],timezone.utc).date().isoformat() for r in rows}):
        subset=[r for r in rows if datetime.fromtimestamp(r['at'],timezone.utc).date().isoformat()==day]
        daily[day]=dict(model=summary(subset),combo=summary([r for r in subset if r['combo']]))
    report=dict(model=summary(rows),combo=summary(combo),daily_utc=daily,
                prediction_source=str(RUN/'held_out_predictions.npz'),
                period_utc=[datetime.fromtimestamp(t,timezone.utc).isoformat() for t in (begin,end)],
                covered_period_pt=[datetime.fromtimestamp(r['at'],ZoneInfo('America/Los_Angeles')).isoformat() for r in (rows[0],rows[-1])] if rows else [],
                candidate_nonoverlapping_calls=len(selected),excluded=dict(excluded),
                retained_fraction=len(combo)/len(rows) if rows else None,
                quote_only_proxy=dict(model=pnl(rows),combo=pnl(combo)),
                limitations=['Fixed combo selected from later live calls; historical crosscheck is exploratory, not untouched confirmation.',
                    'Saved evaluation-model predictions are outside its training partition; the final refitted model is not used.',
                    'Only the overlap with complete raw Coinbase bars can reconstruct these intraminute filters. Older minute-only history is excluded.',
                    'Chart replay uses closed bars and streaming causal zone state. Live display may use a partial candle and rebuild trailing context.',
                    'Multiple calls within a market remain correlated.',
                    'Quote proxy uses legacy Robinhood quotes and recorded fixed fee/slippage assumptions. Depth and actual fills are unavailable; missing pairs stay excluded and reported.'])
    (OUT/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    with (OUT/'calls.csv').open('w',newline='',encoding='utf-8') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]) if rows else ['at']);writer.writeheader();writer.writerows(rows)
    content='<h1>Historical three-filter combo crosscheck</h1><p>Model direction + three-of-four timeframe agreement + matching 15-minute bias + no fresh opposing zone within $15.</p>'
    content+='<p>Saved predictions from the evaluation model, outside its training partition. Fixed combination; no retraining or tuning. Nonoverlapping calls use only completed chart bars.</p>'
    content+='<table><tr><th>Strategy</th><th>Calls</th><th>Correct</th><th>Accuracy</th><th>Markets</th><th>Current-side baseline</th></tr>'
    for arm in ('model','combo'):
        v=report[arm]
        content+=f'<tr><td>{arm}</td><td>{v["calls"]}</td><td>{v["correct"]}</td><td>{v["accuracy"]:.2%}</td><td>{v["markets"]}</td><td>{v["current_side_accuracy"]:.2%}</td></tr>'
    content+='</table><h2>Archived quote-only trading approximation</h2><p>Legacy Robinhood bid/ask pairs, one contract per call, recorded fixed fees and slippage on both legs. Quote depth and actual execution are unavailable. Coverage is incomplete; this is a sensitivity check.</p>'
    content+='<table><tr><th>Strategy</th><th>Paired quotes</th><th>Coverage</th><th>Net P&amp;L</th><th>Average net / call</th></tr>'
    for arm in ('model','combo'):
        v=report['quote_only_proxy'][arm]
        content+=f'<tr><td>{arm}</td><td>{v["quote_matched_calls"]}</td><td>{v["coverage"]:.1%}</td><td>${v["net_dollars"]:.2f}</td><td>${v["mean_net_dollars"]:.4f}</td></tr>' if v['quote_matched_calls'] else f'<tr><td>{arm}</td><td>No paired quotes</td></tr>'
    content+='</table><h2>Scope and limitations</h2><ul>'+''.join('<li>'+html.escape(t)+'</li>' for t in report['limitations'])+'</ul><details><summary>Full results and daily breakdown</summary><pre>'+html.escape(json.dumps(report,indent=2))+'</pre></details>'
    (OUT/'report.html').write_text('<!doctype html><html><head><meta charset="utf-8"><title>Historical combo crosscheck</title><style>body{font:16px/1.6 system-ui;max-width:1100px;margin:32px auto;padding:16px;color:#dfebef;background:#10191f}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:12px;border-bottom:1px solid #40525e}pre{white-space:pre-wrap}h2{margin-top:32px}</style></head><body>'+content+'</body></html>',encoding='utf-8')
    print(json.dumps(report),flush=True)


if __name__=='__main__':main()
