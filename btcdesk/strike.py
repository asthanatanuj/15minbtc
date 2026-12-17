"""Live +60-second strike readings using memory-only market inputs."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

import numpy as np
from threadpoolctl import threadpool_limits

from btc15.data import Candle, PublicClient
from btc15.features import make_features, LOOKBACK_SECONDS
from btc15.multiscale import FeatureFrame
from btc15.secondary import BitstampClient, BitfinexClient
from btc15.strike_minute import (CallFeedback, load_bundle, raw_window_features,
                                 feature_row, pressure_probability, probability)


class StrikeReader:
    def __init__(self,source,state):
        self.source=Path(source)
        self.bundle=load_bundle(source)
        self.feedback=CallFeedback(Path(state)/'strike-minute-feedback.sqlite3')
        self.clients=[PublicClient(timeout=4,retries=1),BitstampClient(timeout=4,retries=1),BitfinexClient(timeout=4,retries=1)]
        self.last_context=None
        self.frames=None
        self.legacy=json.loads((self.source/'artifacts/minute_model.json').read_text()) if (self.source/'artifacts/minute_model.json').is_file() else None

    def context(self,cutoff):
        if cutoff==self.last_context:
            return self.frames
        result=[]
        for i,(client,name) in enumerate(zip(self.clients,('history','bitstamp','bitfinex'))):
            start=cutoff-(LOOKBACK_SECONDS if i==0 else 3*3600)
            if client._context is None:
                client._context={}
                path=self.source/f'data/{name}.sqlite3'
                if path.is_file():
                    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                        rows=db.execute('SELECT time,open,high,low,close,volume FROM candles WHERE time>=? AND time<?',(start,cutoff))
                        client._context.update({row[0]:Candle(*row) for row in rows})
            try:
                values={c.time:c for c in client.context_candles(start,cutoff)}
                frame=FeatureFrame(values)
                frame.before(cutoff,cutoff-start)
                result.append(values)
            except (ValueError,OSError):
                if i==0:
                    raise ValueError('Waiting for complete Coinbase minute context')
                result.append(None)
        self.last_context=cutoff
        self.frames=result
        return result

    def read(self,quote,buckets,now=None):
        live=now is None
        now=time.time() if now is None else now
        finished=[k for k in buckets if k+5<=now]
        if not finished:
            raise ValueError('Waiting for completed Coinbase chart candles')
        opened=max(finished)
        spot=float(buckets[opened][3])
        self.feedback.observe(now,spot,opened+5)
        if now-(opened+5)>10:
            raise ValueError('Waiting for a fresh Coinbase chart price')
        ticker=quote.get('ticker')
        strike=quote.get('strike')
        close=quote.get('close_time') or 0
        if quote.get('stale') or not ticker or not strike or now>=close:
            raise ValueError('Waiting for a fresh active strike')
        existing=self.feedback.current(ticker,now)
        legacy_p=None
        if existing is None:
            if now+60>close:
                raise ValueError('Waiting for the next contract with a full minute remaining')
            cutoff=int(now//60)*60
            cb,bs,bf=self.context(cutoff)
            base=make_features(cb,cutoff,strike,int(close)-cutoff,bs,bf)
            # Public context fetches can take time. Create the call only with a fresh chart snapshot.
            issued=time.time() if live else now
            if issued-now>5 or issued>=cutoff+60:
                raise ValueError('Context ready; waiting for the next fresh chart update')
            raw=raw_window_features(buckets,now)
            with threadpool_limits(limits=2):
                pressure=float(pressure_probability(self.bundle['pressure_classifier'],raw)[0])
                row=feature_row(base,spot,strike,issued,cutoff,close,bs is not None,raw,pressure)
                p=float(probability(self.bundle,row)[0])
                if self.legacy:
                    from btc15.model import predict
                    try:
                        legacy_p=float(predict(self.legacy,base))
                    except (ValueError,KeyError):
                        pass
            existing=self.feedback.issue(ticker,self.bundle['model_id'],issued,strike,spot,p,row)
            self.legacy_p=legacy_p
        p=existing['p_up']
        return dict(state='ready',ticker=ticker,strike=existing['strike'],spot=existing['spot'],
            current_spot=spot,created_at=existing['created_at'],due_at=existing['due_at'],
            close_time=close,p_up=p,p_down=1-p,side=existing['side'],confidence=max(p,1-p),
            model_id=self.bundle['model_id'],target='Coinbase price relative to strike at call +60s',
            feedback=self.feedback.status(),legacy_p_yes=getattr(self,'legacy_p',None),
            historical_test=self.bundle['test'],model_age_days=(now-self.bundle['latest_data_end'])/86400)

    def close(self):
        for client in self.clients:
            client.session.close()
