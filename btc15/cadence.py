"""Read the ten-second subset of actual fast forecasts for the same contract."""

import math
from pathlib import Path
import sqlite3


def latest_ten_second(path, now):
    if not Path(path).exists():
        return None
    db = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    try:
        # The research engine already issues five-second forecasts. Selecting
        # alternate slots preserves their true publication times and model IDs.
        row = db.execute('SELECT ticker,slot,created_at,cutoff,baseline_created_at,close_time,'
            'baseline_model_id,baseline_p,shadow_id,shadow_p FROM fast_predictions '
            "WHERE origin='live' AND slot%10=0 AND created_at<=? AND created_at>=? "
            'AND cutoff=? AND close_time>? ORDER BY created_at DESC LIMIT 1',
            (now, now-15, int(now)//60*60, now)).fetchone()
        return dict(row) if row else None
    finally:
        db.close()


def aligned_ten_second(forecast, sample, now):
    if not forecast or not sample or sample.get('shadow_p') is None:
        return None
    p = sample['shadow_p']
    if (sample['ticker'] != forecast['ticker'] or sample['cutoff'] != forecast['forecast_cutoff']
            or sample['close_time'] != forecast['close_time'] or sample['baseline_model_id'] != forecast['model_id']
            or sample['baseline_created_at'] != forecast.get('incumbent_forecast_created_at', forecast.get('forecast_created_at'))
            or not sample['created_at'] <= now < min(sample['created_at']+15, sample['cutoff']+60, sample['close_time'])
            or not math.isfinite(p) or not 0 <= p <= 1 or not sample.get('shadow_id')):
        return None
    return p
