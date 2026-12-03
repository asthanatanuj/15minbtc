"""Separate one-minute Coinbase-mid targets. No broker contracts or money.

Six ten-second predictions in a minute share ONE observed outcome. Inputs,
boundary prices, model identity and actual publication time are kept separately.
"""

import json
import math
from pathlib import Path
import sqlite3

import numpy as np
from scipy.special import ndtr

from .context import AUX_NAMES, AUX_SCHEMA, ObservableContext


SPOT_SCHEMA = 'btc15-one-minute-spot-v1'
SPOT_NAMES = ('minutes_remaining', 'distance_vol', 'distance_bps', 'volatility_60m_bps',
              'relative_volatility_5m', 'relative_volatility_15m')
SPOT_NAMES += tuple(f'{field}_{n}s' for n in (10, 30, 60) for field in ('return_vol', 'flow', 'log_trades'))
SPOT_NAMES += ('book_imbalance', 'spread_vol', 'microprice_vol', 'venue_count', 'venue_available',
               'venue_dispersion_vol', 'venue_median_distance_vol')
SPOT_NAMES += tuple(f'past_{n}m_{field}' for n in (1, 5, 15, 60) for field in ('return_vol', 'available'))
SPOT_NAMES += ('utc_sin', 'utc_cos')


def endpoint_valid(sample, boundary):
    return (sample is not None and boundary-5 <= sample['event_at'] <= boundary
            and sample['available_at'] <= boundary and math.isfinite(sample['payload']['mid'])
            and sample['payload']['mid'] > 0)


def spot_features(start, reference, context, history, now):
    if (start % 60 or not start <= now < start+60 or not endpoint_valid(reference, start)
            or context.get('schema') != AUX_SCHEMA or not start <= context['as_of'] <= now):
        raise ValueError('A causal reference and current one-minute spot window are required')
    a = np.asarray(context['values'], dtype=float)
    if a.shape != (len(AUX_NAMES),) or not np.isfinite(a).all():
        raise ValueError('Invalid one-minute context')
    v = dict(zip(AUX_NAMES, a))
    observed, available = context.get('micro_observed_at'), context.get('micro_available_at')
    if (not v['micro_available'] or v['coverage_60s'] != 1 or observed is None or available is None
            or not now-5 <= observed <= context['as_of'] or available > context['as_of']):
        raise ValueError('Fresh microstructure with full 60-second coverage is required')
    sigma = history['sigma']
    if not math.isfinite(sigma) or sigma < .01:
        raise ValueError('Observed volatility context is required')
    minutes = (start+60-now)/60
    terminal_sigma = sigma*math.sqrt(max(minutes, 1/60))
    distance = v['micro_distance_bps']
    result = [minutes, distance/terminal_sigma, distance, sigma,
              history['sigma_5']/sigma, history['sigma_15']/sigma]
    for n in (10, 30, 60):
        result.extend([v[f'return_{n}s_bps']/sigma, v[f'flow_imbalance_{n}s'],
                       math.log1p(v[f'trade_count_{n}s'])])
    venues = v['fresh_venue_count'] >= 2
    result.extend([v['book_imbalance_10'], v['spread_bps']/sigma, v['microprice_offset_bps']/sigma,
                   v['fresh_venue_count']/4, float(venues), v['venue_dispersion_bps']/sigma,
                   v['venue_median_distance_bps']/terminal_sigma if venues else 0.])
    for n in (1, 5, 15, 60):
        value = history['returns'].get(n)
        result.extend([value/(sigma*math.sqrt(n)) if value is not None else 0., float(value is not None)])
    phase = (now % 86400)/86400*2*math.pi
    result.extend([math.sin(phase), math.cos(phase)])
    if len(result) != len(SPOT_NAMES) or not np.isfinite(result).all():
        raise ValueError('Invalid one-minute features')
    return np.clip(result, -40, 40)


def diffusion_probability(features):
    """Declared uncalibrated price/volatility benchmark, never trading confidence."""
    return float(ndtr(np.asarray(features)[SPOT_NAMES.index('distance_vol')]))


class SpotSource:
    def __init__(self, path):
        self.reader = ObservableContext(path)
        self.cached_anchor, self.cached_history = None, None

    def boundary(self, at):
        return self.reader.store.latest('coinbase_micro', at, 5)

    def history(self, start):
        if start == self.cached_anchor:
            return self.cached_history
        samples = [self.boundary(start-n*60) for n in range(61)]
        points = {n: sample['payload']['mid'] for n, sample in enumerate(samples) if endpoint_valid(sample, start-n*60)}
        changes = {n: math.log(points[n]/points[n+1])*10000 for n in range(60)
                   if n in points and n+1 in points}
        if len(changes) < 20:
            raise ValueError('Need at least 20 observed minute returns in the preceding hour')
        sigma = max(float(np.std(list(changes.values()), ddof=1)), .01)
        def deviation(count):
            values = [r for n, r in changes.items() if n < count]
            return max(float(np.std(values, ddof=1)), .01) if len(values) >= 3 else sigma
        result = {'sigma': sigma, 'sigma_5': deviation(5), 'sigma_15': deviation(15),
                  'returns': {n: math.log(points[0]/points[n])*10000 if 0 in points and n in points else None
                              for n in (1, 5, 15, 60)}}
        self.cached_anchor, self.cached_history = start, result
        return result

    def observation(self, start, now):
        reference = self.boundary(start)
        if not endpoint_valid(reference, start):
            raise ValueError('No fresh price observed by the minute opening')
        context = self.reader.snapshot(now, reference['payload']['mid'], .5, (start+60-now)/60, 0, price_only=True)
        features = spot_features(start, reference, context, self.history(start), now)
        distance = dict(zip(AUX_NAMES, context['values']))['micro_distance_bps']
        return reference, context, features, reference['payload']['mid']*math.exp(distance/10000)

    def close(self):
        self.reader.close()


class SpotStore:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS spot_windows (
            window_start INTEGER PRIMARY KEY,close_time INTEGER,reference_price REAL,
            reference_event_at REAL,reference_available_at REAL,status TEXT,
            terminal_price REAL,terminal_event_at REAL,terminal_available_at REAL,
            direction TEXT,actual_up INTEGER,move_bps REAL,labeled_at REAL);
          CREATE TABLE IF NOT EXISTS spot_predictions (
            window_start INTEGER,slot INTEGER,created_at REAL,observed_at REAL,available_at REAL,
            price REAL,features TEXT,schema TEXT,p_up REAL,model_id TEXT,model_created_at REAL,
            diffusion_p REAL,origin TEXT,PRIMARY KEY(window_start,slot));
          CREATE INDEX IF NOT EXISTS spot_prediction_time ON spot_predictions(created_at);
        ''')

    def add(self, start, reference, context, features, price, created, *, model=None, p_up=None, origin='live'):
        x = np.asarray(features, dtype=float)
        if (x.shape != (len(SPOT_NAMES),) or not np.isfinite(x).all() or not endpoint_valid(reference, start)
                or start % 60 or not start <= context['as_of'] <= created < start+60
                or not created-5 <= context['micro_observed_at'] <= context['as_of']
                or context['micro_available_at'] > context['as_of'] or not math.isfinite(price) or price <= 0
                or origin not in ('live', 'reconstructed')):
            raise ValueError('Invalid timestamped spot prediction')
        if p_up is not None and (origin != 'live' or model is None or not math.isfinite(p_up) or not 0 <= p_up <= 1
                                or model['created_at'] > created or model['latest_label_confirmation'] > model['created_at']):
            raise ValueError('Do not backdate a new model or its predictions')
        slot = int(created//10)*10
        with self.db:
            existing = self.db.execute('SELECT reference_price,close_time FROM spot_windows WHERE window_start=?', (start,)).fetchone()
            if existing and (existing['reference_price'] != reference['payload']['mid'] or existing['close_time'] != start+60):
                raise ValueError('Conflicting one-minute reference')
            self.db.execute('INSERT OR IGNORE INTO spot_windows(window_start,close_time,reference_price,'
                            'reference_event_at,reference_available_at,status) VALUES (?,?,?,?,?,?)',
                            (start, start+60, reference['payload']['mid'], reference['event_at'], reference['available_at'], 'pending'))
            inserted = self.db.execute('INSERT OR IGNORE INTO spot_predictions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (start, slot, created, context['micro_observed_at'], context['micro_available_at'], price,
                 json.dumps(x.tolist(), allow_nan=False), SPOT_SCHEMA, p_up, model['model_id'] if p_up is not None else None,
                 model['created_at'] if p_up is not None else None, diffusion_probability(x), origin))
        return inserted.rowcount == 1

    def resolve(self, source, now):
        pending = self.db.execute("SELECT * FROM spot_windows WHERE status='pending' AND close_time<=?", (now,)).fetchall()
        with self.db:
            for row in pending:
                endpoint = source.boundary(row['close_time'])
                if not endpoint_valid(endpoint, row['close_time']):
                    if now >= row['close_time']+15:
                        self.db.execute("UPDATE spot_windows SET status='unobserved',labeled_at=? WHERE window_start=?", (now, row['window_start']))
                    continue
                price = endpoint['payload']['mid']
                direction = 'up' if price > row['reference_price'] else 'down' if price < row['reference_price'] else 'flat'
                self.db.execute("UPDATE spot_windows SET status='labeled',terminal_price=?,terminal_event_at=?,"
                    'terminal_available_at=?,direction=?,actual_up=?,move_bps=?,labeled_at=? WHERE window_start=?',
                    (price, endpoint['event_at'], endpoint['available_at'], direction,
                     int(direction == 'up') if direction != 'flat' else None,
                     math.log(price/row['reference_price'])*10000, now, row['window_start']))

    def examples(self, now):
        return [dict(r) for r in self.db.execute('SELECT p.*,w.actual_up,w.close_time,w.labeled_at FROM spot_predictions p '
            "JOIN spot_windows w USING(window_start) WHERE w.status='labeled' AND w.actual_up IS NOT NULL "
            'AND w.labeled_at<=? AND p.created_at<w.terminal_event_at AND p.created_at<w.close_time ORDER BY p.created_at', (now,))]

    def counts(self):
        windows = dict(self.db.execute("SELECT count(*) windows,sum(status='labeled') labeled_windows,"
            "sum(status='pending') pending_windows,sum(status='unobserved') unobserved_windows,"
            "sum(direction='flat') flat_windows FROM spot_windows").fetchone())
        samples = dict(self.db.execute("SELECT count(*) snapshots,sum(origin='live') live_snapshots,"
            "count(distinct CASE WHEN origin='live' THEN window_start END) live_windows FROM spot_predictions").fetchone())
        return {k: v or 0 for k, v in {**windows, **samples}.items()}

    def latest(self):
        row = self.db.execute("SELECT p.*,w.reference_price,w.close_time,w.status,w.terminal_price,w.direction,w.move_bps "
            "FROM spot_predictions p JOIN spot_windows w USING(window_start) WHERE origin='live' ORDER BY created_at DESC LIMIT 1").fetchone()
        if row is None:
            return None
        result = dict(row);result.pop('features')
        return result

    def close(self):
        self.db.close()
