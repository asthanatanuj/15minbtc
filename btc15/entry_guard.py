"""Invalidate a minute forecast when its observed price cushion disappears."""

import math

from .context import AUX_NAMES, AUX_SCHEMA


def price_guard(forecast, current, now, max_cushion_loss=.5, max_age=5.):
    result = {"allowed": False, "block_market": False, "checked_at": now,
              "expires_at": now + max_age, "reason": "Fresh Bitcoin observations required before entry"}
    original = forecast.get("additional_inputs")
    if not original or not current or original.get("schema") != AUX_SCHEMA or current.get("schema") != AUX_SCHEMA:
        return result
    for context in (original, current):
        values = context.get("values", [])
        if len(values) != len(AUX_NAMES) or not all(math.isfinite(v) for v in values):
            return result
        if not forecast["forecast_cutoff"] <= context["as_of"] <= now:
            return result
    if original["as_of"] > forecast.get("forecast_created_at", now) or current["as_of"] < original["as_of"]:
        return result
    before, latest = (dict(zip(AUX_NAMES, c["values"])) for c in (original, current))
    # The context itself is captured now; its micro sample can be up to 5s old.
    # Both timestamps are retained so the ledger can recheck after lock waits.
    observed = current.get("micro_observed_at")
    if (observed is None or not now - max_age <= observed <= now
            or not latest["micro_available"] or not before["micro_available"]):
        return result
    result["expires_at"] = min(now + max_age, observed + max_age)
    sign = 1 if forecast["p_yes"] >= .5 else -1
    initial = sign * before["micro_distance_bps"]
    cushion = sign * latest["micro_distance_bps"]
    result.update(initial_cushion_bps=initial, current_cushion_bps=cushion,
                  micro_observed_at=observed, max_cushion_loss=max_cushion_loss)
    if initial <= 0 or cushion <= 0:
        result.update(block_market=True, reason="Bitcoin is on the opposite side of the target at the entry recheck")
    elif cushion < initial * (1 - max_cushion_loss):
        result.update(block_market=True, reason="Bitcoin lost more than half its forecast-time target cushion; skip this market")
    else:
        result.update(allowed=True, reason="Fresh Bitcoin price supports the forecast-time cushion")
    return result
