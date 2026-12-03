"""Offline development study of entries, model-error margins and execution delays.

Reads issued minute forecasts and actually recorded RH quotes. Does not modify
the account, trial registry, model or settings. Results are reused-data research.
"""
import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from html import escape
import json
import math
from pathlib import Path
import time

from .fees import GOLD, SOURCE, sized_order
from .features import LOOKBACK_SECONDS
from .forecast_validation import quote_valid, write_csv
from .model import write_json, model_hash
from .paper import Settings
from .profitability import read_rows


@dataclass(frozen=True)
class Policy:
    name: str
    maximum_minutes: int
    model_error_margin: float = 0.


POLICIES = (Policy('value_all',15), Policy('value_last5',5),
            Policy('margin5_last5',5,.05), Policy('margin5_last3',3,.05))
DELAYS = (0,5,10,15)


def entry_check(forecast, quote, policy, cfg):
    """No outcome is consulted. The error margin is a sensitivity, not calibrated p."""
    p = forecast['p_yes']
    confidence = max(p,1-p)
    side = 'yes' if p >= .5 else 'no'
    ask, bid = quote[side+'_ask'], quote[side+'_bid']
    left = forecast['close_time']-quote['received_at']
    if not 0 < left <= 60*policy.maximum_minutes:
        return None,'time_limit'
    if confidence < cfg.confidence_threshold:
        return None,'confidence'
    if ask >= cfg.max_entry_ask:
        return None,'ask_cap'
    if ask-bid > cfg.max_spread+1e-12:
        return None,'spread'
    price = ask+quote['slippage']
    if not 0 < price < 1:
        return None,'invalid_cost'
    quantity,cost = sized_order(price,cfg.max_spend_per_trade,GOLD,quote['fee'])
    if not quantity:
        return None,'budget'
    edge = confidence-cost/quantity
    if edge-policy.model_error_margin < cfg.minimum_edge-1e-12:
        return None,'edge'
    return {'side':side,'confidence':confidence,'quantity':quantity,'cost':cost,
            'ask':ask,'all_in':cost/quantity,'raw_edge':edge,
            'margin_adjusted_edge':edge-policy.model_error_margin},None


def replay(forecasts, quotes, outcomes, cfg, policy, delay, as_of, probability=None):
    by_ticker = defaultdict(list)
    for quote in quotes:
        if quote_valid(quote,as_of,cfg):
            by_ticker[quote['ticker']].append(quote)
    for group in by_ticker.values():
        group.sort(key=lambda q:q['received_at'])
    times = {ticker:[q['received_at'] for q in group] for ticker,group in by_ticker.items()}
    actual = {r['ticker']:r for r in outcomes
              if r['actual_yes'] in (0,1) and r['close_time'] <= r['confirmed_at'] <= as_of}
    filled, entries, diagnostics = set(),[],Counter()
    for f in sorted(forecasts,key=lambda f:f['forecast_created_at']):
        ticker,cutoff,created,close = (f[k] for k in ('ticker','forecast_cutoff','forecast_created_at','close_time'))
        if (ticker in filled or not ticker.startswith('KXBTC15M-') or close > as_of
                or not all(math.isfinite(f[k]) for k in ('p_yes','forecast_cutoff','forecast_created_at','close_time'))
                or not 0 <= f['p_yes'] <= 1 or not cutoff <= created < min(cutoff+60,close)):
            continue
        deadline = min(cutoff+cfg.entry_grace_seconds,close)
        group = by_ticker.get(ticker,[])
        start = bisect_left(times.get(ticker,[]),created)
        intent = None
        for q in group[start:]:
            if q['received_at'] >= deadline:
                break
            if q['quote_at'] < created:
                continue  # Locally cached old quotes cannot create a leading signal.
            current = f if probability is None else {**f,'p_yes':probability(f,q)}
            candidate,_ = entry_check(current,q,policy,cfg)
            if candidate is not None:
                intent = q
                intent_side = candidate['side']
                break
        if intent is None:
            continue
        diagnostics['intents'] += 1
        due = intent['received_at']+delay
        selected = intent if delay==0 else None
        if delay:
            for q in group[bisect_left(times[ticker],due):]:
                if q['received_at'] >= deadline:
                    break
                if q['quote_at'] >= due:
                    selected = q
                    break
        if selected is None:
            diagnostics['expired_without_fresh_quote'] += 1
            continue
        # Recheck the first fresh post-delay quote, never hunt for a later better
        # price after a rejection. A later minute can issue a new independent intent.
        current = f if probability is None else {**f,'p_yes':probability(f,selected)}
        decision,reason = entry_check(current,selected,policy,cfg)
        if decision is not None and decision['side'] != intent_side:
            decision,reason = None,'direction_changed'
        if decision is None:
            diagnostics['recheck_failed_'+reason] += 1
            continue
        filled.add(ticker)
        outcome = actual.get(ticker)
        known = outcome is not None and outcome['close_time']==close
        win = int((decision['side']=='yes')==bool(outcome['actual_yes'])) if known else None
        entries.append({**decision,'ticker':ticker,'model_id':f['model_id'],
            'cutoff':cutoff,'created_at':created,'intent_at':intent['received_at'],
            'fill_at':selected['received_at'],'quote_at':selected['quote_at'],'close_time':close,
            'minutes_remaining':(close-selected['received_at'])/60,
            'ask_change_after_intent':selected[decision['side']+'_ask']-intent[decision['side']+'_ask'],
            'regime':str(f.get('regime','unknown')),'win':win,
            'pnl':decision['quantity']*win-decision['cost'] if known else None,
            'policy':policy.name,'delay':delay})
    return entries,dict(diagnostics)


def pooled_probability(forecast,quote,weight):
    """A prespecified market-log-odds pool; no artificially forced confidence."""
    model = min(1-1e-6,max(1e-6,forecast['p_yes']))
    market = (quote['yes_bid']+quote['yes_ask'])/2
    z = weight*math.log(model/(1-model))+(1-weight)*math.log(market/(1-market))
    return 1/(1+math.exp(-z))


def probability_score(rows,weight):
    groups=defaultdict(list)
    for f,q,actual in rows:
        p=pooled_probability(f,q,weight)
        groups[f['ticker']].append(((p-actual)**2,
            -actual*math.log(p)-(1-actual)*math.log1p(-p)))
    return {'markets':len(groups),'minute_forecasts':len(rows),
        'equal_market_brier':sum(sum(v[0] for v in group)/len(group) for group in groups.values())/len(groups) if groups else None,
        'equal_market_log_loss':sum(sum(v[1] for v in group)/len(group) for group in groups.values())/len(groups) if groups else None}


def calibration_study(root,output):
    """Select one small correction on earlier dates, report every later baseline."""
    now=time.time();cfg=Settings.load(root/'config.json');output.mkdir(parents=True,exist_ok=True)
    plan={'created_at':now,'weights':[0.,.25,.5,1.],
        'model':'logit(p) = weight*logit(issued_model) + (1-weight)*logit(current_RH_midpoint)',
        'selection':'Lowest equal-contract Brier on earlier two-thirds, 27-hour purge before later third.',
        'entry':'One fixed comparison: selected pool, original model, and market only; last 5m, 5s delay, existing value policy.',
        'historical_reuse':True,'independent_prospective_evidence':False,'auto_promotion':False}
    write_json(output/'plan.json',plan)
    forecasts=[json.loads(r['details']) for r in read_rows(root/'data/paper.sqlite3','SELECT details FROM minute_forecasts ORDER BY cutoff')]
    quotes=read_rows(root/'data/lead.sqlite3','SELECT * FROM quotes ORDER BY received_at')
    outcomes=read_rows(root/'data/feedback.sqlite3','SELECT ticker,close_time,actual_yes,confirmed_at FROM outcomes')
    actual={r['ticker']:r for r in outcomes if r['actual_yes'] in (0,1) and r['close_time']<=r['confirmed_at']<=now}
    groups=defaultdict(list)
    for q in quotes:
        if quote_valid(q,now,cfg):groups[q['ticker']].append(q)
    times={k:[q['received_at'] for q in v] for k,v in groups.items()}
    samples=[]
    for f in forecasts:
        ticker=f['ticker'];outcome=actual.get(ticker)
        if (not ticker.startswith('KXBTC15M-') or not outcome or outcome['close_time']!=f['close_time']
            or not math.isfinite(f['p_yes']) or not 0<=f['p_yes']<=1
            or not f['forecast_cutoff']<=f['forecast_created_at']<min(f['forecast_cutoff']+60,f['close_time'])):continue
        deadline=min(f['forecast_cutoff']+cfg.entry_grace_seconds,f['close_time'])
        for q in groups.get(ticker,[])[bisect_left(times.get(ticker,[]),f['forecast_created_at']):]:
            if q['received_at']>=deadline:break
            if q['quote_at']>=f['forecast_created_at']:
                samples.append((f,q,outcome['actual_yes']));break
    markets={f['ticker']:f['close_time'] for f,q,y in samples}
    ordered=sorted(markets,key=markets.get)
    if len(ordered)<60:raise ValueError('Need at least 60 distinct quote-paired outcomes for this development study')
    boundary=markets[ordered[int(len(ordered)*2/3)]]
    later=[r for r in samples if r[0]['close_time']>=boundary]
    first_later_decision=min(r[0]['forecast_cutoff'] for r in later)
    training=[r for r in samples if r[0]['close_time']<first_later_decision-LOOKBACK_SECONDS]
    if len({r[0]['ticker'] for r in training})<30:raise ValueError('Not enough earlier contracts after the 27-hour purge')
    earlier={str(w):probability_score(training,w) for w in plan['weights']}
    selected=min(plan['weights'],key=lambda w:(earlier[str(w)]['equal_market_brier'],w))
    later_scores={str(w):probability_score(later,w) for w in plan['weights']}
    policy=Policy('value_last5',5)
    trials={};receipts=[]
    for name,w in (('selected',selected),('issued_model',1.),('market_only',0.)):
        fs=[f for f in forecasts if f['close_time']>=boundary]
        entries,diagnostics=replay(fs,quotes,outcomes,cfg,policy,5,now,
            probability=lambda f,q,w=w:pooled_probability(f,q,w))
        trials[name]={'weight':w,'metrics':metrics(entries),'diagnostics':diagnostics}
        receipts.extend({**r,'probability_method':name} for r in entries)
    candidate={'kind':'research_logodds_pool','created_at':now,'weight':selected,
        'selected_before_later_scoring':True,'training_last_settlement':max(r[0]['close_time'] for r in training),
        'later_comparison_first_settlement':boundary,'later_first_decision':first_later_decision,
        'research_only':True,'release_eligible':False,
        'baseline':'Multiple historical issued model versions; transfer to frozen baseline unvalidated.'}
    candidate['model_id']=model_hash(candidate);write_json(output/'candidate.json',candidate)
    report={'plan':plan,'selected_weight':selected,'earlier':earlier,'later':later_scores,
        'entry_replays':trials,'purge_seconds':LOOKBACK_SECONDS,'later_boundary':boundary,
        'promoted':False,'limitations':'Reused dates, multiple historical model versions, selection and source-clock coverage, unknown fills; no independent profitability proof.'}
    write_json(output/'report.json',report);write_csv(output/'entries.csv',receipts)
    (output/'report.html').write_text("<!doctype html><meta charset='utf-8'><title>Probability correction research</title>"
        "<style>body{font:16px system-ui;max-width:1100px;margin:35px auto}pre{white-space:pre-wrap}</style>"
        '<h1>Small probability correction — retrospective research</h1>'
        '<p>Selection used earlier contracts only. The later dates have appeared in previous research. '
        'No model is promoted; this is not an independent profitability test.</p><pre>'
        +escape(json.dumps(report,indent=2))+'</pre>',encoding='utf-8')
    return report


def metrics(rows):
    known = sorted((r for r in rows if r['pnl'] is not None),key=lambda r:r['close_time'])
    cost = sum(r['cost'] for r in known)
    net = sum(r['pnl'] for r in known)
    equity=peak=drawdown=0.
    for row in known:
        equity+=row['pnl'];peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
    return {'trades':len(known),'unlabeled':len(rows)-len(known),
        'win_rate':sum(r['win'] for r in known)/len(known) if known else None,
        'mean_confidence':sum(r['confidence'] for r in known)/len(known) if known else None,
        'net':net,'staked':cost,'return_on_stakes':net/cost if cost else None,
        'net_plus_1c_cost':sum(r['pnl']-.01*r['quantity'] for r in known),
        'max_fixed_stake_drawdown':drawdown,
        'settlement_days':len({int(r['close_time']//86400) for r in known}),
        'mean_ask_change':sum(r['ask_change_after_intent'] for r in known)/len(known) if known else None,
        'model_ids':dict(Counter(r['model_id'] for r in known))}


def render(output, report):
    def money(n):return f'${n:,.2f}'
    rows=[]
    for name,cell in report['comparisons'].items():
        m=cell['all']
        rows.append('<tr>'+''.join('<td>'+escape(str(x))+'</td>' for x in
            (name,m['trades'],money(m['net']),money(m['net_plus_1c_cost']),
             cell['later_development']['trades'],money(cell['later_development']['net']),
             cell['diagnostics'].get('intents',0),cell['diagnostics'].get('expired_without_fresh_quote',0)))+'</tr>')
    html=("<!doctype html><html lang='en'><meta charset='utf-8'><title>Entry execution research</title>"
          "<style>body{font:16px system-ui;max-width:1200px;margin:35px auto;padding:0 20px;line-height:1.5}"
          "table{border-collapse:collapse;width:100%}th,td{padding:8px;border:1px solid #ccc;text-align:right}"
          "th:first-child,td:first-child{text-align:left}pre{white-space:pre-wrap}</style>"
          '<h1>Entry costs, margins and execution delays</h1>'
          '<p><strong>Reused historical development data. No automatic deployment or proof of profitability.</strong></p>'
          '<p>Four fixed policies; 0/5/10/15-second delays. Zero delay is an optimistic diagnostic. '
          'The five-point margin is a sensitivity to model error, not a claim of calibrated uncertainty. '
          'Gold order commission, conservative 1c exchange fee, recorded slippage, $10 whole-contract stakes. '
          'All results use the first post-delay fresh quote and recheck value. The existing 20-second minute '
          'entry deadline applies. Missing/late quotes never fill. No-trade control: $0.</p>'
          '<table><tr><th>Policy / delay</th><th>Trades</th><th>Net</th><th>+1c cost net</th>'
          '<th>Later trades</th><th>Later net</th><th>Intents</th><th>Expired</th></tr>'
          +''.join(rows)+'</table><h2>Interpretation and limits</h2><ul>'
          '<li>The later third has already appeared in prior research. It is a later development check, not an untouched test.</li>'
          '<li>Issued probabilities come from multiple historical model versions; per-model counts are in report.json.</li>'
          '<li>Results are independent hypothetical fixed stakes, without portfolio cash/daily-loss caps, depth, queue priority or actual fills.</li>'
          '<li>Differences can come from trading less or changing selected contracts. Positive cells must not be cherry-picked for deployment.</li>'
          '<li>Signal probabilities remain the recorded minute prediction; this does not reconstruct every historical fast-model update.</li>'
          '<li>A 30-second approval cannot fit this 20-second entry window. A longer-lived strategy needs its own separate study.</li>'
          '</ul><p><a href="entries.csv">Entry receipts</a> · <a href="report.json">Full results</a> · '
          '<a href="plan.json">Declared plan</a></p><p><a href="'+SOURCE+'">Robinhood fee source</a></p></html>')
    (output/'report.html').write_text(html,encoding='utf-8')


def run(root,output):
    now=time.time();cfg=Settings.load(root/'config.json');output.mkdir(parents=True,exist_ok=True)
    plan={'created_at':now,'policies':[asdict(p) for p in POLICIES],'delays':DELAYS,
        'primary_development_comparison':'value_last5_delay5 versus margin5_last5_delay5',
        'minimum_edge':cfg.minimum_edge,'confidence_threshold':cfg.confidence_threshold,
        'budget':cfg.max_spend_per_trade,'entry_deadline_seconds':cfg.entry_grace_seconds,
        'fee_profile':GOLD,'quote_age_limit':cfg.max_quote_age_seconds,
        'historical_reuse':True,'independent_prospective_evidence':False,'automatic_promotion':False,
        'execution':'First causal qualifying intent, first source/receipt quote after delay, recheck; abort that minute if invalid.',
        'selection':'Four prespecified policies x four delays, all reported, no winner deployed.'}
    write_json(output/'plan.json',plan)
    forecasts=[json.loads(r['details']) for r in read_rows(root/'data/paper.sqlite3','SELECT details FROM minute_forecasts ORDER BY cutoff')]
    quotes=read_rows(root/'data/lead.sqlite3','SELECT * FROM quotes ORDER BY received_at')
    outcomes=read_rows(root/'data/feedback.sqlite3','SELECT ticker,close_time,actual_yes,confirmed_at FROM outcomes')
    quote_tickers={q['ticker'] for q in quotes if quote_valid(q,now,cfg)}
    paired={f['ticker']:f['close_time'] for f in forecasts if f['ticker'].startswith('KXBTC15M-')
            and f['ticker'] in quote_tickers and f['close_time']<=now}
    ordered=sorted(paired,key=paired.get)
    boundary=paired[ordered[int(len(ordered)*2/3)]] if ordered else now
    results={};all_entries=[]
    for policy in POLICIES:
        for delay in DELAYS:
            entries,diagnostics=replay(forecasts,quotes,outcomes,cfg,policy,delay,now)
            later=[r for r in entries if r['close_time']>=boundary]
            results[f'{policy.name}_delay{delay}']={'all':metrics(entries),
                'later_development':metrics(later),'diagnostics':diagnostics}
            all_entries.extend(entries)
    report={'plan':plan,'as_of':now,'quote_paired_settled_markets':len(paired),
        'later_development_start_close':boundary,'comparisons':results,'no_trade_net':0.,
        'promoted':False,'limitations':'Retrospective reused data; model-version mix, selected quote coverage, unknown RH depth/fills; fixed stakes, no cash/risk caps.'}
    write_json(output/'report.json',report);write_csv(output/'entries.csv',all_entries);render(output,report)
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--quote-calibration',action='store_true')
    args=parser.parse_args()
    if args.quote_calibration:
        print(json.dumps(calibration_study(Path(__file__).resolve().parents[1],args.output),indent=2));raise SystemExit
    result=run(Path(__file__).resolve().parents[1],args.output)
    print(json.dumps({'quote_paired_settled_markets':result['quote_paired_settled_markets'],
        'comparisons':{name:{'trades':v['all']['trades'],'net':v['all']['net'],
                     'later_net':v['later_development']['net'],'stress_net':v['all']['net_plus_1c_cost']}
        for name,v in result['comparisons'].items()}},indent=2))
