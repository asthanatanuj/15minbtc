"""Offline trainer for the bid 60 seconds after a delayed hypothetical entry.

Run explicitly: python -B -m btc15.resale_train
Reads existing public-quote databases only. No network, deployment or live orders.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .fees import GOLD, SOURCE, fee_total, sized_order
from .resale_check import first_quote, read_rows, summarize, valid_quote


FEATURES = ['bid', 'ask', 'spread', 'midpoint', 'opposite_bid', 'opposite_ask',
            'seconds_left_scaled', 'settlement_probability', 'probability_minus_midpoint',
            'mid_change_10s', 'spread_change_10s', 'history_10s',
            'mid_change_30s', 'spread_change_30s', 'history_30s',
            'mid_change_60s', 'spread_change_60s', 'history_60s']
SCHEMA = 'btc15-resale-bid-60s-v1'


def features(signal, side, quotes, times):
    decision = signal['observed_at']
    position = bisect_right(times, decision)-1
    if position<0:
        return None
    quote = quotes[position]
    if not valid_quote(quote) or not 0<=decision-quote['received_at']<=5:
        return None
    bid, ask = quote[side+'_bid'], quote[side+'_ask']
    opposite = 'no' if side=='yes' else 'yes'
    probability_yes = signal['confidence'] if signal['side']=='yes' else 1-signal['confidence']
    probability = probability_yes if side=='yes' else 1-probability_yes
    midpoint = (bid+ask)/2
    vector = [bid, ask, ask-bid, midpoint, quote[opposite+'_bid'], quote[opposite+'_ask'],
              (signal['close_time']-decision)/900, probability, probability-midpoint]
    for horizon in (10,30,60):
        earlier = bisect_right(times,decision-horizon)-1
        previous = quotes[earlier] if earlier>=0 else None
        if previous and valid_quote(previous) and 0<=decision-horizon-previous['received_at']<=5:
            old_bid, old_ask = previous[side+'_bid'], previous[side+'_ask']
            vector.extend([midpoint-(old_bid+old_ask)/2, ask-bid-(old_ask-old_bid), 1])
        else:
            vector.extend([0,0,0])
    return vector


def build_samples(signals, books, *, entry_delay=5):
    if entry_delay not in (5,15):
        raise ValueError('Supported research delays are five and fifteen seconds')
    samples, skipped, seen = [], Counter(), set()
    for signal in signals:
        key = (signal['ticker'],signal['cutoff'])
        if key in seen:
            continue
        seen.add(key)
        decision = signal['observed_at']
        if not (signal['predicted_at']<=signal['quote_at']<=decision
                and signal['cutoff']<=decision<signal['cutoff']+60
                and 0<=decision-signal['predicted_at']<=60):
            skipped['invalid_signal_timing'] += 1
            continue
        quotes = books.get(signal['ticker'],[])
        times = [quote['received_at'] for quote in quotes]
        due = decision+entry_delay
        entry = first_quote(quotes,times,due,min(due+10,signal['cutoff']+60-1e-6,signal['close_time']-76))
        if entry is None:
            skipped['no_delayed_entry_quote'] += 1
            continue
        exit_due = entry['received_at']+60
        exit_quote = first_quote(quotes,times,exit_due,min(exit_due+15,signal['close_time']-1e-6))
        for side in ('yes','no'):
            vector = features(signal,side,quotes,times)
            if vector is None:
                skipped['no_fresh_decision_quote'] += 1
                continue
            samples.append(dict(ticker=signal['ticker'],cutoff=signal['cutoff'],decision_at=decision,
                                signal_id=signal['id'],side=side,close_time=signal['close_time'],
                                entry_at=entry['received_at'],entry_ask=entry[side+'_ask'],
                                entry_bid=entry[side+'_bid'],features=vector,
                                target_bid=exit_quote[side+'_bid'] if exit_quote else None,
                                label_at=exit_quote['received_at'] if exit_quote else None))
    return samples,dict(skipped)


def chronological_parts(samples, *, keep_missing=False):
    market_days = {sample['ticker']:datetime.fromtimestamp(sample['close_time']-900,timezone.utc).strftime('%Y-%m-%d')
                   for sample in samples}
    days = sorted(set(market_days.values()))
    if len(days)<5:
        raise ValueError('Need at least five distinct UTC market days before training')
    split_one, split_two = int(len(days)*.6),int(len(days)*.8)
    partitions = [[sample for sample in samples if market_days[sample['ticker']] in selected]
                  for selected in (days[:split_one],days[split_one:split_two],days[split_two:])]
    for index in (0,1):
        boundary = min(sample['decision_at'] for sample in partitions[index+1])-900
        partitions[index] = [sample for sample in partitions[index]
                             if (sample['label_at'] if sample['label_at'] is not None else
                                 sample['close_time'] if keep_missing else float('inf'))<boundary]
    for partition in partitions:
        if len({sample['ticker'] for sample in partition if sample['target_bid'] is not None})<10:
            raise ValueError('Need at least ten labeled markets per chronological partition after purging')
    return partitions


def predict_bid(estimator, samples):
    matrix = np.asarray([sample['features'] for sample in samples],dtype=float)
    delta = estimator.predict(matrix) if estimator is not None else np.zeros(len(samples))
    return np.clip(matrix[:,0]+delta,0,1)


def forecast_metrics(samples, predicted):
    errors = defaultdict(list)
    for sample, price in zip(samples,predicted):
        if sample['target_bid'] is not None:
            errors[sample['ticker']].append(float(price)-sample['target_bid'])
    return dict(labeled_markets=len(errors),missing_labels=sum(sample['target_bid'] is None for sample in samples),
                equal_market_mse=float(np.mean([np.mean(np.square(values)) for values in errors.values()])),
                equal_market_mae_cents=100*float(np.mean([np.mean(np.abs(values)) for values in errors.values()])))


def exit_fee(price, quantity):
    return fee_total(price,quantity,GOLD) if 0<price<1 else quantity*.01


def resale_policy(samples, predictions, *, slippage=.01):
    decisions = defaultdict(list)
    for sample, predicted in zip(samples,predictions):
        decisions[(sample['ticker'],sample['cutoff'])].append((sample,float(predicted)))
    trades, busy = [],defaultdict(float)
    funnel = Counter(total_decisions=len(decisions))
    for candidates in sorted(decisions.values(),key=lambda group:group[0][0]['decision_at']):
        if candidates[0][0]['decision_at']<busy[candidates[0][0]['ticker']]:
            funnel['blocked_position_still_open'] += 1
            continue
        choices = []
        margins = []
        gross_positive = False
        for sample, predicted in candidates:
            current_ask, current_spread = sample['features'][1],sample['features'][2]
            if current_spread>.05 or current_ask+slippage>=1:
                continue
            quantity,cost = sized_order(current_ask+slippage,10,GOLD)
            expected_exit = max(0,predicted-slippage)
            expected_net = quantity*expected_exit-exit_fee(expected_exit,quantity)-cost
            if quantity:
                margins.append(expected_net/quantity)
                gross_positive = gross_positive or predicted>current_ask
            if quantity and expected_net/quantity>=.02:
                choices.append((expected_net,sample,predicted))
        funnel['initial_gross_gain_possible'] += int(gross_positive)
        funnel['initial_positive_net_possible'] += int(bool(margins) and max(margins)>0)
        if not choices:
            if not margins:
                reason = 'blocked_spread_or_price_limits'
            elif max(margins)<=0:
                reason = 'blocked_no_predicted_profit_after_costs'
            else:
                reason = 'blocked_positive_but_below_2c_margin'
            funnel[reason] += 1
            continue
        funnel['passed_initial_checks'] += 1
        _,sample,predicted = max(choices,key=lambda candidate:candidate[0])
        ticker = sample['ticker']
        actual_ask = sample['entry_ask']
        if actual_ask+slippage>=1 or actual_ask-sample['entry_bid']>.05:
            funnel['blocked_delayed_spread_or_price'] += 1
            continue
        quantity,cost = sized_order(actual_ask+slippage,10,GOLD)
        expected_exit = max(0,predicted-slippage)
        if not quantity or (quantity*expected_exit-exit_fee(expected_exit,quantity)-cost)/quantity<.02:
            funnel['blocked_delayed_profit_recheck'] += 1
            continue
        trade = dict(ticker=ticker,side=sample['side'],signal_id=sample['signal_id'],
                     entry_at=sample['entry_at'],quantity=quantity,cost=cost,
                     predicted_exit_bid=predicted,entry_ask=actual_ask)
        if sample['target_bid'] is None:
            trade['state'] = 'missing_exit'
            busy[ticker] = sample['close_time']
        else:
            sale = max(0,sample['target_bid']-slippage)
            fees = fee_total(actual_ask+slippage,quantity,GOLD)+exit_fee(sale,quantity)
            trade.update(state='closed',exit_at=sample['label_at'],exit_bid=sample['target_bid'],
                         gross=quantity*(sample['target_bid']-actual_ask),fees=fees,
                         net=quantity*sale-exit_fee(sale,quantity)-cost)
            busy[ticker] = sample['label_at']
        trades.append(trade)
        funnel['entered'] += 1
    return dict(summary=summarize(trades),trades=trades,funnel=dict(funnel))


def train(root, *, as_of=None):
    started = time.time()
    as_of = started if as_of is None else as_of
    if not np.isfinite(as_of) or as_of>started:
        raise ValueError('Data cutoff must be a finite past timestamp')
    signals = read_rows(root/'data/quote_audit.sqlite3',
                        'SELECT * FROM signals WHERE observed_at<=? ORDER BY observed_at,id',(as_of-90,))
    if not signals:
        raise ValueError('No recorded signals')
    quotes = read_rows(root/'data/lead.sqlite3',
                       'SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at,quote_at',
                       (signals[0]['observed_at']-70,as_of))
    books = defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    samples,skipped = build_samples(signals,books)
    if not samples:
        raise ValueError('No samples with fresh, time-aligned input quotes')
    training,validation,testing = chronological_parts(samples)
    known = [sample for sample in training if sample['target_bid'] is not None]
    matrix = np.asarray([sample['features'] for sample in known],dtype=float)
    target = np.asarray([sample['target_bid']-sample['features'][0] for sample in known])
    counts = Counter(sample['ticker'] for sample in known)
    weights = np.asarray([1/counts[sample['ticker']] for sample in known]);weights *= len(weights)/sum(weights)
    candidates = dict(unchanged_bid=None,
                      ridge=make_pipeline(StandardScaler(),Ridge(alpha=10)),
                      small_boosting=HistGradientBoostingRegressor(max_iter=100,max_depth=3,min_samples_leaf=40,
                                                                  l2_regularization=1,early_stopping=False,random_state=17))
    for name,estimator in candidates.items():
        if estimator is None:
            continue
        if name=='ridge':
            estimator.fit(matrix,target,ridge__sample_weight=weights)
        else:
            estimator.fit(matrix,target,sample_weight=weights)
    validation_scores = {name:forecast_metrics(validation,predict_bid(estimator,validation))
                         for name,estimator in candidates.items()}
    selected = min(validation_scores,key=lambda name:validation_scores[name]['equal_market_mse'])
    test_scores = {name:forecast_metrics(testing,predict_bid(estimator,testing))
                   for name,estimator in candidates.items()}
    policy = resale_policy(testing,predict_bid(candidates[selected],testing))
    directory = root/'artifacts/resale_minute_runs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    directory.mkdir(parents=True,exist_ok=False)
    report = dict(schema=SCHEMA,created_at=started,data_cutoff=as_of,selected_by_validation=selected,
                  research_only=True,automatic_promotion=False,fee_profile=GOLD,fee_source=SOURCE,
                  source_signals=len(signals),source_models=sorted({signal['model_id'] for signal in signals}),
                  skipped=skipped,validation=validation_scores,test=test_scores,policy=policy['summary'],
                  partitions={name:dict(rows=len(partition),markets=len({row['ticker'] for row in partition}),
                               first_decision=min(row['decision_at'] for row in partition),
                               last_decision=max(row['decision_at'] for row in partition))
                              for name,partition in zip(('train','validation','test'),(training,validation,testing))},
                  protocol='Predict exit BID 60-75s after a 5s-delayed entry from inputs known at decision time. '
                           'Both outcomes; one observation per market/minute/outcome; deduplicated across old model versions. '
                           'Chronological UTC market-day 60/20/20 split with 15-minute boundary purge. '
                           'Fit on training only, choose by validation equal-market MSE, evaluate test once; no refit. '
                           'Test policy: $10 stakes, 2c expected net margin, <=5c spread, 1c adverse slippage per leg, '
                           'Gold commissions and 1c exchange fee/contract/leg. One position at a time per market.',
                  limitations=['Historical dates already used in earlier research; test is not new prospective evidence.',
                               'Missing resale labels are excluded from fitting, retained in trading evaluation with loss/payout bounds.',
                               'Public quotes do not establish executable depth or achieved fills; no live trading authorization.',
                               'Historical models supply recorded forward probability inputs; their versions can drift.',
                               'No automatic deployment. Zero trades or low forecast error do not establish profitability.'])
    joblib.dump(dict(schema=SCHEMA,features=FEATURES,model=candidates[selected],kind=selected,
                     target='exit_bid_minus_current_bid',data_cutoff=as_of,research_only=True),directory/'model.joblib')
    (directory/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    (directory/'test_trades.json').write_text(json.dumps(policy['trades'],indent=2,allow_nan=False),encoding='utf-8')
    print(json.dumps(dict(output=str(directory),selected=selected,test=test_scores[selected],policy=policy['summary']),indent=2))
    return directory


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--as-of',type=float,help='Optional saved Unix timestamp for a repeatable historical data cutoff')
    arguments = parser.parse_args()
    train(Path(__file__).resolve().parents[1],as_of=arguments.as_of)
