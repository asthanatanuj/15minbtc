"""Shared, persistent entry cutoff for the workspace's paper traders."""

import json
import math
from pathlib import Path
import time


def control(state):
    path = Path(state) / 'paper-control.json'
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    at = value.get('stop_at')
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise ValueError('Paper entry cutoff is invalid; entries remain paused')
    return value


def entries_paused(state, now=None):
    """Malformed controls fail closed instead of accidentally enabling entries."""
    try:
        value = control(state)
        return bool(value) and (time.time() if now is None else now) >= value['stop_at']
    except (OSError, ValueError, TypeError, AttributeError):
        return True
