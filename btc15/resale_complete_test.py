"""Evaluate saved resale models on complete quote pairs in the original test period."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import time

import joblib
import numpy as np

from .resale_check import read_rows
from .resale_enrichment import ContextReader, extend_features
from .resale_train import build_samples, forecast_metrics, predict_bid, resale_policy


def run(root, directory):
    original = json.loads((root/'artifacts/resale_minute_runs/20261202T040212979026Z/report.json').read_text())
    previous = json.loads((directory/'report.json').read_text())
    artifact = joblib.load(directory/'models.joblib')
    as_of = original['data_cutoff']
    period = original['partitions']['test']
    signals = read_rows(root/'data/quote_audit.sqlite3',
                        'SELECT * FROM signals WHERE observed_at>=? AND observed_at<=? ORDER BY observed_at,id',
                        (period['first_decision'],min(period['last_decision'],as_of-90)))
    quotes = read_rows(root/'data/lead.sqlite3',
                       'SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at,quote_at',
                       (period['first_decision']-70,as_of))
    books = defaultdict(list)
    for quote in quotes:
        books[quote['ticker']].append(quote)
    rows,skipped = build_samples(signals,books)
    forecasts = {}
    for record in read_rows(root/'data/paper.sqlite3','SELECT ticker,cutoff,details FROM minute_forecasts WHERE cutoff>=? AND cutoff<=?',
                            (min(row['cutoff'] for row in signals),max(row['cutoff'] for row in signals))):
        forecasts[(record['ticker'],record['cutoff'])] = json.loads(record['details'])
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
    matched = [row for row in rows if contexts[row['signal_id']] is not None]
    if len(matched)!=previous['partitions']['historical_test']['rows']:
        raise ValueError('Reserved cohort no longer matches the saved experiment')
    complete = [row for row in matched if row['target_bid'] is not None and row['label_at']<=as_of]
    results = {}
    for name,model in artifact['models'].items():
        inputs = [extend_features(row,contexts[row['signal_id']]) for row in complete] if name.startswith('with_btc_flow') else complete
        predicted = predict_bid(model,inputs)
        metrics = forecast_metrics(inputs,predicted)
        if not np.isclose(metrics['equal_market_mse'],previous['results'][name]['historical_test_5s']['metrics']['equal_market_mse'],atol=1e-10):
            raise ValueError('Saved model or test prices do not reproduce the original forecast errors')
        policy = resale_policy(inputs,predicted)
        if policy['summary']['missing_exits']:
            raise AssertionError('Complete-pair evaluation produced a missing exit')
        results[name] = dict(metrics=metrics,summary=policy['summary'],trades=policy['trades'],funnel=policy['funnel'])
    report = dict(created_at=time.time(),source_run=str(directory),data_cutoff=as_of,reserved_period=period,
                  input_rows=len(rows),matched_input_rows=len(matched),complete_rows=len(complete),
                  complete_minutes=len({(row['ticker'],row['cutoff']) for row in complete}),
                  complete_markets=len({row['ticker'] for row in complete}),
                  excluded_missing_exit_rows=len(matched)-len(complete),input_failures=dict(failures),build_skips=skipped,
                  retrained=False,split_changed=False,model_selection_changed=False,
                  method='Original reserved chronological test period; fixed saved models and original trading rules. '
                         'BTC/index and flow inputs retain their original receipt-time restrictions. '
                         'Filter complete entry/exit pairs before replay. No filtering by winning direction or profit. '
                         '$10 budgets, five-second entry delay, 60-75s exit, Gold fees plus 1c exchange fee/contract/leg '
                         'and 1c adverse slippage on each leg; no overlapping positions within a market.',
                  limitation='Conditional performance only where both prices were recorded; it does not estimate '
                             'profit on all real-time signals or make this previously inspected test period unseen again.',
                  results=results)
    (directory/'complete_quote_test.json').write_text(json.dumps(report,indent=2,allow_nan=False),encoding='utf-8')
    print(json.dumps({key:report[key] for key in ('complete_rows','complete_minutes','complete_markets','excluded_missing_exit_rows')}))
    for name,result in results.items():
        print(name,json.dumps({key:result['summary'][key] for key in ('entries','completed','wins','missing_exits','gross','fees','net')}))
    return report


if __name__=='__main__':
    run(Path(__file__).resolve().parents[1],Path('artifacts/resale_enrichment_runs/20261202T041559218214Z'))
