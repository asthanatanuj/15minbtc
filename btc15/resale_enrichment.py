"""Matched offline resale comparisons using only previously available BTC inputs."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import time

import joblib
import numpy as np
from scipy.special import ndtr
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .features import FEATURE_NAMES, SCHEMA
from .resale_check import read_rows, summarize
from .resale_train import FEATURES, build_samples, chronological_parts, forecast_metrics, predict_bid, resale_policy
from .settlement_research import average_moments


EXTRA_FEATURES = ['index_distance_bps','index_distance_vol','index_probability','index_probability_minus_mid',
                  'volatility_bps','index_coinbase_basis_bps','book_imbalance','microprice_bps',
                  'coinbase_spread_bps','log_depth_usd']
for horizon in (10,30,60):
    EXTRA_FEATURES.extend([f'index_return_{horizon}',f'index_history_{horizon}',
                           f'trade_pressure_{horizon}',f'coinbase_return_{horizon}'])


class ContextReader:
    def __init__(self, path):
        self.database = sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)
        self.database.row_factory = sqlite3.Row

    def latest(self, source, event_before, known_at):
        row = self.database.execute('SELECT payload FROM samples WHERE source=? AND event_at>=? AND event_at<=? '
                                    'AND available_at<=? ORDER BY event_at DESC,available_at DESC LIMIT 1',
                                    (source,event_before-5,event_before,known_at)).fetchone()
        return json.loads(row['payload']) if row else None

    def context(self, sample, forecast):
        decision = sample['decision_at']
        if (forecast is None or forecast.get('feature_schema')!=SCHEMA
                or forecast.get('forecast_created_at',float('inf'))>decision
                or forecast.get('forecast_cutoff')!=sample['cutoff']):
            raise ValueError('missing_causal_forecast_metadata')
        target = forecast.get('target')
        vector = forecast.get('feature_snapshot',[])
        if not target or len(vector)!=len(FEATURE_NAMES):
            raise ValueError('missing_target_or_volatility')
        sigma = float(vector[FEATURE_NAMES.index('volatility_59_bps')])
        index = self.latest('brti',decision,decision)
        micro = self.latest('coinbase_micro',decision,decision)
        if not index or not micro:
            raise ValueError('missing_fresh_index_or_microstructure')
        if any(micro.get(f'coverage_{horizon}s')!=1 for horizon in (10,30,60)):
            raise ValueError('incomplete_trade_flow')
        spot, mid = float(index['value']),float(micro['mid'])
        remaining = sample['close_time']-decision
        if sigma<=0 or remaining<=60 or target<=0 or spot<=0 or mid<=0:
            raise ValueError('invalid_index_context')
        mean,variance = average_moments(spot,spot*sigma/10000/math.sqrt(60),remaining)
        score = (mean-target)/math.sqrt(variance)
        context = dict(distance=math.log(spot/target)*10000,score=score,p=float(ndtr(score)),sigma=sigma,
                       basis=math.log(spot/mid)*10000,micro=micro,returns={})
        for horizon in (10,30,60):
            previous = self.latest('brti',decision-horizon,decision)
            context['returns'][horizon] = (math.log(spot/float(previous['value']))*10000,1) if previous else (0,0)
        return context


def extend_features(sample, context):
    sign = 1 if sample['side']=='yes' else -1
    probability = context['p'] if sign==1 else 1-context['p']
    micro = context['micro']
    extra = [sign*context['distance'],sign*context['score'],probability,probability-sample['features'][3],
             context['sigma'],sign*context['basis'],sign*micro['book_imbalance_10'],
             sign*micro['microprice_offset_bps'],micro['spread_bps'],
             math.log1p(micro['bid_depth_10_usd']+micro['ask_depth_10_usd'])]
    for horizon in (10,30,60):
        change,available = context['returns'][horizon]
        extra.extend([sign*change,available,sign*micro[f'flow_imbalance_{horizon}s'],sign*micro[f'return_{horizon}s_bps']])
    if not np.isfinite(extra).all():
        raise ValueError('nonfinite_context')
    return dict(sample,features=sample['features']+extra)


def fixed_models():
    return dict(unchanged_bid=None,ridge=make_pipeline(StandardScaler(),Ridge(alpha=10)),
                small_boosting=HistGradientBoostingRegressor(max_iter=100,max_depth=3,min_samples_leaf=40,
                                                            l2_regularization=1,early_stopping=False,random_state=17))


def execution_result(rows, predictions):
    result = resale_policy(rows,predictions)
    dates = sorted({datetime.fromtimestamp(row['decision_at'],timezone.utc).strftime('%Y-%m-%d') for row in rows})
    by_day = {date:summarize([trade for trade in result['trades']
                              if datetime.fromtimestamp(trade['entry_at'],timezone.utc).strftime('%Y-%m-%d')==date])
              for date in dates}
    return dict(metrics=forecast_metrics(rows,predictions),summary=result['summary'],daily=by_day,
                trades=result['trades'])


def validation_score(regular, slower):
    summary = regular['summary']
    days = regular['daily']
    qualifies = (summary['markets']>=20 and len(days)>=2
                 and summary['net_if_all_missing_lose_stake']>0
                 and slower['summary']['net_if_all_missing_lose_stake']>0
                 and all(day['net_if_all_missing_lose_stake']>=0 for day in days.values()))
    return summary['net_if_all_missing_lose_stake'] if qualifies else float('-inf')


def run(root, source):
    source_report = json.loads((source/'report.json').read_text())
    as_of = source_report['data_cutoff']
    signals = read_rows(root/'data/quote_audit.sqlite3',
                        'SELECT * FROM signals WHERE observed_at<=? ORDER BY observed_at,id',(as_of-90,))
    quotes = read_rows(root/'data/lead.sqlite3',
                       'SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at,quote_at',
                       (signals[0]['observed_at']-70,as_of))
    books = defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    forecasts = {}
    for record in read_rows(root/'data/paper.sqlite3','SELECT ticker,cutoff,details FROM minute_forecasts'):
        forecast = json.loads(record['details'])
        forecasts[(record['ticker'],record['cutoff'])] = forecast
    rows,build_skips = build_samples(signals,books)
    contexts,failures = {},Counter()
    reader = ContextReader(root/'data/research.sqlite3')
    try:
        for sample in rows:
            if sample['signal_id'] in contexts:
                continue
            try:
                contexts[sample['signal_id']] = reader.context(sample,forecasts.get((sample['ticker'],sample['cutoff'])))
            except ValueError as exc:
                contexts[sample['signal_id']] = None
                failures[str(exc)] += 1
    finally:
        reader.database.close()
    matched = [sample for sample in rows if contexts[sample['signal_id']] is not None]
    training,validation,testing = chronological_parts(matched,keep_missing=True)
    slow,slow_skips = build_samples(signals,books,entry_delay=15)
    slow_by_key = {(sample['ticker'],sample['cutoff'],sample['side']):sample for sample in slow}
    slow_parts = [[slow_by_key[(sample['ticker'],sample['cutoff'],sample['side'])] for sample in partition
                   if (sample['ticker'],sample['cutoff'],sample['side']) in slow_by_key]
                  for partition in (validation,testing)]
    results,models = {},{}
    chosen,chosen_score = 'unchanged_bid',0
    with threadpool_limits(limits=1):
        for variant in ('price_only','with_btc_flow'):
            transform = (lambda row:extend_features(row,contexts[row['signal_id']])) if variant=='with_btc_flow' else (lambda row:row)
            parts = [[transform(sample) for sample in partition] for partition in (training,validation,testing)]
            slower = [[transform(sample) for sample in partition] for partition in slow_parts]
            known = [sample for sample in parts[0] if sample['target_bid'] is not None]
            matrix = np.asarray([sample['features'] for sample in known])
            target = np.asarray([sample['target_bid']-sample['features'][0] for sample in known])
            counts = Counter(sample['ticker'] for sample in known)
            weights = np.asarray([1/counts[sample['ticker']] for sample in known]);weights *= len(weights)/weights.sum()
            for name,model in fixed_models().items():
                if variant=='with_btc_flow' and model is None:
                    continue
                if model is not None:
                    model.fit(matrix,target,**({'ridge__sample_weight':weights} if name=='ridge' else {'sample_weight':weights}))
                key = name if model is None else variant+'_'+name
                models[key] = model
                regular = execution_result(parts[1],predict_bid(model,parts[1]))
                stress = execution_result(slower[0],predict_bid(model,slower[0]))
                score = validation_score(regular,stress)
                if score>chosen_score:
                    chosen,chosen_score = key,score
                results[key] = dict(validation_5s=regular,validation_15s=stress,
                                    validation_screen_passed=score>0,
                                    historical_test_5s=execution_result(parts[2],predict_bid(model,parts[2])),
                                    historical_test_15s=execution_result(slower[1],predict_bid(model,slower[1])))
    directory = root/'artifacts/resale_enrichment_runs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    directory.mkdir(parents=True,exist_ok=False)
    report = dict(data_cutoff=as_of,source_run=str(source),created_at=time.time(),selected_by_validation=chosen,
                  research_only=True,automatic_promotion=False,feature_names=FEATURES+EXTRA_FEATURES,
                  matched_rows=len(matched),original_rows=len(rows),input_failures=dict(failures),
                  build_skips=build_skips,slow_entry_skips=slow_skips,
                  partitions={name:dict(rows=len(partition),markets=len({row['ticker'] for row in partition}),
                                       missing_labels=sum(row['target_bid'] is None for row in partition))
                              for name,partition in zip(('train','validation','historical_test'),(training,validation,testing))},
                  protocol='Identical fixed estimators, shared input-available cohort and chronological market-day partitions. '
                           'Missing exits retained in validation and test; boundary purge uses label receipt or close time. '
                           'Features require observed receipt <= decision. No queue features. Models trained on 5s delay; '
                           '15s results reuse the same fitted predictors without refitting. Existing 2c net margin, $10 budgets, '
                           '<=5c spread, Gold commission plus 1c exchange fee/contract/leg and 1c adverse slippage/leg. '
                           'Validation screen: >=20 markets, >=2 days, positive worst-missing net at both delays and '
                           'nonnegative worst-missing net each validation day. These minimum screens do not establish skill.',
                  limitations=['Previously inspected historical dates are development data, not prospective evidence.',
                               'No quote interpolation; missing exit losses/payouts remain bounded. Historical gaps cannot be repaired by modeling.',
                               'BRTI Gaussian averaging probability is a feature, not an assumption that the contract is fairly priced.',
                               'Context availability changes the cohort. Price-only and enriched models share this cohort.',
                               'No traded depth/fills or actual manual approval delays are established. No live deployment.'],
                  results=results)
    (directory/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    joblib.dump(dict(models=models,feature_names_by_model={name:FEATURES+EXTRA_FEATURES if name.startswith('with_btc_flow') else FEATURES
                                                         for name in models},data_cutoff=as_of,research_only=True),directory/'models.joblib')
    print(json.dumps(dict(output=str(directory),selected=chosen,partitions=report['partitions'],input_failures=dict(failures),
                         results={name:{phase:{key:result[phase]['summary'][key] for key in
                                              ('entries','completed','missing_exits','net','net_if_all_missing_lose_stake')}
                                        for phase in ('validation_5s','validation_15s','historical_test_5s','historical_test_15s')}
                                  for name,result in results.items()}),indent=2))
    return directory


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=Path('artifacts/resale_minute_runs/20261202T040212979026Z'))
    arguments = parser.parse_args()
    run(Path(__file__).resolve().parents[1],arguments.source)
