"""Recover real missing BRTI samples without backdating their availability.

CF history can be delayed up to 15 minutes. Recovery never invents a price,
overwrites an observation, or edits predictions, labels, accounts or models.
"""
import argparse
from bisect import bisect_right
import json
import math
import os
from pathlib import Path
import threading
import time

from .brti import BrtiClient
from .model import write_json
from .research_store import ResearchStore


def gaps(store, now):
    start = now-3610
    times = [r[0] for r in store.db.execute("SELECT DISTINCT event_at FROM samples WHERE source='brti' "
             'AND event_at>=? AND event_at<=? AND available_at<=? ORDER BY event_at', (start, now, now))]
    if not times:
        return [(start, now)]
    points = [start, *times, now-2]
    return [(a, b) for a, b in zip(points, points[1:]) if b-a > 2.1]


def insert_missing(store, response, received):
    payload = response.get('data', {}).get('payload')
    if not isinstance(payload, list):
        raise ValueError('Unrecognized CF history envelope')
    points = []
    for r in payload:
        at, price = float(r['time'])/1000, float(r['value'])
        if not math.isfinite(at+price) or price <= 0 or at > received:
            raise ValueError('Invalid or future historical index value')
        points.append((at, price))
    if not points:
        return dict(added=0, latest_historical_event=None)
    lo, hi = min(p[0] for p in points), max(p[0] for p in points)
    existing = [r[0] for r in store.db.execute("SELECT DISTINCT event_at FROM samples WHERE source='brti' "
                'AND event_at>=? AND event_at<=? ORDER BY event_at', (lo-2, hi))]
    before = store.db.total_changes
    with store.db:
        for at, price in points:
            i = bisect_right(existing, at)-1
            if i >= 0 and at-existing[i] <= 1.1:
                continue
            store.sample('brti', f'cf-history:{at:.3f}', at, received,
                         dict(index_id='BRTI', value=price, historical_recovery=True))
    return dict(added=store.db.total_changes-before, latest_historical_event=hi)


class BrtiHistoryRecovery(threading.Thread):
    def __init__(self, root, path, stop, *, max_seconds=None):
        super().__init__(daemon=True, name='btc15-BRTI-history-recovery')
        self.root, self.path, self.stop, self.max_seconds = Path(root), Path(path), stop, max_seconds

    def run(self):
        store = ResearchStore(self.path)
        started = time.time()
        total = 0
        try:
            while not self.stop.is_set() and (self.max_seconds is None or time.time()-started < self.max_seconds):
                client = None
                state = dict(checked_at=time.time(), process_id=os.getpid(), added_this_pass=0, total_added=total)
                try:
                    missing = gaps(store, time.time())
                    state['gaps'] = len(missing)
                    if not missing:
                        state['state'] = 'history coverage ready'
                    else:
                        client = BrtiClient.configured(self.root)
                        if client is None:
                            state['state'] = 'history recovery not configured'
                        else:
                            now = time.time()
                            earliest = now-3610
                            hours = sorted({math.floor(t/3600)*3600 for a, b in missing
                                            for t in (max(a, earliest), min(b, now))})
                            latest = []
                            for hour in hours:
                                response = client.history(hour)
                                result = insert_missing(store, response, time.time())
                                state['added_this_pass'] += result['added']
                                if result['latest_historical_event'] is not None:
                                    latest.append(result['latest_historical_event'])
                            total += state['added_this_pass']
                            remaining = gaps(store, time.time())
                            state.update(total_added=total, gaps=len(remaining),
                                         state='history coverage ready' if not remaining else 'waiting for delayed historical samples',
                                         latest_historical_event=max(latest) if latest else None)
                except Exception as exc:
                    # Auth details and raw error bodies are never logged.
                    state.update(state='historical recovery unavailable; live collection continues', error_type=type(exc).__name__)
                finally:
                    if client:
                        client.session.close()
                write_json(self.root/'artifacts/uncertainty/history_recovery.json', state)
                if self.max_seconds is not None and state['state'] == 'history coverage ready':
                    break
                self.stop.wait(60)
        finally:
            store.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-minutes', type=int, default=30)
    args = parser.parse_args()
    if not 1 <= args.max_minutes <= 60:
        raise ValueError('Recovery helper must be bounded to one through sixty minutes')
    root = Path(__file__).resolve().parents[1]
    BrtiHistoryRecovery(root, root/'data/research.sqlite3', threading.Event(), max_seconds=args.max_minutes*60).run()
