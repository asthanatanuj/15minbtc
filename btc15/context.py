"""As-of joins for observable context; absent sources have explicit flags."""

import json
import math

import numpy as np

from .external import EQUITIES, TOPICS
from .research_store import ResearchStore

MICRO = ("spread_bps", "book_imbalance_10", "microprice_offset_bps")
MICRO += tuple(f"{field}_{n}s" + ("_bps" if field == "return" else "")
               for n in (10, 30, 60) for field in ("coverage", "flow_imbalance", "trade_count", "return"))
AUX_NAMES = ("base_p_yes", "minutes_remaining", "regime_code", "micro_available", "micro_distance_bps") + MICRO
AUX_NAMES += ("brti_available", "brti_distance_bps", "brti_average_available", "brti_average_distance_bps", "brti_coinbase_basis_bps")
AUX_NAMES += ("fresh_venue_count", "venue_dispersion_bps", "venue_agreement", "venue_median_distance_bps")
AUX_NAMES += tuple(f"{symbol}_{field}" for symbol in EQUITIES for field in
    ("available", "return_1m_bps", "return_5m_bps", "return_15m_bps", "return_60m_bps",
     "return_1m_available", "return_5m_available", "return_15m_available", "return_60m_available"))
AUX_NAMES += ("news_available", "news_count_15m", "news_count_60m") + tuple("news_topic_" + topic for topic in TOPICS)
AUX_NAMES += ("calendar_available", "next_release_available", "minutes_to_next_release", "release_next_15m", "release_previous_15m")
AUX_SCHEMA = "btc15-observed-context-v1"


class ObservableContext:
    def __init__(self, path):
        self.store = ResearchStore(path)

    def snapshot(self, as_of, strike, base_p_yes, minutes_remaining, regime, *, price_only=False):
        values = {k: 0. for k in AUX_NAMES}
        values.update(base_p_yes=base_p_yes, minutes_remaining=minutes_remaining, regime_code=regime)
        venues, feeds = [], {}
        micro = self.store.latest("coinbase_micro", as_of, 5)
        if micro:
            payload = micro["payload"]
            values["micro_available"] = 1
            values["micro_distance_bps"] = math.log(payload["mid"] / strike) * 10000
            values.update({k: float(payload[k]) for k in MICRO})
            venues.append(payload["mid"])
        feeds["coinbase_micro"] = micro is not None
        index = self.store.latest("brti", as_of, 5)
        if index:
            payload = index["payload"]
            values["brti_available"] = 1
            values["brti_distance_bps"] = math.log(payload["value"] / strike) * 10000
            if payload.get("avg_count", 0) >= 55 and payload.get("avg_window_seconds", 0) >= 59:
                values["brti_average_available"] = 1
                values["brti_average_distance_bps"] = math.log(payload["avg_60s"] / strike) * 10000
            if micro:
                values["brti_coinbase_basis_bps"] = math.log(payload["value"] / micro["payload"]["mid"]) * 10000
        feeds["brti"] = index is not None
        for source in ("bitstamp_quote", "bitfinex_quote", "kraken_quote"):
            quote = self.store.latest(source, as_of, 10)
            feeds[source] = quote is not None
            if quote:
                venues.append(quote["payload"]["mid"])
        values["fresh_venue_count"] = len(venues)
        if len(venues) >= 2:
            values["venue_dispersion_bps"] = math.log(max(venues) / min(venues)) * 10000
            values["venue_agreement"] = max(sum(p >= strike for p in venues), sum(p < strike for p in venues)) / len(venues)
            values["venue_median_distance_bps"] = math.log(float(np.median(venues)) / strike) * 10000
        if price_only:
            array=[float(values[k]) for k in AUX_NAMES]
            if not np.isfinite(array).all(): raise ValueError("Non-finite price context")
            return {"schema":AUX_SCHEMA,"as_of":as_of,"values":array,"feeds":feeds,
                    "micro_observed_at":micro["event_at"] if micro else None,
                    "micro_available_at":micro["available_at"] if micro else None}
        for symbol in EQUITIES:
            source = "equity_" + symbol
            current = self.store.latest(source, as_of, 120)
            if current:
                values[symbol + "_available"] = 1
                for n in (1, 5, 15, 60):
                    earlier = self.store.db.execute("SELECT payload FROM samples WHERE source=? AND available_at<=? "
                        "AND event_at<=? AND event_at>=? ORDER BY event_at DESC LIMIT 1",
                        (source, as_of, current["event_at"] - n * 60, current["event_at"] - n * 60 - 60)).fetchone()
                    if earlier:
                        values[f"{symbol}_return_{n}m_bps"] = math.log(current["payload"]["close"] / json.loads(earlier[0])["close"]) * 10000
                        values[f"{symbol}_return_{n}m_available"] = 1
        news_health = {r[0] for r in self.store.db.execute("SELECT source FROM feed_status WHERE source LIKE 'news_%' AND state='collecting' "
                                                        "AND checked_at<=? AND checked_at>=?", (as_of, as_of - 600))}
        values["news_available"] = float(bool(news_health))
        feeds.update({source: source in news_health for source in ("news_fed", "news_coindesk")})
        # Old articles first encountered now are not new 15-minute signals.
        headlines = self.store.db.execute("SELECT * FROM samples WHERE source LIKE 'news_%' AND available_at<=? "
            "AND event_at>=? AND event_at<=? ORDER BY available_at DESC", (as_of, as_of - 3600, as_of)).fetchall()
        seen = set()
        for row in headlines:
            item = json.loads(row["payload"])
            key = item["url"]
            if key in seen:
                continue
            seen.add(key)
            values["news_count_60m"] += 1
            values["news_count_15m"] += row["event_at"] >= as_of - 900
            for topic in item["topics"]:
                values["news_topic_" + topic] += 1
        calendar_health = self.store.db.execute("SELECT 1 FROM feed_status WHERE source='calendar_bea' AND state='collecting' "
                                               "AND checked_at<=? AND checked_at>=?", (as_of, as_of - 86400)).fetchone()
        values["calendar_available"] = float(calendar_health is not None)
        releases = self.store.db.execute("SELECT c.* FROM calendar_events c WHERE c.known_at<=? "
            "AND c.known_at=(SELECT MAX(v.known_at) FROM calendar_events v WHERE v.event_id=c.event_id AND v.known_at<=?)",
            (as_of, as_of)).fetchall()
        upcoming = [r["starts_at"] - as_of for r in releases if r["starts_at"] >= as_of]
        if upcoming:
            values["next_release_available"] = 1
            values["minutes_to_next_release"] = min(min(upcoming) / 60, 1440)
            values["release_next_15m"] = float(min(upcoming) <= 900)
        values["release_previous_15m"] = float(any(0 <= as_of - r["starts_at"] <= 900 for r in releases))
        array = [float(values[k]) for k in AUX_NAMES]
        if not np.isfinite(array).all():
            raise ValueError("Non-finite observed context")
        return {"schema": AUX_SCHEMA, "as_of": as_of, "values": array, "feeds": feeds,
                "micro_observed_at": micro["event_at"] if micro else None,
                "micro_available_at": micro["available_at"] if micro else None,
                "calendar_coverage": "BEA only; incomplete macro calendar"}

    def close(self):
        self.store.close()
