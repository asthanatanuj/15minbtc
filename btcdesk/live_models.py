"""Compact, same-contract predictions for the Live & Models page."""
from __future__ import annotations

from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

import numpy as np

from btc15.features import FEATURE_NAMES
from btc15.model import load_model, predict as deployed_prediction
from .settlement_pricing import book_mid, load as load_pricing, predict as pricing_prediction


def _loads(raw):
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def readonly(path):
    db = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def waiting(key, label, target, detail, *, model_id=None, group='BTC15 settlement'):
    return dict(key=key, label=label, target=target, state='waiting', detail=detail,
                model_id=model_id, group=group)


def probability(key, label, target, p_yes, *, model_id, detail, group='BTC15 settlement',
                as_of=None, variant=None):
    if isinstance(p_yes, bool) or not isinstance(p_yes, (int,float)) or not math.isfinite(p_yes) or not 0 <= p_yes <= 1:
        return waiting(key,label,target,'Waiting for a valid probability',model_id=model_id,group=group)
    side = 'UP' if p_yes >= .5 else 'DOWN'
    return dict(key=key,label=label,target=target,state='ready',p_yes=float(p_yes),p_no=float(1-p_yes),
                side=side,confidence=float(max(p_yes,1-p_yes)),model_id=model_id,detail=detail,
                group=group,as_of=as_of,variant=variant)


def directional(key,label,target,direction,confidence,*,model_id,detail,group,as_of=None):
    if (direction not in ('UP','DOWN') or isinstance(confidence, bool)
            or not isinstance(confidence,(int,float)) or not math.isfinite(confidence)
            or not 0 <= confidence <= 1):
        return waiting(key,label,target,'Waiting for a valid directional reading',model_id=model_id,group=group)
    return dict(key=key,label=label,target=target,state='ready',side=direction,confidence=float(confidence),
                model_id=model_id,detail=detail,group=group,as_of=as_of)


class LiveModelReader:
    """Read immutable artifacts and causally saved live inputs without exposing model arrays."""
    def __init__(self, paths):
        self.source, self.state = paths.source, paths.state
        minute_path = self.source/'artifacts/minute_model.json'
        self.deployed = load_model(minute_path) if minute_path.is_file() else None
        latest = self.source/'artifacts/settlement_pricing/20261217-through-1215-v1/model.json'
        self.retrained = load_pricing(latest) if latest.is_file() else None

    def _row(self, database, sql, params):
        path = self.state/database
        if not path.is_file():
            return None
        try:
            with closing(readonly(path)) as db:
                return db.execute(sql, params).fetchone()
        except (sqlite3.Error, OSError):
            return None

    def _case(self, ticker, now):
        if not ticker:
            return None
        row = self._row('bucko-tracker.sqlite3',
                        '''SELECT * FROM cases WHERE ticker=? AND created_at<=?
                           ORDER BY created_at DESC,id DESC LIMIT 1''',
                        (ticker, now))
        return dict(row) if row else None

    def _features(self, case):
        if not case:
            return None
        row = self._row('strike-minute-feedback.sqlite3',
                        '''SELECT feature_json FROM calls WHERE ticker=? AND model_id=?
                           AND ABS(created_at-?)<.001 LIMIT 1''',
                        (case.get('ticker'), case.get('model_id'), case.get('created_at')))
        if not row:
            return None
        try:
            values = json.loads(row['feature_json'])
            if not isinstance(values, list):
                return None
            x = np.asarray(values[:len(FEATURE_NAMES)], dtype=float)
        except (TypeError, ValueError):
            return None
        return x if x.shape == (len(FEATURE_NAMES),) and np.isfinite(x).all() else None

    def _study(self, database, source_id, name):
        if source_id is None:
            return None
        row = self._row(database, 'SELECT snapshot_json FROM signals WHERE source_id=? ORDER BY rowid DESC LIMIT 1', (source_id,))
        if not row:
            return None
        return _loads(row['snapshot_json']).get(name)

    def _trend(self, source_id):
        if source_id is None:
            return None
        row = self._row('trend-paper.sqlite3', 'SELECT payload_json FROM frozen_cases WHERE source_id=?', (source_id,))
        if not row:
            return None
        payload = _loads(row['payload_json'])
        return _loads(payload.get('snapshot_json')).get('trend_study')

    def demo(self, chart, hourly, direction, now):
        chart = chart or {}
        hourly = hourly or {}
        market = chart.get('market') or {}
        ticker = market.get('ticker', 'DEMO-BTC15')
        mid = book_mid(market)
        models = [
            probability('strike60','60-second strike','Coinbase price at call +60s',.72,
                        model_id='demo-strike',detail='Short-horizon directional call',group='Short horizon',as_of=now-8),
            probability('original','Original 15-minute model','Official BTC15 settlement',.683,
                        model_id='demo-original',detail='Original multiscale model',as_of=now-8),
            probability('nov27','November 27 model','Official BTC15 settlement',.654,
                        model_id='demo-nov27',detail='Best model in the earlier matched quote replay',as_of=now-8),
            probability('retrained','Retrained market-aware model','Official BTC15 settlement',.662,
                        model_id='demo-retrained',detail='Model, market price, strike buffer, and momentum',as_of=now-8),
            probability('settlement','Settlement model','Official BTC15 settlement',.645,
                        model_id='demo-settlement',detail='Settlement distance and volatility',as_of=now-8),
            probability('candles','Settlement + candles','Official BTC15 settlement',.438,
                        model_id='demo-candles',detail='Adds completed candle shape',as_of=now-8),
            probability('trend_control','Trend study control','Official BTC15 settlement',.618,
                        model_id='demo-trend-ctrl',detail='Prior settlement control on the trend study input',as_of=now-8),
            probability('trend_raw','Rebuilt trend · raw','Official BTC15 settlement',.651,
                        model_id='demo-trend-raw',detail='3-, 15-, and 60-minute movement',as_of=now-8,variant='raw_yes'),
            probability('trend','Rebuilt trend · calibrated','Official BTC15 settlement',.67,
                        model_id='demo-trend',detail='3-, 15-, and 60-minute movement',as_of=now-8,variant='calibrated_yes'),
            probability('market','Market midpoint','Official BTC15 settlement',mid if mid is not None else .625,
                        model_id='kalshi-book',detail='Live executable-book midpoint benchmark',group='Benchmarks',as_of=now),
            probability('hourly','One-hour direction','BTC direction to hourly close',hourly.get('p_btc_up_to_close',.673),
                        model_id='btc1h-advisor',detail=hourly.get('regime','Hourly advisor'),group='Other horizons',as_of=hourly.get('created_at', now-8)),
            directional('resale_yes_120','YES resale · 2m','Contract bid direction','UP',.64,
                        model_id='contract-resale',detail='Current 61.0¢ · predicted 64.5¢ bid',group='Other horizons',as_of=now-8),
        ]
        return dict(server_ts=now,demo=True,ticker=ticker,strike=market.get('strike'),
                    close_time=market.get('close_time'),source_call_at=now-8,
                    filters=dict(three_filter=True,context=True,full_bucko=False),models=models)

    def snapshot(self, chart, hourly, direction, *, demo=False, now=None):
        now=time.time() if now is None else now
        chart=chart or {}
        hourly=hourly or {}
        direction=direction or {}
        if demo:
            return self.demo(chart,hourly,direction,now)
        market=chart.get('market') or {}
        ticker=market.get('ticker')
        case=self._case(ticker,now)
        models=[]
        if not case:
            detail='Waiting for a saved call on the active contract'
            for key,label,target in [
                ('strike60','60-second strike','Coinbase price at call +60s'),
                ('original','Original 15-minute model','Official BTC15 settlement'),
                ('nov27','November 27 model','Official BTC15 settlement'),
                ('retrained','Retrained market-aware model','Official BTC15 settlement'),
                ('settlement','Settlement model','Official BTC15 settlement'),
                ('candles','Settlement + candles','Official BTC15 settlement'),
                ('trend_control','Trend study control','Official BTC15 settlement'),
                ('trend_raw','Rebuilt trend · raw','Official BTC15 settlement'),
                ('trend','Rebuilt trend · calibrated','Official BTC15 settlement')]:
                models.append(waiting(key,label,target,detail,group='Short horizon' if key=='strike60' else 'BTC15 settlement'))
        else:
            saved=_loads(case.get('snapshot_json'))
            models.append(probability('strike60','60-second strike','Coinbase price at call +60s',case.get('p_up'),
                model_id=case.get('model_id'),detail='Price on the called side exactly 60 seconds after the call',
                group='Short horizon',as_of=case.get('created_at')))
            x=self._features(case)
            if x is None:
                models.extend([
                    waiting('original','Original 15-minute model','Official BTC15 settlement','Matching feature snapshot unavailable'),
                    waiting('nov27','November 27 model','Official BTC15 settlement','Matching feature snapshot unavailable',
                            model_id='991cec9fa179d701'),
                    waiting('retrained','Retrained market-aware model','Official BTC15 settlement','Matching feature snapshot unavailable',
                            model_id=self.retrained['id'] if self.retrained else None)])
            else:
                if self.deployed is not None:
                    try:
                        deployed=deployed_prediction(self.deployed,x)
                        models.append(probability('original','Original 15-minute model','Official BTC15 settlement',deployed,
                            model_id=self.deployed['model_id'],detail='Deployed multiscale settlement model',as_of=case.get('created_at')))
                    except (KeyError,ValueError):
                        models.append(waiting('original','Original 15-minute model','Official BTC15 settlement',
                                              'This call horizon is unsupported',model_id=self.deployed.get('model_id')))
                else:
                    models.append(waiting('original','Original 15-minute model','Official BTC15 settlement',
                                          'Deployed minute model artifact unavailable'))
                frozen_book=saved.get('market') or {}
                mid=book_mid(frozen_book)
                close_time=frozen_book.get('close_time')
                created_at=case.get('created_at')
                remaining=((close_time-created_at)/60
                           if isinstance(close_time,(int,float)) and isinstance(created_at,(int,float)) else -1)
                if self.retrained and mid is not None and 0 < remaining <= 15 and created_at > self.retrained['frozen_at']:
                    try:
                        parent,updated=pricing_prediction(self.retrained,x,mid,remaining)
                        models.append(probability('nov27','November 27 model','Official BTC15 settlement',float(parent[0]),
                            model_id='991cec9fa179d701',detail='Best model in the earlier matched quote replay',as_of=created_at))
                        models.append(probability('retrained','Retrained market-aware model','Official BTC15 settlement',float(updated[0]),
                            model_id=self.retrained['id'],detail='November model repriced with the saved book, strike buffer, and momentum',
                            as_of=created_at))
                    except (KeyError,ValueError,TypeError):
                        models.append(waiting('nov27','November 27 model','Official BTC15 settlement',
                            'Matched quote inputs could not be scored',model_id='991cec9fa179d701'))
                        models.append(waiting('retrained','Retrained market-aware model','Official BTC15 settlement',
                            'Matched quote inputs could not be scored',model_id=self.retrained['id']))
                else:
                    models.append(waiting('nov27','November 27 model','Official BTC15 settlement',
                        'Waiting for a post-registration call with a complete saved book',model_id='991cec9fa179d701'))
                    models.append(waiting('retrained','Retrained market-aware model','Official BTC15 settlement',
                        'Waiting for a post-registration call with a complete saved book',
                        model_id=self.retrained['id'] if self.retrained else None))

            candle=self._study('candle-paper.sqlite3',case.get('id'),'candle_study') or {}
            cp=candle.get('probabilities') or {}
            models.append(probability('settlement','Settlement model','Official BTC15 settlement',cp.get('settlement'),
                model_id='71d2d9f1eaa587a3',detail='Strike distance, volatility, and time remaining',
                as_of=candle.get('captured_at')) if 'settlement' in cp else
                waiting('settlement','Settlement model','Official BTC15 settlement',candle.get('error','Waiting for matching candles'),
                        model_id='71d2d9f1eaa587a3'))
            models.append(probability('candles','Settlement + candles','Official BTC15 settlement',cp.get('candles'),
                model_id='71d2d9f1eaa587a3',detail='Settlement features plus completed candle shape',
                as_of=candle.get('captured_at')) if 'candles' in cp else
                waiting('candles','Settlement + candles','Official BTC15 settlement',candle.get('error','Waiting for matching candles'),
                        model_id='71d2d9f1eaa587a3'))
            trend=self._trend(case.get('id')) or {}
            estimates=trend.get('estimates') or {}
            models.append(probability('trend_control','Trend study control','Official BTC15 settlement',trend.get('control_yes'),
                model_id='2c20c4b5ad5bc145',detail='Prior settlement control on the trend study input',
                as_of=trend.get('captured_at')) if 'control_yes' in trend else
                waiting('trend_control','Trend study control','Official BTC15 settlement',trend.get('error','Waiting for 61 completed minutes'),
                        model_id='2c20c4b5ad5bc145'))
            for key,label,variant in [('trend_raw','Rebuilt trend · raw','raw_yes'),
                                      ('trend','Rebuilt trend · calibrated','calibrated_yes')]:
                models.append(probability(key,label,'Official BTC15 settlement',estimates.get(variant),
                    model_id='2c20c4b5ad5bc145',detail='3-, 15-, and 60-minute movement with candle and strike features',
                    as_of=trend.get('captured_at'),variant=variant) if variant in estimates else
                    waiting(key,label,'Official BTC15 settlement',trend.get('error','Waiting for 61 completed minutes'),
                            model_id='2c20c4b5ad5bc145'))

        if market and (mid:=book_mid(market)) is not None:
            models.append(probability('market','Market midpoint','Official BTC15 settlement',mid,model_id='kalshi-book',
                detail='Live executable-book midpoint benchmark',group='Benchmarks',as_of=market.get('quote_at')))
        else:
            models.append(waiting('market','Market midpoint','Official BTC15 settlement','Waiting for a coherent two-sided book',
                                  model_id='kalshi-book',group='Benchmarks'))
        if hourly.get('state') in ('ready','delayed') and isinstance(hourly.get('p_btc_up_to_close'),(int,float)):
            models.append(probability('hourly','One-hour direction','BTC direction to hourly close',
                hourly['p_btc_up_to_close'],model_id='btc1h-advisor',detail=hourly.get('regime','Hourly advisor'),
                group='Other horizons',as_of=hourly.get('created_at')))
        else:
            models.append(waiting('hourly','One-hour direction','BTC direction to hourly close',
                hourly.get('message','Waiting for hourly inputs'),model_id='btc1h-advisor',group='Other horizons'))
        outcomes=direction.get('outcomes') if direction.get('state')=='ready' else None
        if outcomes:
            for item in outcomes:
                sec=item.get('horizon') or 0
                key=f"resale_{item.get('side')}_{sec}"
                label=f"{str(item.get('side','')).upper()} resale · {int(sec/60)}m"
                if not item.get('unavailable') and isinstance(item.get('probability'),(int,float)):
                    cur=item.get('current_bid')
                    pred=item.get('predicted_bid')
                    detail=(f"Current {cur*100:.1f}¢ · predicted {pred*100:.1f}¢ bid"
                            if isinstance(cur,(int,float)) and isinstance(pred,(int,float))
                            else 'Predicted resale bid direction')
                    models.append(directional(key,label,'Contract bid direction',item.get('direction'),
                        item['probability'],model_id='contract-resale',
                        detail=detail,group='Other horizons',as_of=direction.get('decision_at')))
                else:
                    models.append(waiting(key,label,'Contract bid direction','Not enough time before close',
                                          model_id='contract-resale',group='Other horizons'))
        else:
            models.append(waiting('resale','Contract resale','Contract bid direction',
                direction.get('message','Waiting for contract inputs'),model_id='contract-resale',group='Other horizons'))
        filters=dict(three_filter=False,context=False,full_bucko=False)
        if case:
            flags=_loads(case.get('flags_json'))
            filters=dict(three_filter=all(flags.get(k) is True for k in
                ('timeframe_alignment','bias_15m','fresh_zone_clear')),
                context=bool(case.get('context_ok')),full_bucko=bool(case.get('bucko_ok')))
        return dict(server_ts=now,demo=False,ticker=ticker,strike=market.get('strike'),
                    close_time=market.get('close_time'),source_call_at=case['created_at'] if case else None,
                    source_call_id=case['id'] if case else None,filters=filters,models=models)
