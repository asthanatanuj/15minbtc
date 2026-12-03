"""Independent model estimates compared with real, timestamped Robinhood asks."""

import math
from .paper import entry_timing


def comparison(forecast: dict | None, quote: dict | None, cfg, now: float) -> dict:
    if not forecast or not quote or forecast.get("ticker") != quote.get("ticker"):
        return {"available": False, "reason": "Waiting for the matching Robinhood contract"}
    age = now - quote["quote_at"]
    model_age = now - forecast["forecast_cutoff"]
    fresh = -2 <= age <= cfg.max_quote_age_seconds and 0 <= model_age < 60
    data_as_of, deadline = entry_timing(forecast['forecast_cutoff'],cfg.entry_grace_seconds,forecast)
    result = {"available": True, "fresh": fresh, "actionable":fresh and data_as_of<=now<deadline, "quote_age_seconds": age,
              "source": quote["source"], "url": quote["url"], "sides": {}}
    p = forecast["p_yes"]
    if not math.isfinite(p) or not 0 <= p <= 1:
        raise ValueError("Invalid model probability")
    for side, probability in (("yes", p), ("no", 1 - p)):
        bid, ask = quote.get(side + "_bid"), quote.get(side + "_ask")
        if bid is None or ask is None or not 0 < bid <= ask < 1:
            result["sides"][side] = None
            continue
        result["sides"][side] = {"model_probability": probability, "ask_implied_probability": ask,
            "gross_gap": probability - ask,
            "net_gap": probability - ask - quote.get(side + "_fee_per_contract", cfg.fee_per_contract) - cfg.slippage_per_contract}
    return result
