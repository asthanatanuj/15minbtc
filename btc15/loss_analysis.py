"""Reproducible review of every post-change loss in the fixed 9 AM report.

Run: python -m btc15.loss_analysis [--train]
Historical matches are research, not reconstructed executable profits.
"""

import argparse
import csv
from datetime import datetime
import html
import json
from pathlib import Path
import shutil
import sqlite3
import time
from zoneinfo import ZoneInfo

import numpy as np

from .context import AUX_NAMES, AUX_SCHEMA
from .entry_guard import price_guard
from .features import Dataset, FEATURE_NAMES
from .loss_patterns import make_focus, pattern_values
from .model import chronological_split, model_hash, train, write_json
from .estimators import fit_calibrated, probabilities
from .loss_patterns import similarities

PACIFIC = ZoneInfo("America/Los_Angeles")
REPORT_CUTOFF = datetime(2026, 11, 25, 9, tzinfo=PACIFIC).timestamp()


def local(value):
    return datetime.fromtimestamp(value, PACIFIC).strftime("%Y-%m-%d %I:%M:%S %p %Z")


def read_db(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def load_dataset(root):
    with np.load(root / "artifacts/feature_cache/minute_updates.npz", allow_pickle=False) as c:
        return Dataset(c["X"], c["y"], c["cutoffs"], c["ends"], c["tickers"].tolist(), int(c["skipped"]), 0)


def current_context(research, forecast, at, strike):
    row = research.execute("SELECT * FROM samples WHERE source='coinbase_micro' AND available_at<=? "
                           "AND event_at<=? ORDER BY event_at DESC,available_at DESC LIMIT 1", (at, at)).fetchone()
    if row is None or at - row["event_at"] > 5:
        return None
    payload = json.loads(row["payload"])
    values = dict(zip(AUX_NAMES, forecast["additional_inputs"]["values"]))
    values.update(micro_available=1., micro_distance_bps=float(np.log(payload["mid"] / strike) * 10000))
    for name in AUX_NAMES:
        if name in payload:
            values[name] = payload[name]
    return {"schema": AUX_SCHEMA, "as_of": at, "micro_observed_at": row["event_at"],
            "values": [values[k] for k in AUX_NAMES], "payload": payload,
            "sample_available_at": row["available_at"]}


def chart(candles, strike, entry_at, side):
    lo = min(min(c["low"] for c in candles), strike)
    hi = max(max(c["high"] for c in candles), strike)
    margin = max((hi - lo) * .08, 1.)
    lo -= margin; hi += margin
    start, end = candles[0]["time"], candles[-1]["time"] + 60
    x = lambda t: 70 + 760 * (t - start) / (end - start)
    y = lambda p: 240 - 205 * (p - lo) / (hi - lo)
    s = ['<svg viewBox="0 0 900 285" role="img" aria-label="Bitcoin one-minute candles, target and entry">',
         '<rect width="900" height="285" fill="#101c2b"/>']
    for i in range(5):
        p = lo + (hi - lo) * i / 4
        s += [f'<path d="M70 {y(p):.1f}H835" stroke="#304055"/>',
              f'<text x="5" y="{y(p)+4:.1f}" fill="#bccbe0" font-size="12">{p:,.0f}</text>']
    for c in candles:
        color = "#5bd6a5" if c["close"] >= c["open"] else "#fa7f91"
        s.append(f'<path d="M{x(c["time"]+30):.1f} {y(c["high"]):.1f}V{y(c["low"]):.1f}" stroke="{color}"/>')
        top, bottom = sorted((y(c["open"]), y(c["close"])))
        s.append(f'<rect x="{x(c["time"]+12):.1f}" y="{top:.1f}" width="{x(start+36)-x(start):.1f}" height="{max(bottom-top,1):.1f}" fill="{color}"/>')
        s.append(f'<text x="{x(c["time"]+30):.1f}" y="265" text-anchor="middle" font-size="10" fill="#bccbe0">{datetime.fromtimestamp(c["time"],PACIFIC):%H:%M}</text>')
    s += [f'<path d="M70 {y(strike):.1f}H835" stroke="#f2ce76" stroke-dasharray="6 4"/>',
          f'<text x="72" y="{y(strike)-7:.1f}" fill="#f2ce76" font-size="12">Target {strike:,.2f}</text>',
          f'<path d="M{x(entry_at):.1f} 15V240" stroke="#b7a5ff" stroke-dasharray="4 3"/>',
          f'<text x="{x(entry_at)+5:.1f}" y="27" fill="#b7a5ff" font-size="12">{side.upper()} entry</text>', '</svg>']
    return ''.join(s)


def audit(root, output):
    output.mkdir(parents=True, exist_ok=True)
    statement = json.loads((root / 'data/reports/2026-11-25-0900/final/statement.json').read_text())
    change = statement["strategy_changes"][-1]
    paper, history, research = (read_db(root / 'data' / (n + '.sqlite3')) for n in ('paper','history','research'))
    try:
        orders = [dict(r) for r in paper.execute("SELECT * FROM paper_orders WHERE opened_at>=? AND opened_at<? "
                    "AND settled_at<=? AND status='settled' ORDER BY opened_at", (change["at"], REPORT_CUTOFF, REPORT_CUTOFF))]
        losses, seeds, rechecks = [], [], []
        earlier=[]
        for row in paper.execute("SELECT * FROM paper_orders WHERE opened_at<? AND settled_at<=? AND payout<cost ORDER BY opened_at",
                                 (change['at'],REPORT_CUTOFF)):
            details=json.loads(paper.execute('SELECT details FROM paper_decisions WHERE ticker=?',(row['ticker'],)).fetchone()[0])
            earlier.append({**dict(row),'entry_pacific':local(row['opened_at']),
                            'policy':details.get('paper_entry_policy',details.get('settings',{}).get('paper_entry_policy','legacy')),
                            'pnl':(row['payout']-row['cost'])/10000})
        for order in orders:
            ticker, at = order['ticker'], order['opened_at']
            market = json.loads(history.execute('SELECT raw FROM markets WHERE ticker=?', (ticker,)).fetchone()[0])
            forecast = json.loads(paper.execute('SELECT details FROM minute_forecasts WHERE ticker=? AND cutoff<=? '
                                               'ORDER BY cutoff DESC LIMIT 1', (ticker,at)).fetchone()[0])
            context = current_context(research,forecast,at,market['floor_strike'])
            guard = price_guard(forecast,context,at)
            rechecks.append({'ticker':ticker,'recorded_pnl':(order['payout']-order['cost'])/10000,'recheck':guard})
            if order['payout'] >= order['cost']:
                continue
            decision = json.loads(paper.execute('SELECT details FROM paper_decisions WHERE ticker=?', (ticker,)).fetchone()[0])
            candles = [dict(r) for r in history.execute('SELECT * FROM candles WHERE time>=? AND time<? ORDER BY time',
                                                       (order['close_time']-900,order['close_time']))]
            loss = {'order':order, 'entry_pacific':local(at), 'pnl':(order['payout']-order['cost'])/10000,
                    'strike':market['floor_strike'], 'official_settlement_index_average':float(market['expiration_value']),
                    'official_outcome':market['result'], 'forecast':forecast, 'decision':decision,
                    'entry_context':context, 'price_guard_replay':guard, 'candles':candles,
                    'explanation_limit':'Observed reversal and stale inputs; causal news catalyst not established. The actual BRTI feed was not connected.'}
            losses.append(loss); seeds.append(forecast['feature_snapshot'])
        if not losses:
            raise ValueError('No verified post-change losses in the specified report')
        dataset = load_dataset(root)
        # Remove every example from the reviewed night for analogue research.
        previous_night = datetime(2026,11,25,tzinfo=PACIFIC).timestamp()
        eligible = np.flatnonzero(dataset.ends < previous_night - 27*3600)
        focus = make_focus(dataset.X[eligible], seeds,
                  {'created_at':time.time(),'review_cutoff':REPORT_CUTOFF,'strategy_change':change,
                   'seed_tickers':[l['order']['ticker'] for l in losses],
                   'purpose':'Bounded emphasis on choppy target-adjacent reversals, including wins and losses'})
        patterns = pattern_values(dataset.X)
        scale = np.array(focus['scale'])
        csv_rows = []
        for loss,anchor in zip(losses,focus['anchors']):
            minutes=loss['forecast']['decision_seconds_before_close']//60
            candidates = eligible[dataset.X[eligible,-1]==minutes]
            distances = np.sqrt(np.mean(((patterns[candidates]-anchor)/scale)**2,axis=1))
            nearest = candidates[np.argsort(distances,kind='stable')[:200]]
            # Mirror analogous states so up and down patterns are comparable.
            current_side = dataset.X[nearest,0]>=0
            right = current_side == dataset.y[nearest]
            loss['historical_analogues']={'count':len(nearest),'distinct_contracts':len(set(dataset.tickers[i] for i in nearest)),
                'same_current_side_wins':int(right.sum()),'reversal_outcomes':int((~right).sum()),
                'same_current_side_accuracy':float(right.mean()),'horizon_minutes':minutes,
                'label_note':'Official outcome direction only; no historical executable quotes, so no profit/backtested entry claims',
                'exclusion':'All reviewed-night examples and a 27-hour context purge excluded', 'top_matches':[]}
            for i in nearest:
                row={'loss_ticker':loss['order']['ticker'],'historical_ticker':dataset.tickers[i],
                     'decision_pacific':local(int(dataset.cutoffs[i])),'minutes_remaining':minutes,
                     'distance':float(np.sqrt(np.mean(((patterns[i]-anchor)/scale)**2))),
                     'current_side':'yes' if dataset.X[i,0]>=0 else 'no',
                     'correct_direction_ex_post':'yes' if dataset.y[i] else 'no',
                     'distance_in_vol_units':float(dataset.X[i,1]),
                     'distance_to_target_bps':float(dataset.X[i,0])}
                csv_rows.append(row)
                if len(loss['historical_analogues']['top_matches'])<10: loss['historical_analogues']['top_matches'].append(row)
        with (output/'historical_analogues.csv').open('w',newline='',encoding='utf-8') as f:
            writer=csv.DictWriter(f,fieldnames=list(csv_rows[0]));writer.writeheader();writer.writerows(csv_rows)
        review={'as_of':REPORT_CUTOFF,'change':change,'post_change_trades':len(orders),
                'post_change_pnl':sum(o['payout']-o['cost'] for o in orders)/10000,
                'loss_count':len(losses),'gross_losses':sum(l['pnl'] for l in losses),
                'losses':losses,'historical_contracts':len(set(dataset.tickers)),
                'all_recorded_entry_rechecks':rechecks,
                'earlier_negative_pnl_entries':earlier,
                'limitations':['Historical focus is chosen with hindsight. Reused history is not independent validation.',
                               'A skipped entry is not a profit; winners can also be filtered.',
                               'Each contract is counted once in the first-signal evaluation.']}
        write_json(output/'audit.json',review);write_json(output/'proposed_focus.json',focus)
        for name in ('minute_model.json',):
            if not (output/('incumbent_'+name)).exists():
                shutil.copy2(root/'artifacts'/name,output/('incumbent_'+name))
        # All simulator rows are snapshotted consistently; future live entries remain untouched.
        if not (output/'paper_snapshot.sqlite3').exists():
            with sqlite3.connect(output/'paper_snapshot.sqlite3') as backup: paper.backup(backup)
        render(review,output)
        return review,focus,dataset
    finally:
        for db in (paper,history,research): db.close()


def render(review,output):
    body=['<!doctype html><html><meta charset="utf-8"><title>Post-update loss review</title>',
          '<style>body{font:16px system-ui;background:#0b131d;color:#eef5ff;max-width:1080px;margin:40px auto;padding:20px}section{border-top:1px solid #3a4b61;margin-top:32px;padding-top:20px}table{border-collapse:collapse;width:100%;font-size:13px}td,th{padding:8px;border-bottom:1px solid #304055;text-align:left}svg{width:100%;margin:20px 0}p{line-height:1.6}small{color:#bccbe0}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;line-height:1.5}</style>',
          '<h1>Every post-update loss in the 9 AM report</h1>',
          f'<p>Update activated {local(review["change"]["at"])}. {review["post_change_trades"]} settled trades after the update: '
          f'{review["loss_count"]} losses totaling ${review["gross_losses"]:.2f}; net result including wins ${review["post_change_pnl"]:.2f}.</p>',
          '<p>The saved chat describes the change as adding an 80% probability + 3-cent estimated edge rule, three-venue inputs and recency weighting. '
          'The new auxiliary learner was still collecting data; live microstructure was recorded but did not yet change the model probability.</p>',
          '<p>The fresh-price check, replayed at all ten recorded entry times, rejects both losses and passes all eight winners. '
          'The threshold was introduced after reviewing these losses; this is a hindsight diagnostic, not a forward profit result. '
          'Once a market fails the adverse-price check, a persistent veto prevents a later minute from re-entering that same market.</p>']
    for loss in review['losses']:
        o,f,g=loss['order'],loss['forecast'],loss['price_guard_replay']
        a=loss['historical_analogues']
        body += [f'<section><h2>{html.escape(o["ticker"])}</h2><p>{loss["entry_pacific"]}: '
                 f'{o["side"].upper()} × {o["quantity"]}, {o["confidence"]:.2%} model probability, '
                 f'${o["cost"]/10000:.2f} cost. All-in per contract ${o["cost"]/10000/o["quantity"]:.2f}; '
                 f'estimated edge {o["edge"]:.2%}. Official outcome {loss["official_outcome"].upper()}, '
                 f'BRTI average {loss["official_settlement_index_average"]:,.2f} versus target {loss["strike"]:,.2f}. '
                 f'Realized loss ${loss["pnl"]:.2f}.</p>', chart(loss['candles'],loss['strike'],o['opened_at'],o['side']),
                 f'<p>Prediction cutoff {local(f["forecast_cutoff"])}; purchase {o["opened_at"]-f["forecast_created_at"]:.1f}s after prediction creation. '
                 f'The observed chosen-side cushion changed from {g.get("initial_cushion_bps",0):.2f} to {g.get("current_cushion_bps",0):.2f} basis points. '
                 f'Entry recheck: {html.escape(g["reason"])}.</p>',
                 '<p>The entry book passed the configured value checks. The saved price path subsequently crossed the target; the forecast reversed later, '
                 'but the one-entry, hold-to-settlement policy kept the original position. This is an observed sequence, not proof of a specific news cause.</p>',
                 f'<p>{a["count"]} nearest earlier, same-horizon contracts: continuing the current side won {a["same_current_side_wins"]} '
                 f'({a["same_current_side_accuracy"]:.1%}), and {a["reversal_outcomes"]} reversed. Correct directions below are known after settlement; '
                 'they do not imply that the opposite purchase had positive value at the time.</p><table><tr><th>Historical contract</th><th>Decision, Pacific</th><th>Current side</th><th>Correct direction after settlement</th></tr>']
        for row in a['top_matches']:
            body.append('<tr>'+''.join('<td>'+html.escape(str(row[k]))+'</td>' for k in
                                      ('historical_ticker','decision_pacific','current_side','correct_direction_ex_post'))+'</tr>')
        body.append('</table></section>')
    if review.get('earlier_negative_pnl_entries'):
        body.append('<section><h2>Earlier negative results, before the 3:31 AM update</h2><p>'
                    'These entries are separated by the actual strategy-change timestamp. The report counts winning settlements by payout; '
                    'one additional winning settlement still lost about two cents after costs.</p><table>'
                    '<tr><th>Entry time, Pacific</th><th>Side</th><th>Model estimate</th><th>Estimated edge after costs</th><th>Net result</th></tr>')
        for o in review['earlier_negative_pnl_entries']:
            body.append(f'<tr><td>{html.escape(o["entry_pacific"])}</td><td>{o["side"].upper()}</td>'
                        f'<td>{o["confidence"]:.2%}</td><td>{o["edge"]:.2%}</td><td>${o["pnl"]:.2f}</td></tr>')
        body.append('</table><p>The 11:57 PM cost loss and 2:04 AM entry failed the current 3-cent estimated edge rule at their '
                    'recorded probabilities and prices. The 2:28 AM entry had positive estimated edge but the wrong direction. '
                    'All three predate the reviewed update; pre-update tick data was not recorded, so no fresh-price replay is invented.</p></section>')
    training_path=output/'comparison.json'
    if training_path.exists():
        training=json.loads(training_path.read_text(encoding='utf-8'))
        body.append('<section><h2>Retraining comparison</h2><pre>'+html.escape(json.dumps(training,indent=2))+'</pre></section>')
    body.append('<section><h2>Limits</h2><p>'+' '.join(review['limitations'])+'</p><p>Coinbase candles illustrate the path; official BRTI averages determine settlement. '
                'The index feed was not connected. No historical contract-quote profits were invented.</p></section></html>')
    (output/'review.html').write_text(''.join(body),encoding='utf-8')


def research_dataset(dataset, change_at):
    keep=np.flatnonzero(dataset.ends < change_at - 900)
    return Dataset(dataset.X[keep],dataset.y[keep],dataset.cutoffs[keep],dataset.ends[keep],
                   [dataset.tickers[i] for i in keep],dataset.skipped,0)


def compare(root,output,dataset,review,focus):
    """One comparison on natural-frequency, purged later data; no P&L claim."""
    ds=research_dataset(dataset,review['change']['at'])
    tr,ca,te=chronological_split(ds)
    model=json.loads((output/'research/model.json').read_text(encoding='utf-8'))
    plan=json.loads((output/'research/training_plan.json').read_text(encoding='utf-8'))
    baseline_spec=next(s for s in plan['candidates'] if s['name']=='recent_weighted_regime_depth2')
    p=probabilities(model,ds.X[te]); y=ds.y[te]
    baseline=model if model['algorithm']==baseline_spec['name'] else fit_calibrated(baseline_spec,ds,tr,ca)
    bp=probabilities(baseline,ds.X[te])
    def metrics(pred):
        seen=set();first=[]
        for j,i in enumerate(te):
            if max(pred[j],1-pred[j])>=.8 and ds.tickers[i] not in seen:
                seen.add(ds.tickers[i]);first.append(j)
        return {'brier_score':float(np.mean((pred-y)**2)), 'accuracy':float(np.mean((pred>=.5)==y)),
                'minute_forecasts':len(y),'distinct_contracts':len(set(ds.tickers[i] for i in te)),
                'first_80pct_signals':len(first),
                'first_80pct_accuracy':float(np.mean((pred[first]>=.5)==y[first])) if first else None,
                'first_80pct_mean_confidence':float(np.maximum(pred[first],1-pred[first]).mean()) if first else None}
    matched=similarities(focus,ds.X[te])>=.5
    candidate,incumbent=metrics(p),metrics(bp)
    gain=incumbent['brier_score']-candidate['brier_score']
    focused_candidate=float(np.mean((p[matched]-y[matched])**2)) if matched.any() else None
    focused_baseline=float(np.mean((bp[matched]-y[matched])**2)) if matched.any() else None
    report={'selected':model['algorithm'],'baseline_specification':baseline_spec['name'],
            'candidate':candidate,'baseline':incumbent,'brier_improvement':gain,
            'focused_test_forecasts':int(matched.sum()),
            'focused_test_contracts':len(set(ds.tickers[te[j]] for j in np.flatnonzero(matched))),
            'focused_candidate_brier':focused_candidate,
            'focused_baseline_brier':focused_baseline,
            'release_focus_weights':bool('loss_focus' in model['algorithm'] and gain>0
                                         and focused_candidate is not None and focused_candidate<focused_baseline),
            'release_rule':'Selected on earlier walk-forward Brier score, then must improve overall and focused later-test Brier scores',
            'reviewed_losses_excluded_from_fit_calibration_and_test':True,
            'independent_validation':False,
            'limitations':['Focus was defined after observing the reviewed losses. Historical dates were used in previous experiments.',
                           'Natural-frequency calibration and final scoring are unweighted.',
                           'No historical executable prices; these scores do not measure profit.',
                           'Forward results are required; neither this fit nor the guard guarantees avoiding future losses.']}
    for loss in review['losses']:
        x=np.array(loss['forecast']['feature_snapshot'])
        loss['research_retrained_p_yes']=float(probabilities(model,x)[0])
    write_json(output/'comparison.json',report)
    write_json(output/'audit.json',review)
    render(review,output)
    return report,model


def publish(root,output,dataset,review,focus):
    comparison,model=compare(root,output,dataset,review,focus)
    if not comparison['release_focus_weights']:
        write_json(root/'artifacts/researched_loss_focus.json',focus)
        comparison['publication']='Focused weights retained for research; incumbent weights preserved. Fresh-price guard is a separate code change.'
        write_json(output/'comparison.json',comparison);render(review,output)
        return comparison
    write_json(root/'artifacts/loss_focus.json',focus)
    from .minute_training import refit_for_deployment
    deployment_dir=output/'deployment'
    shutil.copytree(output/'research',deployment_dir,dirs_exist_ok=True)
    deployed=refit_for_deployment(dataset,model,deployment_dir)
    deployed['loss_review']={'source':str(output/'audit.json'), 'researched_after_losses':True,
                            'known_loss_tickers':focus['metadata']['seed_tickers'],
                            'requires_forward_validation':True,
                            'entry_guard':'Live price recheck with persistent adverse-move veto'}
    deployed['model_id']=model_hash(deployed)
    write_json(deployment_dir/'deployment_model.json',deployed)
    active_path=root/'artifacts/minute_model.json'
    previous=json.loads(active_path.read_text(encoding='utf-8'))
    archive=root/'artifacts/previous'/previous['model_id']
    archive.mkdir(parents=True,exist_ok=True)
    if not (archive/'minute_model.json').exists(): shutil.copy2(active_path,archive/'minute_model.json')
    if not (archive/'minute_updates').exists(): shutil.copytree(root/'artifacts/minute_updates',archive/'minute_updates')
    for source in deployment_dir.iterdir():
        if source.is_file():
            destination=root/'artifacts/minute_updates'/source.name
            temporary=destination.with_suffix(destination.suffix+'.publishing')
            shutil.copy2(source,temporary);temporary.replace(destination)
    write_json(active_path,deployed)
    comparison.update(publication='Published separately refitted deployment weights; research metrics do not apply to the newer live fit',
                      previous_model_id=previous['model_id'],deployment_model_id=deployed['model_id'])
    write_json(output/'comparison.json',comparison);render(review,output)
    return comparison


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--train',action='store_true')
    parser.add_argument('--publish',action='store_true')
    parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parent.parent)
    args=parser.parse_args();output=args.root/'data/reports/loss-review-2026-11-25'
    if args.publish:
        review=json.loads((output/'audit.json').read_text(encoding='utf-8'))
        focus=json.loads((output/'proposed_focus.json').read_text(encoding='utf-8'))
        result=publish(args.root,output,load_dataset(args.root),review,focus)
        print(json.dumps(result,indent=2),flush=True)
        return
    review,focus,dataset=audit(args.root,output)
    print(json.dumps({k:review[k] for k in ('post_change_trades','post_change_pnl','loss_count','gross_losses')}),flush=True)
    if args.train:
        # Keep reviewed outcomes outside research fitting and final evaluation.
        ds=research_dataset(dataset,review['change']['at'])
        model=train(ds,output/'research',.8,pattern_focus=focus)
        print('Selected:',model['algorithm'],flush=True)
        print('Review:',output/'review.html',flush=True)


if __name__=='__main__': main()
