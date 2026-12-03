"""Read-only inference on current recorded contract quotes."""
import json
from pathlib import Path
import time
import joblib
import numpy as np
from threadpoolctl import threadpool_limits
from .contract_direction import CLASS_NAMES, NAMES, POINTER, probabilities
from .resale_check import read_rows, valid_quote
from .resale_enrichment import ContextReader, extend_features
from .resale_opportunities import round_trip
from .resale_train import features


class DirectionReader:
    def __init__(self,root):
        self.root=Path(root)
        pointer=json.loads((self.root/POINTER).read_text())
        self.artifact=joblib.load(self.root/pointer['path'])
        if self.artifact['feature_names']!=NAMES:
            raise ValueError('Direction feature schema mismatch')
        self.context=ContextReader(self.root/'data/research.sqlite3')

    def close(self):
        self.context.database.close()

    def read(self,now=None):
        now=time.time() if now is None else now
        latest=read_rows(self.root/'data/lead.sqlite3',
            'SELECT * FROM quotes WHERE received_at>=? AND received_at<=? ORDER BY received_at DESC LIMIT 1',(now-10,now))
        if not latest or not valid_quote(latest[0]) or now-latest[0]['quote_at']>5:
            raise ValueError('Waiting for a fresh contract quote')
        quote=latest[0];decision=quote['received_at'];ticker=quote['ticker']
        records=read_rows(self.root/'data/paper.sqlite3',
            'SELECT details FROM minute_forecasts WHERE ticker=? AND cutoff<=? AND cutoff>=? ORDER BY cutoff DESC LIMIT 3',
            (ticker,decision,decision-120))
        known=[json.loads(r['details']) for r in records]
        known=[f for f in known if 0<=decision-f['forecast_created_at']<=60]
        if not known:
            raise ValueError('Waiting for fresh BTC/index forecast inputs')
        forecast=max(known,key=lambda f:f['forecast_created_at']);close=forecast['close_time']
        sample=dict(ticker=ticker,decision_at=decision,close_time=close,cutoff=forecast['forecast_cutoff'])
        if close-decision<=130:
            raise ValueError('Less than two minutes remain; waiting for next contract')
        context=self.context.context(sample,forecast)
        book=read_rows(self.root/'data/lead.sqlite3',
            'SELECT * FROM quotes WHERE ticker=? AND received_at>=? AND received_at<=? ORDER BY received_at',
            (ticker,decision-75,decision))
        times=[q['received_at'] for q in book]
        signal=dict(observed_at=decision,side='yes',confidence=forecast['p_yes'],close_time=close)
        outcomes=[]
        with threadpool_limits(limits=1):
            for side in ('yes','no'):
                vector=features(signal,side,book,times)
                if vector is None:
                    raise ValueError('Decision quote incomplete')
                extended=extend_features(dict(sample,side=side,features=vector),context)['features']+[1,1,0]
                x=np.asarray([extended])
                for hold,models in self.artifact['models'].items():
                    if decision+hold+10>=close:
                        outcomes.append(dict(side=side,horizon=hold,unavailable=True));continue
                    p=probabilities(models['classifier'],x,models['temperature'])[0]
                    bid=float(np.clip(vector[0]+models['movement'].predict(x)[0],0,1))
                    costs=round_trip(vector[1],bid) if vector[1]+.01<1 else None
                    outcomes.append(dict(side=side,horizon=hold,direction=CLASS_NAMES[int(p.argmax())],
                        probability=float(p.max()),probabilities=dict(zip(CLASS_NAMES,map(float,p))),
                        current_bid=vector[0],current_ask=vector[1],predicted_bid=bid,change_cents=100*(bid-vector[0]),
                        estimated_net=costs['net'] if costs and costs['exit_economical'] else None,
                        test=models['test'],selected_training=models['selected']))
        return dict(ticker=ticker,decision_at=decision,quote_at=quote['quote_at'],checked_at=now,
                    close_time=close,outcomes=outcomes,features=dict(zip(NAMES,extended)),report=self.artifact['report'])


def fresh(snapshot,now):
    return bool(snapshot and not snapshot.get('error') and 0<=now-snapshot['quote_at']<=10
                and now<snapshot['close_time'] and 0<=now-snapshot['decision_at']<=10)
