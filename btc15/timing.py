"""Forecast horizons shared by training, observation and review handoff."""

LEGACY_SECONDS = (300, 420, 480)
SUPPORTED_SECONDS = tuple(range(60, 901, 60))
DEFAULT_SECONDS = 480


def validate_horizon(seconds: int) -> int:
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds not in SUPPORTED_SECONDS:
        raise ValueError("Decision horizon must be a whole minute from 1 to 15 before close")
    return seconds
