"""Display-only saved resale forecasts; reads local databases without trading."""
from bisect import bisect_right
import json
from pathlib import Path
import time

import joblib

from .resale_check import read_rows, valid_quote
from .resale_enrichment import ContextReader, EXTRA_FEATURES, extend_features
from .resale_opportunities import WINNER_RUN, round_trip
from .resale_train import FEATURES, features, predict_bid


MODEL_NAME = 'with_btc_flow_small_boosting'


def display_state(snapshot, now):
    """Never present a stale or future-dated snapshot as an active forecast."""
    if not snapshot or snapshot.get('error'):
        return False, snapshot.get('error','Waiting for inputs') if snapshot else 'Waiting for inputs'
    if now < snapshot['decision_at']:
        return False, 'Forecast timestamp is ahead of this clock'
    if now >= min(snapshot['decision_at']+90, snapshot['close_time']):
        return False, 'Forecast expired; waiting for a new complete minute snapshot'
    age=snapshot.get('quote_age',float('inf'))+now-snapshot.get('checked_at',now)
    if age > 10 or age < 0:
        return False, 'Current quote unavailable or stale; projections retained as history'
    return True, 'Experimental forecast · not a validated probability or buy signal'


class ProjectionReader:
    def __init__(self, root):
        self.root = Path(root)
        artifact = joblib.load(self.root/WINNER_RUN/'models.joblib')
        if artifact['feature_names_by_model'][MODEL_NAME] != FEATURES+EXTRA_FEATURES:
            raise ValueError('Saved resale model feature schema mismatch')
        self.model = artifact['models'][MODEL_NAME]
        self.cache = None
        self.context = ContextReader(self.root/'data/research.sqlite3')

    def close(self):
        self.context.database.close()

    def read(self, now=None):
        now = time.time() if now is None else now
        records = read_rows(self.root/'data/quote_audit.sqlite3',
                            'SELECT * FROM signals WHERE observed_at>=? AND observed_at<=? '
                            'ORDER BY observed_at DESC,id DESC LIMIT 1', (now-90,now))
        if not records:
            raise ValueError('Waiting for a recent recorded minute forecast')
        signal = records[0]
        if signal['observed_at']+90 >= signal['close_time']:
            raise ValueError('Too near expiry for the trained resale horizon; waiting for next contract')
        book = read_rows(self.root/'data/lead.sqlite3',
                         'SELECT * FROM quotes WHERE ticker=? AND received_at>=? AND received_at<=? '
                         'ORDER BY received_at,quote_at', (signal['ticker'],signal['observed_at']-75,now))
        if self.cache is None or self.cache['signal_id'] != signal['id']:
            decision = signal['observed_at']
            times = [q['received_at'] for q in book]
            known = book[:bisect_right(times,decision)]
            times = times[:len(known)]
            recorded = read_rows(self.root/'data/paper.sqlite3',
                                 'SELECT details FROM minute_forecasts WHERE ticker=? AND cutoff=?',
                                 (signal['ticker'],signal['cutoff']))
            forecast = json.loads(recorded[0]['details']) if recorded else None
            sample = dict(signal_id=signal['id'],ticker=signal['ticker'],cutoff=signal['cutoff'],
                          decision_at=decision,close_time=signal['close_time'])
            context = self.context.context(sample,forecast)
            inputs = []
            for side in ('yes','no'):
                vector = features(signal,side,known,times)
                if vector is None:
                    raise ValueError('No fresh quote known at the recorded forecast time')
                inputs.append(extend_features(dict(sample,side=side,features=vector),context))
            from threadpoolctl import threadpool_limits
            with threadpool_limits(limits=1):
                predicted = predict_bid(self.model,inputs)
            outcomes = []
            for sample,bid in zip(inputs,predicted):
                start_bid,ask=sample['features'][:2]
                costs=round_trip(ask,float(bid)) if ask+.01<1 else None
                outcomes.append(dict(side=sample['side'],bid_at_forecast=start_bid,ask_at_forecast=ask,
                                     predicted_bid=float(bid),change_cents=100*(float(bid)-start_bid),
                                     expected_net=costs['net'] if costs and costs['exit_economical'] else None))
            self.cache=dict(signal_id=signal['id'],ticker=signal['ticker'],decision_at=decision,
                            close_time=signal['close_time'],outcomes=outcomes,model_name=MODEL_NAME,
                            horizon_start=decision+65,horizon_end=decision+90)
        latest = book[-1] if book else None
        result = dict(self.cache,checked_at=now,
                      quote_age=now-latest['quote_at'] if latest and valid_quote(latest) else float('inf'))
        result['outcomes']=[dict(row,current_bid=latest[row['side']+'_bid'] if latest and valid_quote(latest) else None)
                            for row in self.cache['outcomes']]
        return result


if __name__=='__main__':
    reader=ProjectionReader(Path(__file__).resolve().parents[1])
    try:
        print(json.dumps(reader.read(),indent=2))
    finally:
        reader.close()
