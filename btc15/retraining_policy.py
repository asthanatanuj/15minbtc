"""Count new official market outcomes; repeated forecasts do not advance the clock."""
import json
import math
from pathlib import Path

from .data import market_window
from .model import write_json


def progress(markets, model_end, now, minimum=500, previous=None):
    previous = previous or {}
    watermark = previous.get("label_watermark", model_end)
    if not isinstance(watermark,(int,float)) or not math.isfinite(watermark) or watermark > now:
        watermark = model_end
    watermark = max(watermark, model_end)
    fresh = {}
    for market in markets:
        if (not market.get("ticker", "").startswith("KXBTC15M-")
                or market.get("status") not in ("settled","finalized")
                or market.get("result") not in ("yes","no") or market.get("is_provisional",False)):
            continue
        try:
            start,end,strike = market_window(market)
        except (KeyError,TypeError,ValueError):
            continue
        if watermark < end <= now:
            fresh[market["ticker"]] = end
    return {"new_settled_markets":len(fresh),"required_new_markets":minimum,
            "label_watermark":watermark,"newest_checked_settlement":max(fresh.values(),default=watermark),
            "training_due":len(fresh)>=minimum,"unit":"Distinct finalized 15-minute contracts, not minute/tick rows"}


def read_progress(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError,ValueError,TypeError):
        return {}


def record_training(path, status, model, now):
    write_json(Path(path), {"label_watermark":status["newest_checked_settlement"],
        "candidate_model_id":model["model_id"],"model_latest_data_end":model["latest_data_end"],
        "trained_at":now,"new_settled_markets":status["new_settled_markets"],"auto_published":False})
