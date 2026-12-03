"""One-minute spot learning and live observation; permanently research only.

python -m btc15.spot_research --backfill --train --report
"""

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import threading
import time

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .cadence import latest_ten_second
from .estimators import sigmoid
from .model import model_hash, wilson, write_json
from .spot_minute import SPOT_SCHEMA, SPOT_NAMES, SpotSource, SpotStore


MINIMUM_SPOT_WINDOWS = 500
PURGE_SECONDS = 3600


def window_weights(rows, indices):
    counts = Counter(rows[i]['window_start'] for i in indices)
    return np.array([1/counts[rows[i]['window_start']] for i in indices])


def spot_probabilities(model, X):
    X = np.atleast_2d(np.asarray(X, dtype=float))
    if X.shape[1] != len(SPOT_NAMES) or not np.isfinite(X).all():
        raise ValueError('Invalid one-minute inference inputs')
    z = np.clip((X-model['mean'])/model['scale'], -8, 8)
    scores = z@model['coefficients']+model['intercept']
    if 'calibration_by_phase' not in model:
        return sigmoid(scores*model['calibration_coefficient']+model['calibration_intercept'])
    phases = np.clip(np.floor((1-X[:, 0])*6+1e-8).astype(int), 0, 5)
    p = np.empty(len(X))
    for phase in np.unique(phases):
        cal = model['calibration_by_phase'][str(phase)]
        mask = phases == phase
        p[mask] = sigmoid(scores[mask]*cal['coefficient']+cal['intercept'])
    return p


def grouped_scores(rows, probabilities):
    if not rows:
        return {'windows': 0, 'opening': {'count': 0}, 'first_80': {'count': 0}}
    p = np.asarray(probabilities);y = np.array([r['actual_up'] for r in rows])
    weights = window_weights(rows, range(len(rows)))
    grouped = defaultdict(list)
    for i, row in enumerate(rows):
        grouped[row['window_start']].append(i)
    opening, first = [], []
    for start, indices in grouped.items():
        indices.sort(key=lambda i: rows[i]['created_at'])
        if rows[indices[0]]['created_at'] <= start+10:
            opening.append(indices[0])
        selected = next((i for i in indices if max(p[i], 1-p[i]) >= .8), None)
        if selected is not None:
            first.append(selected)
    def scores(indices):
        if not indices:
            return {'count': 0, 'accuracy': None, 'wilson_95_interval': None}
        wins = int(np.sum((p[indices] >= .5) == y[indices]))
        return {'count': len(indices), 'accuracy': wins/len(indices), 'wilson_95_interval': wilson(wins, len(indices)),
                'mean_confidence': float(np.maximum(p[indices], 1-p[indices]).mean()),
                'mean_seconds_remaining': float(np.mean([rows[i]['close_time']-rows[i]['created_at'] for i in indices]))}
    return {'windows': len(grouped), 'snapshots': len(rows),
            'brier_score': float(np.average((p-y)**2, weights=weights)),
            'accuracy': float(np.average((p >= .5) == y, weights=weights)),
            'opening': scores(opening), 'first_80': scores(first),
            'note': 'Each minute has one total weight; six updates do not create six independent outcomes. '
                    'Wilson intervals are descriptive and do not remove serial dependence.'}


def fit_spot(rows, now):
    rows = [r for r in rows if r['schema'] == SPOT_SCHEMA and r['labeled_at'] <= now
            and r['close_time'] <= r['labeled_at'] and r['created_at'] < r['close_time']]
    starts = sorted(set(r['window_start'] for r in rows))
    info = {'eligible_windows': len(starts), 'required_windows': MINIMUM_SPOT_WINDOWS,
            'state': 'collecting', 'research_only': True, 'automatically_controls_trades': False}
    if len(starts) < MINIMUM_SPOT_WINDOWS:
        return None, info
    first, second = (starts[int(len(starts)*f)] for f in (.6, .8))
    tr = np.array([i for i, r in enumerate(rows) if r['close_time'] < first-PURGE_SECONDS], dtype=int)
    ca = np.array([i for i, r in enumerate(rows) if first <= r['window_start'] and r['close_time'] < second-PURGE_SECONDS], dtype=int)
    va = np.array([i for i, r in enumerate(rows) if r['window_start'] >= second], dtype=int)
    X = np.array([json.loads(r['features']) for r in rows]);y = np.array([r['actual_up'] for r in rows])
    if X.shape != (len(rows), len(SPOT_NAMES)) or not np.isfinite(X).all():
        raise ValueError('Invalid spot training features')
    for name, indices in (('fit', tr), ('calibration', ca), ('validation', va)):
        if len(set(rows[i]['window_start'] for i in indices)) < 30 or len(set(y[indices])) < 2:
            return None, {**info, 'reason': 'Need 30 minutes and both directions in each purged partition', 'partition': name}
    weights = window_weights(rows, tr)
    with threadpool_limits(limits=2):
        scaler = StandardScaler().fit(X[tr], sample_weight=weights)
        estimator = LogisticRegression(C=.05, max_iter=2000, random_state=43)
        estimator.fit(np.clip(scaler.transform(X[tr]), -8, 8), y[tr], sample_weight=weights)
        scores = estimator.decision_function(np.clip(scaler.transform(X[ca]), -8, 8))
        phases = np.clip(np.floor((1-X[ca, 0])*6+1e-8).astype(int), 0, 5)
        calibrations = {}
        for phase in range(6):
            selected = np.flatnonzero(phases == phase)
            indices = ca[selected]
            if len(set(rows[i]['window_start'] for i in indices)) < 30 or len(set(y[indices])) < 2:
                return None, {**info, 'reason': 'Each ten-second calibration phase needs 30 minutes and both directions'}
            weights = window_weights(rows, indices)
            calibrator = LogisticRegression(C=1., max_iter=2000, random_state=43)
            calibrator.fit(scores[selected, None], y[indices], sample_weight=weights)
            slope, intercept = float(calibrator.coef_[0, 0]), float(calibrator.intercept_[0])
            if slope <= 0:
                frequency = (np.sum(weights*y[indices])+1)/(weights.sum()+2)
                slope, intercept = 0., float(np.log(frequency/(1-frequency)))
            calibrations[str(phase)] = {'coefficient': slope, 'intercept': intercept,
                                       'windows': len(set(rows[i]['window_start'] for i in indices))}
    model = {'schema': SPOT_SCHEMA, 'feature_names': list(SPOT_NAMES), 'kind': 'one_minute_spot_logistic',
             'created_at': now, 'latest_label_confirmation': max(r['labeled_at'] for r in rows),
             'mean': scaler.mean_.tolist(), 'scale': scaler.scale_.tolist(),
             'coefficients': estimator.coef_[0].tolist(), 'intercept': float(estimator.intercept_[0]),
             'calibration_by_phase': calibrations,
             'fitting_last_close': max(rows[i]['close_time'] for i in tr),
             'calibration_first_start': min(rows[i]['window_start'] for i in ca),
             'calibration_last_close': max(rows[i]['close_time'] for i in ca),
             'validation_first_start': min(rows[i]['window_start'] for i in va)}
    validation = [rows[i] for i in va]
    info.update(state='frozen research model', fit_windows=len(set(rows[i]['window_start'] for i in tr)),
                calibration_windows=len(set(rows[i]['window_start'] for i in ca)),
                validation_windows=len(set(rows[i]['window_start'] for i in va)), purge_seconds=PURGE_SECONDS,
                validation=grouped_scores(validation, spot_probabilities(model, X[va])),
                diffusion_baseline=grouped_scores(validation, [r['diffusion_p'] for r in validation]),
                coin_flip_baseline=grouped_scores(validation, [.5]*len(validation)),
                current_side_classification_accuracy=float(np.average(
                    [(json.loads(r['features'])[SPOT_NAMES.index('distance_bps')] >= 0) == r['actual_up'] for r in validation],
                    weights=window_weights(validation, range(len(validation))))),
                specification='Fixed regularized logistic classifier; one total fitting weight per minute; '
                              '60/20/20 chronological split, one-hour purges, separate natural-frequency calibration for each ten-second phase.',
                development_note='Phase calibration was introduced after inspecting a pooled-calibration prototype. '
                                 'Reused validation dates are development evidence, not an independent confirmation.',
                limitation='Retrospective development. Reconstructed inputs are not issued predictions. '
                           'One-minute Coinbase-mid outcomes are not CF Benchmarks contract outcomes. '
                           'Good one-minute scores do not establish a 15-minute trading edge.')
    model['report'] = info;model['model_id'] = model_hash(model)
    return model, info


def load_spot(path, now):
    if not path.exists():
        return None
    model = json.loads(path.read_text(encoding='utf-8'))
    if (model.get('schema') != SPOT_SCHEMA or model.get('feature_names') != list(SPOT_NAMES)
            or model.get('model_id') != model_hash(model) or model['created_at'] > now
            or model['latest_label_confirmation'] > model['created_at'] or not model['report'].get('research_only')):
        raise ValueError('Invalid or noncausal one-minute research model')
    return model


def backfill_spot(source, store, now):
    row = source.reader.store.db.execute("SELECT min(event_at),max(event_at) FROM samples WHERE source='coinbase_micro'").fetchone()
    if row[0] is None:
        return {'reconstructed_snapshots': 0}
    first = math.ceil(max(row[0], now-7*86400)/60)*60
    last = int(min(row[1], now)//60)*60
    count = skipped = 0
    for start in range(first, last, 60):
        for offset in range(0, 60, 10):
            at = start+offset+.01
            try:
                reference, context, features, price = source.observation(start, at)
                count += int(store.add(start, reference, context, features, price, at, origin='reconstructed'))
            except (ValueError, KeyError, TypeError):
                skipped += 1
    store.resolve(source, now)
    return {'reconstructed_snapshots': count, 'missing_inputs_skipped': skipped,
            'note': 'Only observed, timestamp-causal inputs. No probabilities are backdated.'}


def spot_report(store, model, now):
    result = {**store.counts(), 'target': 'Coinbase BTC-USD midpoint at minute end versus midpoint at minute start',
              'required_training_windows': MINIMUM_SPOT_WINDOWS, 'mode': 'Research only; paper and real orders unaffected',
              'latest': store.latest(), 'model_id': model['model_id'] if model else None,
              'limitations': ['Boundary prices must have been observed by the boundary and be no more than five seconds old.',
                              'Missing endpoints remain unobserved; flat prices are reported separately.',
                              'One-minute targets can add 15 distinct outcomes per quarter-hour with complete coverage; updates share labels.',
                              'These labels cannot replace official 15-minute settlement outcomes.']}
    if model:
        result['research_fit'] = model['report']
        live = [r for r in store.examples(now) if r['origin'] == 'live' and r['model_id'] == model['model_id']
                and r['created_at'] > model['created_at'] and r['labeled_at'] > model['created_at'] and r['p_up'] is not None]
        result['prospective'] = grouped_scores(live, [r['p_up'] for r in live])
    return result


class SpotExperiment(threading.Thread):
    def __init__(self, root, stop):
        super().__init__(daemon=True, name='btc15-one-minute-spot-lab')
        self.root, self.stop = Path(root), stop

    def run(self):
        directory = self.root/'artifacts/spot_minute'
        source = SpotSource(self.root/'data/research.sqlite3');store = SpotStore(self.root/'data/spot_minute.sqlite3')
        last_report, last_attempt = 0., 0
        summary = {}
        try:
            while not self.stop.is_set():
                now = time.time();state = 'collecting';error = None
                try:
                    store.resolve(source, now)
                    model = load_spot(directory/'model.json', now)
                    if now-last_report >= 60:
                        summary = spot_report(store, model, now);last_report = now
                    start = int(now)//60*60
                    reference, context, features, price = source.observation(start, now)
                    p = float(spot_probabilities(model, features)[0]) if model else None
                    store.add(start, reference, context, features, price, time.time(), model=model, p_up=p)
                    counts = store.counts()
                    if model is None and counts['labeled_windows'] >= max(MINIMUM_SPOT_WINDOWS, last_attempt+100):
                        rows = store.examples(time.time());last_attempt = counts['labeled_windows']
                        model, info = fit_spot(rows, time.time())
                        write_json(directory/'training.json', info)
                        if model:
                            write_json(directory/'model.json', model)
                            last_report = 0.
                    if time.time()-last_report >= 60:
                        summary = spot_report(store, model, time.time());last_report = time.time()
                except Exception as exc:
                    state, error = 'waiting for valid inputs', str(exc)[:180]
                try:
                    comparison = latest_ten_second(self.root/'data/lead.sqlite3', time.time())
                    status = {**summary, **store.counts(), 'state': state, 'last_error': error,
                              'latest': store.latest(), 'ten_second_contract': comparison, 'checked_at': time.time(),
                              'mode': 'One-minute spot research; does not control trades'}
                    write_json(directory/'status.json', status)
                except Exception:
                    pass  # This optional experiment cannot stop the trading or quote threads.
                self.stop.wait(max(.1, 10-time.time()%10))
        finally:
            store.close();source.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument('--backfill', action='store_true');parser.add_argument('--train', action='store_true')
    parser.add_argument('--report', action='store_true')
    args = parser.parse_args();root = args.root;directory = root/'artifacts/spot_minute'
    store = SpotStore(root/'data/spot_minute.sqlite3');source = SpotSource(root/'data/research.sqlite3');result = {}
    try:
        if args.backfill:
            result['backfill'] = backfill_spot(source, store, time.time())
        model = load_spot(directory/'model.json', time.time())
        if args.train and model is None:
            model, info = fit_spot(store.examples(time.time()), time.time())
            result['training'] = info;write_json(directory/'training.json', info)
            if model:
                write_json(directory/'model.json', model)
        result['report'] = spot_report(store, model, time.time())
        write_json(directory/'report.json', result)
        if not (directory/'initial_report.json').exists():
            write_json(directory/'initial_report.json', result)
        print(json.dumps(result, indent=2), flush=True)
    finally:
        source.close();store.close()


if __name__ == '__main__':
    main()
