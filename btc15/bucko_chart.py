"""Free read-only Bucko-style live 10s/15s BTC charting dashboard.

Visualizes live Coinbase 10s/15s candlesticks, automated supply/demand swing zones
with touch-count weakening (solid -> dashed), 3-candle FVGs, 4-timeframe alignment
(15s/1m/3m/15m), rolling aggressive buy/sell USD flow, chop gate, 11-confluence
A/B/C signal grades, and active KXBTC15M strike/quote context.

Strictly read-only on local SQLite databases (?mode=ro). Never submits orders and
never modifies config.json, trial artifacts, or the running settlement study.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import numpy as np
import requests
from scipy.special import ndtr

from .bucko_backtest import _causal_brti_integral, _rollup_5s_buckets, open_ro_sqlite
from .settlement_research import average_moments

ROOT = Path(__file__).resolve().parent.parent


def utc_session_info(now_ts: float | None = None) -> dict:
    """Return current UTC trading session and 15m pre-open warning for London/NY."""
    ts = time.time() if now_ts is None else float(now_ts)
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    m = dt.hour * 60 + dt.minute
    if 480 <= m < 810:
        session = "London"
    elif 810 <= m < 990:
        session = "Overlap"
    elif 990 <= m < 1320:
        session = "NY"
    else:
        session = "Asia"

    open_warning = None
    if 465 <= m < 480:
        open_warning = f"London Open in {480 - m}m"
    elif 795 <= m < 810:
        open_warning = f"NY Open in {810 - m}m"

    return {
        "session": session,
        "utc_time": dt.strftime("%H:%M UTC"),
        "open_warning": open_warning,
    }


def _build_5s_bars_with_flow(sorted_5s: list[int], buckets_5s: dict[int, list]) -> list[dict]:
    """Build 5s OHLCV bars with exact rolling 15s/30s/60s buy/sell dollar flow."""
    bars = []
    for b5 in sorted_5s:
        o, h, l, c, buy_u, sell_u, cnt = buckets_5s[b5]
        end_ts = b5 + 5
        bar = {
            "ts": b5,
            "close_ts": end_ts,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "buy_usd": buy_u,
            "sell_usd": sell_u,
            "trades": cnt,
        }
        for win in (15, 30, 60):
            b_sum = 0.0
            s_sum = 0.0
            for t5 in range(end_ts - win, end_ts, 5):
                bkt = buckets_5s.get(t5)
                if bkt is not None:
                    b_sum += bkt[4]
                    s_sum += bkt[5]
            bar[f"buy_{win}s"] = b_sum
            bar[f"sell_{win}s"] = s_sum
        bars.append(bar)
    return bars


def compute_contract_analytics(
    *,
    spot: float,
    spot_source: str,
    strike: float | None,
    remaining_s: float | None,
    range_60s: float,
    recent_closes: list[float],
    tf_seconds: int,
    lean_side: str,
    yes_ask: float | None = None,
    no_ask: float | None = None,
    observed_integral: float | None = None,
) -> dict:
    """Compute Distance-to-Strike, Theta Stretch, average_moments Fair Value, and Limit Exit Guide."""
    out: dict = {
        "spot": round(spot, 2),
        "spot_source": spot_source,
        "yes_expensive": yes_ask is not None and yes_ask > 0.80,
        "no_expensive": no_ask is not None and no_ask > 0.80,
    }
    if strike is None or strike <= 0:
        return out

    gap = spot - strike
    out["gap"] = round(gap, 2)

    if remaining_s is not None and remaining_s > 0:
        mins_left = remaining_s / 60.0
        out["dollars_per_min"] = round(abs(gap) / mins_left, 2)
        stretch = (remaining_s < 360.0) and (abs(gap) > 1.5 * max(range_60s, 1e-6))
        out["high_theta_stretch"] = stretch
        out["theta_severity"] = (
            "red"
            if stretch and (remaining_s < 180.0 or abs(gap) > 2.5 * max(range_60s, 1e-6))
            else ("yellow" if stretch else "ok")
        )

        # Short-term realized volatility per sqrt(second) from recent bars
        log_rets = [
            math.log(recent_closes[k] / recent_closes[k - 1])
            for k in range(1, len(recent_closes))
            if recent_closes[k - 1] > 0 and recent_closes[k] > 0
        ]
        if len(log_rets) >= 4:
            ret_std = max(float(np.std(log_rets)), 1e-6)
            sigma_sec = spot * (ret_std / math.sqrt(tf_seconds))
            if remaining_s >= 60.0 or observed_integral is not None:
                mean, var = average_moments(
                    spot, sigma_sec, remaining_s, observed_integral=observed_integral
                )
                if var > 0:
                    p_yes = float(np.clip(ndtr((mean - strike) / math.sqrt(var)), 0.001, 0.999))
                    fair_yes_c = int(round(p_yes * 100))
                    fair_no_c = 100 - fair_yes_c
                    out["fair_yes_c"] = fair_yes_c
                    out["fair_no_c"] = fair_no_c
                    if yes_ask is not None:
                        out["yes_ask_c"] = int(round(yes_ask * 100))
                        out["yes_edge_c"] = fair_yes_c - out["yes_ask_c"]
                    if no_ask is not None:
                        out["no_ask_c"] = int(round(no_ask * 100))
                        out["no_edge_c"] = fair_no_c - out["no_ask_c"]

    # Read-only Limit Exit Guide for active lean side
    guide_side = lean_side if lean_side in ("YES", "NO") else (
        "YES" if out.get("fair_yes_c", 50) >= 50 else "NO"
    )
    guide_ask = yes_ask if guide_side == "YES" else no_ask
    if guide_ask is not None and 0.0 < guide_ask < 1.0:
        ask_c = int(round(guide_ask * 100))
        out["guide_side"] = guide_side
        out["guide_ask_c"] = ask_c
        out["guide_tp10_c"] = min(99, ask_c + 10)
        out["guide_tp15_c"] = min(99, ask_c + 15)
        out["guide_expensive"] = guide_ask > 0.80

    return out


def _upsert_zone(
    zones: list[dict],
    new_zone: dict,
    *,
    kind: str,
    min_gap: float,
    max_band: float,
) -> list[dict]:
    """Add a zone only if it doesn't overlap/cluster with an existing one; otherwise merge/ignore."""
    for z in zones:
        overlaps = not (new_zone["high"] < z["low"] or new_zone["low"] > z["high"])
        too_close = abs(new_zone["level"] - z["level"]) < min_gap
        if overlaps or too_close:
            if kind == "supply" and new_zone["level"] > z["level"]:
                z["id"] = new_zone["id"]
                z["level"] = new_zone["level"]
                z["high"] = new_zone["high"]
                z["low"] = max(new_zone["high"] - max_band, min(z["low"], new_zone["low"]))
                z["created_ts"] = new_zone["created_ts"]
                z["confirmed_ts"] = new_zone["confirmed_ts"]
                z["last_touched_ts"] = new_zone["last_touched_ts"]
                z["touches"] = 0
                z["weakened"] = False
                z["rejection"] = new_zone["rejection"]
                z["tag"] = new_zone["tag"]
            elif kind == "demand" and new_zone["level"] < z["level"]:
                z["id"] = new_zone["id"]
                z["level"] = new_zone["level"]
                z["low"] = new_zone["low"]
                z["high"] = min(new_zone["low"] + max_band, max(z["high"], new_zone["high"]))
                z["created_ts"] = new_zone["created_ts"]
                z["confirmed_ts"] = new_zone["confirmed_ts"]
                z["last_touched_ts"] = new_zone["last_touched_ts"]
                z["touches"] = 0
                z["weakened"] = False
                z["rejection"] = new_zone["rejection"]
                z["tag"] = new_zone["tag"]
            return zones
    zones.append(new_zone)
    return zones


def compute_bucko_chart_state(
    buckets_5s: dict[int, list],
    *,
    tf_seconds: int = 10,
    max_bars: int = 180,
    show_c_signals: bool = False,
    require_bias_alignment: bool = False,
    market_context: dict | None = None,
    now_ts: float | None = None,
) -> dict:
    """Compute causal candles, supply/demand zones, FVGs, Oracle telemetry & A/B/C signals."""
    if tf_seconds not in (5, 10, 15):
        raise ValueError("tf_seconds must be 5, 10, or 15")

    sorted_5s = sorted(buckets_5s)
    bars_10s, bars_15s = _rollup_5s_buckets(sorted_5s, buckets_5s)
    if tf_seconds == 5:
        bars = _build_5s_bars_with_flow(sorted_5s, buckets_5s)
    elif tf_seconds == 10:
        bars = bars_10s
    else:
        bars = bars_15s

    sess = utc_session_info(now_ts)
    if not bars:
        return {
            "tf_seconds": tf_seconds,
            "bars": [],
            "supply_zones": [],
            "demand_zones": [],
            "fvgs": [],
            "signals": [],
            "oracle": {"status": "waiting_for_trades"},
            "market": market_context or {},
            "session": sess,
        }

    # Build 15s lookup for 4-timeframe alignment (15s, 1m, 3m, 15m)
    bar15_close_ts = [b["close_ts"] for b in bars_15s]
    bar15_closes = [b["close"] for b in bars_15s]

    # Compute rolling 15s/30s/60s flow on 15s bars too if needed
    if tf_seconds == 15:
        for bar in bars:
            end_ts = bar["close_ts"]
            for win in (15, 30, 60):
                b_sum = 0.0
                s_sum = 0.0
                for t5 in range(end_ts - win, end_ts, 5):
                    bkt = buckets_5s.get(t5)
                    if bkt is not None:
                        b_sum += bkt[4]
                        s_sum += bkt[5]
                bar[f"buy_{win}s"] = b_sum
                bar[f"sell_{win}s"] = s_sum

    supply_zones: list[dict] = []
    demand_zones: list[dict] = []
    bull_fvgs: list[dict] = []
    bear_fvgs: list[dict] = []
    signals: list[dict] = []

    step_1m = 60 // tf_seconds
    step_3m = 180 // tf_seconds
    step_15m = 900 // tf_seconds
    warmup = step_15m

    latest_oracle: dict = {}

    for i in range(2, len(bars)):
        b = bars[i]
        prev = bars[i - 1]
        prev2 = bars[i - 2]

        # Local volatility scale for zone thickness and minimum zone separation
        win6 = bars[max(0, i - step_1m + 1) : i + 1]
        local_range = max(x["high"] for x in win6) - min(x["low"] for x in win6)
        max_band = max(4.0, min(14.0, 0.25 * local_range))
        min_gap = max(12.0, 0.30 * local_range)

        # 1. Causal 3-bar swing pivot confirmed at bar i close (pivot is i-1)
        piv_body = abs(prev["close"] - prev["open"])
        if prev["high"] > prev2["high"] and prev["high"] > b["high"]:
            body_top = max(prev["open"], prev["close"])
            upper_wick = prev["high"] - body_top
            is_rej = upper_wick > 0.0 and upper_wick >= 2.0 * piv_body
            band_low = max(prev["high"] - max_band, min(body_top, prev["high"] - 2.0))
            supply_zones = _upsert_zone(
                supply_zones,
                {
                    "id": f"S-{prev['ts']}",
                    "kind": "supply",
                    "tag": "SR" if is_rej else "S",
                    "rejection": is_rej,
                    "level": prev["high"],
                    "low": min(band_low, prev["high"]),
                    "high": prev["high"],
                    "touches": 0,
                    "created_ts": prev["ts"],
                    "confirmed_ts": b["close_ts"],
                    "last_touched_ts": b["close_ts"],
                    "weakened": False,
                },
                kind="supply",
                min_gap=min_gap,
                max_band=max_band,
            )

        if prev["low"] < prev2["low"] and prev["low"] < b["low"]:
            body_bot = min(prev["open"], prev["close"])
            lower_wick = body_bot - prev["low"]
            is_rej = lower_wick > 0.0 and lower_wick >= 2.0 * piv_body
            band_high = min(prev["low"] + max_band, max(body_bot, prev["low"] + 2.0))
            demand_zones = _upsert_zone(
                demand_zones,
                {
                    "id": f"D-{prev['ts']}",
                    "kind": "demand",
                    "tag": "DR" if is_rej else "D",
                    "rejection": is_rej,
                    "level": prev["low"],
                    "low": prev["low"],
                    "high": max(band_high, prev["low"]),
                    "touches": 0,
                    "created_ts": prev["ts"],
                    "confirmed_ts": b["close_ts"],
                    "last_touched_ts": b["close_ts"],
                    "weakened": False,
                },
                kind="demand",
                min_gap=min_gap,
                max_band=max_band,
            )

        # 2. Causal 3-candle Fair Value Gaps (unfilled gaps)
        if b["low"] > prev2["high"]:
            bull_fvgs.append(
                {
                    "kind": "bull_fvg",
                    "low": prev2["high"],
                    "high": b["low"],
                    "ts": prev["ts"],
                }
            )
            bull_fvgs = bull_fvgs[-8:]
        elif b["high"] < prev2["low"]:
            bear_fvgs.append(
                {
                    "kind": "bear_fvg",
                    "low": b["high"],
                    "high": prev2["low"],
                    "ts": prev["ts"],
                }
            )
            bear_fvgs = bear_fvgs[-8:]

        # Prune filled FVGs
        bull_fvgs = [f for f in bull_fvgs if f["ts"] == prev["ts"] or b["low"] > f["low"]]
        bear_fvgs = [f for f in bear_fvgs if f["ts"] == prev["ts"] or b["high"] < f["high"]]

        # 3. Zone touch-count weakening (tests within $5 without breaking)
        for z in supply_zones:
            if z["confirmed_ts"] < b["close_ts"] and b["high"] >= z["level"] - 5.0 and b["close"] <= z["level"]:
                z["touches"] += 1
                z["last_touched_ts"] = b["close_ts"]
                z["weakened"] = z["touches"] >= 1
        for z in demand_zones:
            if z["confirmed_ts"] < b["close_ts"] and b["low"] <= z["level"] + 5.0 and b["close"] >= z["level"]:
                z["touches"] += 1
                z["last_touched_ts"] = b["close_ts"]
                z["weakened"] = z["touches"] >= 1

        # 4. Identify broken or cleanly rejected zones on bar i before pruning
        broken_supply = [
            z
            for z in supply_zones
            if z["confirmed_ts"] < b["close_ts"] and prev["close"] <= z["level"] < b["close"]
        ]
        broken_demand = [
            z
            for z in demand_zones
            if z["confirmed_ts"] < b["close_ts"] and prev["close"] >= z["level"] > b["close"]
        ]
        rejected_supply = [
            z
            for z in supply_zones
            if z["confirmed_ts"] < b["close_ts"]
            and b["high"] >= z["level"] - 5.0
            and b["close"] < b["open"]
            and b["close"] <= z["level"]
        ]
        rejected_demand = [
            z
            for z in demand_zones
            if z["confirmed_ts"] < b["close_ts"]
            and b["low"] <= z["level"] + 5.0
            and b["close"] > b["open"]
            and b["close"] >= z["level"]
        ]

        # Remove broken, exhausted (>=4 touches & price pulled away), or stale (>30m untouched) zones
        supply_zones = [
            z
            for z in supply_zones
            if (
                z["confirmed_ts"] == b["close_ts"]
                or (
                    b["close"] <= z["level"]
                    and not (z["touches"] >= 4 and (z["level"] - b["close"]) > 10.0)
                    and (b["close_ts"] - z["last_touched_ts"]) <= 1800
                )
            )
        ]
        demand_zones = [
            z
            for z in demand_zones
            if (
                z["confirmed_ts"] == b["close_ts"]
                or (
                    b["close"] >= z["level"]
                    and not (z["touches"] >= 4 and (b["close"] - z["level"]) > 10.0)
                    and (b["close_ts"] - z["last_touched_ts"]) <= 1800
                )
            )
        ]
        # Keep only the 4 nearest supply zones above price and 4 nearest demand zones below price
        supply_zones = sorted(supply_zones, key=lambda z: abs(z["level"] - b["close"]))[:4]
        demand_zones = sorted(demand_zones, key=lambda z: abs(z["level"] - b["close"]))[:4]

        if i < warmup:
            continue

        # 5. Chop gate & dollar flow
        recent_60 = bars[max(0, i - step_1m + 1) : i + 1]
        range_60s = max(x["high"] for x in recent_60) - min(x["low"] for x in recent_60)
        recent_3m = bars[max(0, i - step_3m + 1) : i + 1]
        rets_3m = [
            math.log(recent_3m[k]["close"] / recent_3m[k - 1]["close"])
            for k in range(1, len(recent_3m))
            if recent_3m[k - 1]["close"] > 0 and recent_3m[k]["close"] > 0
        ]
        eff_denom = sum(abs(r) for r in rets_3m)
        efficiency_3m = abs(sum(rets_3m)) / eff_denom if eff_denom > 1e-12 else 0.0
        chop_clear = range_60s >= 25.0 and efficiency_3m >= 0.15

        buy_15s = float(b.get("buy_15s", b["buy_usd"]))
        sell_15s = float(b.get("sell_15s", b["sell_usd"]))
        buy_30s = float(b.get("buy_30s", 0.0))
        sell_30s = float(b.get("sell_30s", 0.0))
        buy_60s = float(b.get("buy_60s", 0.0))
        sell_60s = float(b.get("sell_60s", 0.0))
        tot_30s = buy_30s + sell_30s
        volume_ok = tot_30s >= 30000.0

        # 6. 4-timeframe alignment (15s, 1m, 3m, 15m)
        j15 = bisect_right(bar15_close_ts, b["close_ts"]) - 1
        if j15 >= 1 and (b["close_ts"] - bar15_close_ts[j15]) <= 30:
            dir_15s = 1 if bar15_closes[j15] > bar15_closes[j15 - 1] else -1
            chg_15s = bar15_closes[j15] - bar15_closes[j15 - 1]
        else:
            dir_15s = 1 if b["close"] > prev["close"] else -1
            chg_15s = b["close"] - prev["close"]

        c_1m = bars[i - step_1m]["close"]
        c_3m = bars[i - step_3m]["close"]
        c_15m = bars[i - step_15m]["close"]
        dir_1m = 1 if b["close"] > c_1m else -1
        dir_3m = 1 if b["close"] > c_3m else -1
        dir_15m = 1 if b["close"] > c_15m else -1
        mtf_sum = dir_15s + dir_1m + dir_3m + dir_15m

        overhead = [z["level"] for z in supply_zones if z["level"] > b["close"]]
        below = [z["level"] for z in demand_zones if z["level"] < b["close"]]
        room_up = (min(overhead) - b["close"]) if overhead else None
        room_down = (b["close"] - max(below)) if below else None

        # Directional lean & invalidation state
        flow_dir = 1 if buy_30s > 1.2 * sell_30s else (-1 if sell_30s > 1.2 * buy_30s else 0)
        if not volume_ok or not chop_clear:
            lean = "WAIT / CHOP"
        elif mtf_sum >= 2 and flow_dir == 1:
            lean = "BULLISH"
        elif mtf_sum <= -2 and flow_dir == -1:
            lean = "BEARISH"
        elif (mtf_sum >= 2 and flow_dir == -1) or (mtf_sum <= -2 and flow_dir == 1):
            lean = "INVALIDATED (Flow vs TF)"
        else:
            lean = "MIXED / WAIT"

        if i == len(bars) - 1:
            fresh_up_near = any(
                (not z["weakened"]) and 0.0 < (z["level"] - b["close"]) <= 15.0
                for z in supply_zones
            )
            fresh_dn_near = any(
                (not z["weakened"]) and 0.0 < (b["close"] - z["level"]) <= 15.0
                for z in demand_zones
            )
            into_fresh = (
                (lean == "BULLISH" and fresh_up_near)
                or (lean == "BEARISH" and fresh_dn_near)
                or (mtf_sum >= 2 and fresh_up_near)
                or (mtf_sum <= -2 and fresh_dn_near)
            )
            latest_oracle = {
                "price": b["close"],
                "bar_ts": b["ts"],
                "bar_close_ts": b["close_ts"],
                "tf": {
                    "15s": {"dir": dir_15s, "delta": round(chg_15s, 2)},
                    "1m": {"dir": dir_1m, "delta": round(b["close"] - c_1m, 2)},
                    "3m": {"dir": dir_3m, "delta": round(b["close"] - c_3m, 2)},
                    "15m": {"dir": dir_15m, "delta": round(b["close"] - c_15m, 2)},
                },
                "mtf_sum": mtf_sum,
                "flow": {
                    "buy_15s": round(buy_15s, 2),
                    "sell_15s": round(sell_15s, 2),
                    "buy_30s": round(buy_30s, 2),
                    "sell_30s": round(sell_30s, 2),
                    "buy_60s": round(buy_60s, 2),
                    "sell_60s": round(sell_60s, 2),
                    "volume_ok": volume_ok,
                },
                "chop": {
                    "range_60s": round(range_60s, 2),
                    "efficiency_3m": round(efficiency_3m, 3),
                    "clear": chop_clear,
                },
                "room_up": round(room_up, 2) if room_up is not None else None,
                "room_down": round(room_down, 2) if room_down is not None else None,
                "into_fresh_zone": into_fresh,
                "lean": lean,
            }

        # 7. Evaluate 11-confluence A/B/C signal if a zone event occurred & next bar (continuation) exists
        if i >= len(bars) - 1:
            continue
        nxt = bars[i + 1]
        if nxt["ts"] - b["ts"] != tf_seconds:
            continue

        candidates: list[tuple[str, str, list[dict]]] = []
        if broken_supply:
            candidates.append(("YES", "break_supply", broken_supply))
        if rejected_demand:
            candidates.append(("YES", "reject_demand", rejected_demand))
        if broken_demand:
            candidates.append(("NO", "break_demand", broken_demand))
        if rejected_supply:
            candidates.append(("NO", "reject_supply", rejected_supply))

        for side, setup_kind, zones_hit in candidates:
            if require_bias_alignment:
                if side == "YES" and dir_15m != 1:
                    continue
                if side == "NO" and dir_15m != -1:
                    continue

            is_yes = side == "YES"
            weakened_hit = any(z["touches"] >= 1 for z in zones_hit)
            room_val = room_up if is_yes else room_down
            room_ok = room_val is None or room_val >= 15.0
            fvg_ok = (
                any(f["low"] <= b["close"] <= f["high"] + 15.0 for f in bull_fvgs)
                if is_yes
                else any(f["low"] - 15.0 <= b["close"] <= f["high"] for f in bear_fvgs)
            )
            flow_30_ok = (buy_30s > 1.5 * sell_30s) if is_yes else (sell_30s > 1.5 * buy_30s)
            flow_15_60_ok = (
                (buy_15s >= sell_15s and buy_60s >= sell_60s)
                if is_yes
                else (sell_15s >= buy_15s and sell_60s >= buy_60s)
            )
            mtf_ok = (mtf_sum >= 2) if is_yes else (mtf_sum <= -2)
            mtf_full = (mtf_sum == 4) if is_yes else (mtf_sum == -4)
            cont_ok = (nxt["close"] > b["close"]) if is_yes else (nxt["close"] < b["close"])

            checks = [
                True,  # 1. Zone trigger
                weakened_hit,  # 2. Zone weakened by prior touch
                room_ok,  # 3. Room to next opposing zone
                fvg_ok,  # 4. FVG confluence
                range_60s >= 25.0,  # 5. Chop range floor
                efficiency_3m >= 0.15,  # 6. 3m efficiency
                volume_ok,  # 7. Dead-volume floor >= $30k
                flow_30_ok,  # 8. 30s aggressive dollar imbalance
                flow_15_60_ok,  # 9. 15s + 60s flow confirmation
                mtf_ok,  # 10. 4-TF alignment >= 2
                cont_ok,  # 11. 10-15s continuation follow-through
            ]
            score = sum(1 for ok in checks if ok)
            if mtf_full and score < 11:
                score = min(11, score + 1)

            if cont_ok and score >= 9:
                grade = "A"
            elif cont_ok and score >= 7:
                grade = "B"
            else:
                grade = "C"

            # Fresh-Zone Block: downgrade A/B to C if within $15 of fresh solid (t=0) opposing zone
            fresh_zone_blocked = False
            if grade in ("A", "B"):
                if is_yes and any(
                    (not z["weakened"]) and 0.0 < (z["level"] - b["close"]) <= 15.0
                    for z in supply_zones
                ):
                    grade = "C"
                    fresh_zone_blocked = True
                elif (not is_yes) and any(
                    (not z["weakened"]) and 0.0 < (b["close"] - z["level"]) <= 15.0
                    for z in demand_zones
                ):
                    grade = "C"
                    fresh_zone_blocked = True

            if grade == "C" and not show_c_signals:
                if fresh_zone_blocked and latest_oracle:
                    latest_oracle["recent_fresh_block"] = True
                continue

            signals.append(
                {
                    "ts": nxt["ts"],
                    "close_ts": nxt["close_ts"],
                    "price": nxt["close"],
                    "side": side,
                    "grade": grade,
                    "score": score,
                    "setup": setup_kind,
                    "mtf_sum": mtf_sum,
                    "weakened": weakened_hit,
                    "continuation": cont_ok,
                    "fresh_zone_blocked": fresh_zone_blocked,
                    "buy_30s": round(buy_30s, 0),
                    "sell_30s": round(sell_30s, 0),
                }
            )
            break  # One signal per bar

    visible_bars = bars[-max_bars:]
    min_vis_ts = visible_bars[0]["ts"]
    visible_signals = [s for s in signals if s["ts"] >= min_vis_ts]
    if latest_oracle and any(s.get("fresh_zone_blocked") for s in visible_signals[-5:]):
        latest_oracle["recent_fresh_block"] = True

    ctx = dict(market_context or {})
    now_ref = time.time() if now_ts is None else float(now_ts)
    last_bar_close = float(bars[-1]["close_ts"])
    bar_age_s = round(max(0.0, now_ref - last_bar_close), 1)
    bars_stale = bar_age_s > 60.0
    brti_age_s = ctx.get("brti_age_s")
    has_fresh_brti = ctx.get("brti") is not None and not ctx.get("brti_stale")

    if latest_oracle:
        latest_oracle["fresh_zone_blocked"] = any(
            s.get("fresh_zone_blocked") for s in visible_signals[-5:]
        )

    bar_spot = float(latest_oracle["price"]) if latest_oracle else float(bars[-1]["close"])
    if has_fresh_brti:
        ref_spot = float(ctx["brti"])
        ref_src = "BRTI"
        spot_fresh = True
    elif ctx.get("micro_spot") is not None:
        ref_spot = float(ctx["micro_spot"])
        ref_src = "Coinbase L2 fallback"
        spot_fresh = True
    else:
        ref_spot = bar_spot
        ref_src = "Spot fallback (stale)" if bars_stale else "Spot fallback"
        spot_fresh = not bars_stale

    # Do not compute live Kalshi Fair/Edge metrics from frozen spot/candles
    if not spot_fresh and (ctx.get("brti_stale") or now_ts is not None):
        analytics = {
            "spot": round(ref_spot, 2),
            "spot_source": ref_src,
            "stale_spot": True,
            "yes_expensive": ctx.get("yes_ask") is not None and float(ctx["yes_ask"]) > 0.80,
            "no_expensive": ctx.get("no_ask") is not None and float(ctx["no_ask"]) > 0.80,
        }
    else:
        lean_str = latest_oracle.get("lean", "") if latest_oracle else ""
        lean_side = "YES" if lean_str == "BULLISH" else ("NO" if lean_str == "BEARISH" else "")
        recent_closes = [x["close"] for x in bars[-max(12, step_15m) :]]
        win60 = bars[-max(1, 60 // tf_seconds) :]
        fallback_range60 = max(x["high"] for x in win60) - min(x["low"] for x in win60)
        range_60s_val = float(latest_oracle["chop"]["range_60s"]) if latest_oracle else float(fallback_range60)
        analytics = compute_contract_analytics(
            spot=ref_spot,
            spot_source=ref_src,
            strike=float(ctx["strike"]) if ctx.get("strike") is not None else None,
            remaining_s=float(ctx["remaining_s"]) if ctx.get("remaining_s") is not None else None,
            range_60s=range_60s_val,
            recent_closes=recent_closes,
            tf_seconds=tf_seconds,
            lean_side=lean_side,
            yes_ask=ctx.get("yes_ask"),
            no_ask=ctx.get("no_ask"),
            observed_integral=ctx.get("observed_integral"),
        )

    feed_health = {
        "bar_age_s": bar_age_s,
        "bars_stale": bool(ctx.get("brti_stale") is not None and bars_stale),
        "brti_age_s": brti_age_s,
        "brti_stale": bool(ctx.get("brti_stale", False)),
        "candles_source": ctx.get("candles_source", "coinbase_db"),
        "quote_source": ctx.get("quote_source", "none"),
    }

    return {
        "tf_seconds": tf_seconds,
        "bars": visible_bars,
        "supply_zones": supply_zones,
        "demand_zones": demand_zones,
        "fvgs": bull_fvgs + bear_fvgs,
        "signals": visible_signals[-40:],
        "oracle": latest_oracle,
        "market": ctx,
        "analytics": analytics,
        "feed_health": feed_health,
        "session": sess,
    }


class LiveTradeFeed:
    """Incremental read-only reader of Coinbase trades + BRTI + Kalshi context (with REST trade fallback)."""

    def __init__(self, root: Path = ROOT, *, lookback_rows: int = 350_000, paper_feed=None, enable_rest_fallback: bool = True):
        self.root = Path(root)
        self.lookback_rows = lookback_rows
        self.paper_feed = paper_feed
        self.enable_rest_fallback = enable_rest_fallback
        self.buckets_5s: dict[int, list] = {}
        self.fallback_buckets_5s: dict[int, list] = {}
        self._rest_seen_ids: set[int] = set()
        self._last_rest_poll_mono: float = 0.0
        self._candles_source: str = "coinbase_db"
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "BTC15-bucko-chart/1.0"})
        self.last_rowid: int = 0
        self.newest_db_ts: float = 0.0
        self.lock = threading.Lock()
        self._last_poll_mono: float = 0.0
        self._load_initial()

    def _ingest_rows(self, rows, *, target_buckets: dict[int, list] | None = None, update_db_watermark: bool = True) -> None:
        dest = self.buckets_5s if target_buckets is None else target_buckets
        for rowid, ts_raw, px_raw, sz_raw, side_raw in rows:
            if update_db_watermark and rowid > self.last_rowid:
                self.last_rowid = int(rowid)
            if ts_raw is None or px_raw is None or sz_raw is None:
                continue
            ts = float(ts_raw)
            px = float(px_raw)
            sz = float(sz_raw)
            if px <= 0 or sz < 0 or not math.isfinite(ts) or not math.isfinite(px):
                continue
            if update_db_watermark and ts > self.newest_db_ts:
                self.newest_db_ts = ts
            b5 = int(ts // 5) * 5
            notional = px * sz
            is_buy = side_raw == "buy"
            is_sell = side_raw == "sell"
            bkt = dest.get(b5)
            if bkt is None:
                dest[b5] = [
                    px,
                    px,
                    px,
                    px,
                    notional if is_buy else 0.0,
                    notional if is_sell else 0.0,
                    1,
                ]
            else:
                if px > bkt[1]:
                    bkt[1] = px
                if px < bkt[2]:
                    bkt[2] = px
                bkt[3] = px
                if is_buy:
                    bkt[4] += notional
                elif is_sell:
                    bkt[5] += notional
                bkt[6] += 1

    def _prune(self, keep_seconds: int = 10_800) -> None:
        for store in (self.buckets_5s, self.fallback_buckets_5s):
            if not store:
                continue
            newest = max(store)
            cutoff = newest - keep_seconds
            stale = [k for k in store if k < cutoff]
            for k in stale:
                del store[k]
        if len(self._rest_seen_ids) > 20_000:
            newest_ids = sorted(self._rest_seen_ids)[-5_000:]
            self._rest_seen_ids = set(newest_ids)

    def _poll_coinbase_rest_fallback(self, now: float) -> None:
        """Fetch live public Coinbase Exchange trades in-memory if DB trade recording lags >15s."""
        if not self.enable_rest_fallback:
            return
        now_m = time.monotonic()
        if now_m - self._last_rest_poll_mono < 2.0:
            return
        self._last_rest_poll_mono = now_m
        try:
            resp = self._session.get(
                "https://api.exchange.coinbase.com/products/BTC-USD/trades",
                params={"limit": 500},
                timeout=3.0,
            )
            if resp.status_code != 200:
                return
            items = resp.json()
            if not isinstance(items, list):
                return
            new_rows = []
            for it in reversed(items):
                tid = int(it["trade_id"])
                if tid in self._rest_seen_ids:
                    continue
                self._rest_seen_ids.add(tid)
                at = datetime.fromisoformat(str(it["time"]).replace("Z", "+00:00")).timestamp()
                if at <= self.newest_db_ts:
                    continue
                # Coinbase REST /trades side is maker side; taker aggressor is opposite.
                taker = "buy" if it.get("side") == "sell" else "sell"
                new_rows.append((0, at, float(it["price"]), float(it["size"]), taker))
            if new_rows:
                self._ingest_rows(new_rows, target_buckets=self.fallback_buckets_5s, update_db_watermark=False)
                self._prune()
                self._candles_source = "coinbase_rest_fallback"
        except Exception:
            pass

    def _load_initial(self) -> None:
        conn = open_ro_sqlite(self.root / "data" / "research.sqlite3", row_factory=False)
        if conn is None:
            return
        try:
            mx_row = conn.execute("SELECT MAX(rowid) FROM trades").fetchone()
            mx = int(mx_row[0]) if mx_row and mx_row[0] is not None else 0
            start_id = max(0, mx - self.lookback_rows)
            # Unary +venue forces INTEGER PRIMARY KEY (rowid>?) seek instead of scanning 25M rows via (venue, trade_id)
            rows = conn.execute(
                "SELECT rowid, received_at, price, size, taker_side FROM trades "
                "WHERE rowid > ? AND +venue='coinbase' ORDER BY rowid ASC",
                (start_id,),
            ).fetchall()
            self._ingest_rows(rows)
            if mx > self.last_rowid:
                self.last_rowid = mx
            self._prune()
        finally:
            conn.close()

    def refresh(self) -> None:
        now_m = time.monotonic()
        if now_m - self._last_poll_mono < 0.5:
            return
        self._last_poll_mono = now_m
        conn = open_ro_sqlite(self.root / "data" / "research.sqlite3", row_factory=False)
        if conn is not None:
            try:
                newest = conn.execute("SELECT MAX(rowid) FROM trades").fetchone()
                newest_id = int(newest[0] or 0)
                # Browser tabs may be closed for hours while the recorder runs.
                # Resume from a bounded tail instead of loading millions of ticks
                # that will immediately be discarded by the chart's retention.
                start_id = max(self.last_rowid, newest_id - self.lookback_rows)
                rows = conn.execute(
                    "SELECT rowid, received_at, price, size, taker_side FROM trades "
                    "WHERE rowid > ? AND +venue='coinbase' ORDER BY rowid ASC",
                    (start_id,),
                ).fetchall()
                if rows:
                    self._ingest_rows(rows)
                    self._prune()
                    self._candles_source = "coinbase_db"
                self.last_rowid = max(self.last_rowid, newest_id)
            finally:
                conn.close()
        now = time.time()
        if now - self.newest_db_ts > 15.0:
            self._poll_coinbase_rest_fallback(now)
        else:
            self._candles_source = "coinbase_db"

    def _merged_buckets(self) -> dict[int, list]:
        if not self.fallback_buckets_5s:
            return self.buckets_5s
        db_b5_cut = int(self.newest_db_ts // 5) * 5 if self.newest_db_ts > 0 else -1
        merged = dict(self.buckets_5s)
        for b5, val in self.fallback_buckets_5s.items():
            if b5 > db_b5_cut:
                merged[b5] = val
        return merged

    def _market_context(self) -> dict:
        ctx: dict = {"candles_source": self._candles_source}
        now = time.time()

        # 1. Check live KalshiFastBookFeed WebSocket (if wired from /paper desk)
        if self.paper_feed is not None:
            try:
                pq = self.paper_feed.current_quote()
                if pq and not pq.get("stale") and pq.get("strike") and pq.get("remaining_s", 0) > 0:
                    ctx["ticker"] = pq.get("ticker")
                    ctx["strike"] = float(pq["strike"])
                    ctx["remaining_s"] = round(float(pq["remaining_s"]), 1)
                    ctx["close_time"] = pq.get("close_time")
                    ctx["quote_at"] = pq.get("updated_at")
                    ctx["yes_bid"] = pq.get("yes_bid")
                    ctx["yes_ask"] = pq.get("yes_ask")
                    ctx["no_bid"] = pq.get("no_bid")
                    ctx["no_ask"] = pq.get("no_ask")
                    ctx["quote_source"] = pq.get("source") or "kalshi_ws"
            except Exception:
                pass

        # 2. Check live shadow status.json if live WS wasn't populated
        shadow_path = self.root / "data" / "reports" / "late_window_shadow" / "status.json"
        if "ticker" not in ctx and shadow_path.exists():
            try:
                st = json.loads(shadow_path.read_text(encoding="utf-8"))
                st_ts = float(st.get("updated_at") or 0.0)
                age_s = max(0.0, now - st_ts)
                for lt in st.get("live_targets", []):
                    if lt.get("venue") == "kalshi_direct" and lt.get("remaining_s") is not None:
                        adj_rem = float(lt["remaining_s"]) - age_s
                        if adj_rem > 0 and age_s <= 30.0:
                            ctx["ticker"] = lt.get("ticker")
                            ctx["strike"] = lt.get("strike")
                            ctx["remaining_s"] = round(adj_rem, 1)
                            ctx["close_time"] = now + adj_rem
                            ctx["shadow_updated_at"] = st_ts
                            ctx["quote_source"] = "late_window_shadow"
                            if lt.get("ask") is not None and lt.get("side") in ("YES", "NO"):
                                if lt["side"] == "YES":
                                    ctx["yes_ask"] = float(lt["ask"])
                                else:
                                    ctx["no_ask"] = float(lt["ask"])
                        break
            except Exception:
                pass

        r_conn = open_ro_sqlite(self.root / "data" / "research.sqlite3")
        if r_conn is not None:
            try:
                br = r_conn.execute(
                    "SELECT event_at, payload FROM samples WHERE source='brti' "
                    "ORDER BY event_at DESC LIMIT 1"
                ).fetchone()
                if br:
                    p = json.loads(br["payload"])
                    br_at = float(br["event_at"])
                    br_age = round(max(0.0, now - br_at), 1)
                    ctx["brti_at"] = br_at
                    ctx["brti_age_s"] = br_age
                    ctx["brti_stale"] = br_age > 30.0
                    if not ctx["brti_stale"]:
                        ctx["brti"] = float(p["value"])
                    else:
                        ctx["brti_last"] = float(p["value"])
                cm = r_conn.execute(
                    "SELECT event_at, payload FROM samples WHERE source='coinbase_micro' "
                    "AND event_at>=? ORDER BY event_at DESC LIMIT 1",
                    (now - 30.0,),
                ).fetchone()
                if cm:
                    ctx["micro_spot"] = float(json.loads(cm["payload"])["mid"])
                if ctx.get("close_time") and 0.0 < float(ctx.get("remaining_s", 999)) < 60.0 and not ctx.get("brti_stale"):
                    start_w = float(ctx["close_time"]) - 60.0
                    brows = r_conn.execute(
                        "SELECT event_at, available_at, json_extract(payload, '$.value') "
                        "FROM samples WHERE source='brti' AND event_at>=? AND event_at<=? "
                        "ORDER BY event_at ASC, available_at ASC",
                        (start_w - 2.0, now),
                    ).fetchall()
                    if brows:
                        arr = np.asarray(brows, dtype=float)
                        integ = _causal_brti_integral(arr[:, 0], arr[:, 1], arr[:, 2], start_w, now)
                        if integ is not None:
                            ctx["observed_integral"] = float(integ)
            except Exception:
                pass
            finally:
                r_conn.close()

        l_conn = open_ro_sqlite(self.root / "data" / "lead.sqlite3")
        if l_conn is not None:
            try:
                q = l_conn.execute(
                    "SELECT * FROM quotes ORDER BY received_at DESC LIMIT 1"
                ).fetchone()
                if q and (ctx.get("ticker") is None or ctx.get("ticker") == q["ticker"]):
                    ctx.setdefault("ticker", q["ticker"])
                    ctx.setdefault("quote_source", "lead_db")
                    if "yes_ask" not in ctx or ctx.get("yes_ask") is None:
                        ctx["quote_at"] = float(q["quote_at"])
                        ctx["yes_bid"] = float(q["yes_bid"]) if q["yes_bid"] is not None else None
                        ctx["yes_ask"] = float(q["yes_ask"]) if q["yes_ask"] is not None else ctx.get("yes_ask")
                        ctx["no_bid"] = float(q["no_bid"]) if q["no_bid"] is not None else None
                        ctx["no_ask"] = float(q["no_ask"]) if q["no_ask"] is not None else ctx.get("no_ask")
            except Exception:
                pass
            finally:
                l_conn.close()

        if "strike" not in ctx:
            p_conn = open_ro_sqlite(self.root / "data" / "paper.sqlite3")
            if p_conn is not None:
                try:
                    mf = p_conn.execute(
                        "SELECT details FROM minute_forecasts ORDER BY cutoff DESC LIMIT 1"
                    ).fetchone()
                    if mf:
                        d = json.loads(mf["details"])
                        ctx.setdefault("ticker", d.get("ticker"))
                        ctx["strike"] = d.get("target")
                        if d.get("close_time"):
                            ctx["remaining_s"] = round(float(d["close_time"]) - now, 1)
                except Exception:
                    pass
                finally:
                    p_conn.close()
        return ctx

    def snapshot(
        self,
        *,
        tf_seconds: int = 10,
        show_c_signals: bool = False,
        require_bias_alignment: bool = False,
    ) -> dict:
        with self.lock:
            self.refresh()
            ctx = self._market_context()
            return compute_bucko_chart_state(
                self._merged_buckets(),
                tf_seconds=tf_seconds,
                show_c_signals=show_c_signals,
                require_bias_alignment=require_bias_alignment,
                market_context=ctx,
                now_ts=time.time(),
            )


CHART_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BTC15 Bucko-Style Live Chart (Manual Research Tool)</title>
<style>
  :root{--bg:#0b111a;--panel:#111a27;--border:#233247;--text:#e8f0fb;--muted:#8ea3bd;--green:#26a69a;--red:#ef5350;--gold:#f6c358;--cyan:#5ce1e6}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font:13px/1.45 system-ui,-apple-system,sans-serif;overflow:hidden}
  header{display:flex;align-items:center;justify-content:space-between;padding:8px 14px;background:var(--panel);border-bottom:1px solid var(--border);gap:12px;flex-wrap:wrap}
  .title{font-weight:700;font-size:15px;color:var(--cyan)}
  .controls{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  button,label.toggle{background:#182436;color:var(--text);border:1px solid var(--border);padding:5px 10px;border-radius:6px;cursor:pointer;font-size:12px;display:inline-flex;align-items:center;gap:5px}
  button.active{border-color:var(--cyan);color:var(--cyan);background:#152c3c}
  .warn{background:#2d1a1a;color:#ffadad;border-bottom:1px solid #592b2b;padding:5px 14px;font-size:12px}
  .layout{display:grid;grid-template-columns:1fr 340px;height:calc(100vh - 76px)}
  .chart-wrap{position:relative;background:var(--bg);overflow:hidden}
  canvas{display:block;width:100%;height:100%;cursor:crosshair}
  .hud{position:absolute;top:10px;left:12px;background:rgba(17,26,39,.86);border:1px solid var(--border);border-radius:6px;padding:6px 10px;pointer-events:none;font-size:12px}
  aside{background:var(--panel);border-left:1px solid var(--border);padding:12px;overflow-y:auto;display:flex;flex-direction:column;gap:12px}
  .card{background:#0e1622;border:1px solid var(--border);border-radius:8px;padding:10px}
  .card h3{margin:0 0 8px 0;font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
  .tf-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;text-align:center}
  .tf-box{padding:6px;border-radius:6px;border:1px solid var(--border);background:#121d2d}
  .up{color:var(--green)} .dn{color:var(--red)} .neutral{color:var(--gold)}
  .bar-bg{height:8px;background:#263549;border-radius:4px;overflow:hidden;margin:4px 0}
  .bar-buy{height:100%;background:var(--green);transition:width .25s}
  .kv{display:flex;justify-content:space-between;margin:3px 0}
  .pill{display:inline-block;padding:2px 7px;border-radius:4px;font-weight:700;font-size:11px}
  .pill-ok{background:#12382f;color:#58e1bb} .pill-bad{background:#3a1d22;color:#ff8f8f} .pill-warn{background:#3a2f16;color:#ffd074}
  .sig-row{display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid #1b283a;font-size:12px}
</style>
</head>
<body>
<header>
  <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
    <span class="title">BTC15 Bucko-Style Live Terminal</span>
    <span id="hdr-price" style="font-weight:700">--</span>
    <span id="hdr-session" class="pill pill-ok">--</span>
    <span id="hdr-session-warn" class="pill pill-warn" style="display:none"></span>
  </div>
  <div class="controls">
    <button id="btn-5s" onclick="setTf(5)">5s</button>
    <button id="btn-10s" class="active" onclick="setTf(10)">10s</button>
    <button id="btn-15s" onclick="setTf(15)">15s</button>
    <label class="toggle"><input type="checkbox" id="chk-fvg" checked onchange="draw()"> FVGs</label>
    <label class="toggle"><input type="checkbox" id="chk-bias" onchange="poll()"> Require 15m Bias</label>
    <label class="toggle"><input type="checkbox" id="chk-c" onchange="poll()"> Show C Signals</label>
    <button onclick="resetView()">Follow Live</button>
  </div>
</header>
<div class="warn" id="top-warn">
  <b>Manual Research Chart Only (Never Places Orders):</b> Automated 5s/10s/15s Supply (red) &amp; Demand (green) zones (dashed = weakened, <b>SR/DR</b> = wick rejection &ge;2x body), FVGs, 4-TF alignment, dollar flow &amp; chop gate. Historical automated Bucko scalping tested net negative (STOP); visual aid only.
</div>
<div class="warn" id="stale-warn" style="display:none;background:#4a151b;color:#ffd2d2;font-weight:700"></div>
<div class="layout">
  <div class="chart-wrap">
    <canvas id="chart"></canvas>
    <div class="hud" id="hud">Loading live Coinbase trades...</div>
  </div>
  <aside>
    <div class="card">
      <h3>Active Contract &amp; BRTI</h3>
      <div class="kv"><span>Ticker</span><b id="mkt-ticker">--</b></div>
      <div class="kv"><span>Strike</span><b id="mkt-strike" style="color:var(--gold)">--</b></div>
      <div class="kv"><span>Live BRTI</span><b id="mkt-brti">--</b></div>
      <div class="kv"><span>Gap (<span id="mkt-gap-src">--</span>)</span><b id="mkt-gap">--</b></div>
      <div class="kv"><span>Remaining / Needed</span><b id="mkt-theta">--</b></div>
      <div id="mkt-theta-warn" style="margin:3px 0;display:none"></div>
      <div class="kv"><span>YES Bid / Ask</span><b id="mkt-yes">--</b></div>
      <div class="kv"><span>NO Bid / Ask</span><b id="mkt-no">--</b></div>
      <div class="kv"><span>Fair vs Ask</span><b id="mkt-fair">--</b></div>
      <div class="kv"><span>Limit Exit Guide</span><b id="mkt-guide">--</b></div>
    </div>
    <div class="card">
      <h3>4-Timeframe Alignment</h3>
      <div class="tf-grid" id="tf-grid"></div>
      <div class="kv" style="margin-top:8px"><span>Directional Lean</span><b id="lean-badge">--</b></div>
    </div>
    <div class="card">
      <h3>Aggressive Dollar Flow (Buy vs Sell)</h3>
      <div id="flow-panel"></div>
    </div>
    <div class="card">
      <h3>Chop Gate &amp; Zone Room</h3>
      <div class="kv"><span>60s Range (floor $25)</span><b id="chop-range">--</b></div>
      <div class="kv"><span>3m Efficiency (floor 0.15)</span><b id="chop-eff">--</b></div>
      <div class="kv"><span>Chop Status</span><b id="chop-status">--</b></div>
      <div class="kv"><span>Room Up / Down</span><b id="zone-room">--</b></div>
      <div id="fresh-zone-note" style="margin-top:5px;display:none"></div>
    </div>
    <div class="card">
      <h3>Recent Signals (11-Confluence A/B/C)</h3>
      <div id="sig-list">Waiting for zone setup...</div>
    </div>
  </aside>
</div>
<script>
let state = null;
let tf = 10;
let viewCount = 85;
let panOffset = 0; // 0 = pinned to right edge
let hoverX = null, hoverY = null;
let dragging = false, dragStartX = 0, dragStartOffset = 0;

const canvas = document.getElementById('chart');
const ctx = canvas.getContext('2d');

function setTf(sec) {
  tf = sec;
  document.getElementById('btn-5s').classList.toggle('active', sec === 5);
  document.getElementById('btn-10s').classList.toggle('active', sec === 10);
  document.getElementById('btn-15s').classList.toggle('active', sec === 15);
  panOffset = 0;
  poll();
}

function resetView() { panOffset = 0; viewCount = 85; draw(); }

canvas.addEventListener('wheel', e => {
  e.preventDefault();
  viewCount = Math.max(25, Math.min(180, Math.round(viewCount * (e.deltaY > 0 ? 1.12 : 0.88))));
  draw();
}, {passive: false});
canvas.addEventListener('mousedown', e => { dragging = true; dragStartX = e.clientX; dragStartOffset = panOffset; });
window.addEventListener('mouseup', () => dragging = false);
canvas.addEventListener('mousemove', e => {
  const r = canvas.getBoundingClientRect();
  hoverX = e.clientX - r.left;
  hoverY = e.clientY - r.top;
  if (dragging && state && state.bars.length) {
    const pxPerBar = (r.width - 80) / viewCount;
    panOffset = Math.max(0, Math.min(state.bars.length - 20, Math.round(dragStartOffset + (e.clientX - dragStartX) / Math.max(4, pxPerBar))));
  }
  draw();
});
canvas.addEventListener('mouseleave', () => { hoverX = null; hoverY = null; draw(); });

function fmtUsd(v) {
  if (v >= 1e6) return '$' + (v/1e6).toFixed(2) + 'M';
  if (v >= 1e3) return '$' + (v/1e3).toFixed(1) + 'k';
  return '$' + v.toFixed(0);
}
function fmtTime(ts) {
  return new Date(ts * 1000).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'});
}

function draw() {
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.parentElement.getBoundingClientRect();
  canvas.width = Math.max(100, Math.floor(rect.width * dpr));
  canvas.height = Math.max(100, Math.floor(rect.height * dpr));
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const W = rect.width, H = rect.height;
  ctx.clearRect(0, 0, W, H);
  if (!state || !state.bars || !state.bars.length) return;

  const bars = state.bars;
  const endIdx = Math.max(1, bars.length - panOffset);
  const startIdx = Math.max(0, endIdx - viewCount);
  const vis = bars.slice(startIdx, endIdx);
  const padL = 14, padR = 78, padT = 20, padB = 28;
  const cw = W - padL - padR, ch = H - padT - padB;

  let lo = Infinity, hi = -Infinity;
  for (const b of vis) { lo = Math.min(lo, b.low); hi = Math.max(hi, b.high); }
  const strike = state.market && state.market.strike ? Number(state.market.strike) : null;
  if (strike && Math.abs(strike - (lo+hi)/2) < (hi - lo) * 2.5) { lo = Math.min(lo, strike); hi = Math.max(hi, strike); }
  const span = Math.max(5, hi - lo);
  lo -= span * 0.12; hi += span * 0.12;
  const yOf = p => padT + (hi - p) / (hi - lo) * ch;
  const xStep = cw / Math.max(1, vis.length);
  const xOf = idx => padL + (idx + 0.5) * xStep;

  // Grid lines
  ctx.strokeStyle = '#182436'; ctx.lineWidth = 1; ctx.fillStyle = '#7c93b0'; ctx.font = '11px system-ui';
  for (let g = 0; g <= 5; g++) {
    const p = lo + (hi - lo) * (g / 5);
    const y = yOf(p);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    ctx.fillText('$' + p.toFixed(1), W - padR + 6, y + 4);
  }

  // FVGs
  if (document.getElementById('chk-fvg').checked) {
    for (const f of state.fvgs || []) {
      const y1 = yOf(f.high), y2 = yOf(f.low);
      if (y2 < padT || y1 > H - padB) continue;
      ctx.fillStyle = f.kind === 'bull_fvg' ? 'rgba(92,225,230,0.08)' : 'rgba(246,195,88,0.08)';
      ctx.fillRect(padL, y1, cw, Math.max(2, y2 - y1));
    }
  }

  // Automated Supply & Demand Zones (origin-anchored, solid -> dashed when weakened, SR/DR for wick rejections)
  const tsIndex = new Map(vis.map((b, idx) => [b.ts, idx]));
  const drawZones = (zones, baseFill, baseStroke, rejFill, rejStroke, baseTag) => {
    const sorted = (zones || []).slice().sort((a, b) => b.level - a.level);
    let lastLblY = -999;
    for (const z of sorted) {
      const y1 = yOf(z.high), y2 = yOf(z.low);
      if (y2 < padT - 20 || y1 > H - padB + 20) continue;
      let xStart = padL;
      if (z.created_ts > vis[0].ts) {
        const originIdx = tsIndex.get(z.created_ts);
        if (originIdx !== undefined) xStart = Math.max(padL, xOf(originIdx) - xStep * 0.4);
      }
      const zw = Math.max(8, (W - padR) - xStart);
      const fillCol = z.rejection ? rejFill : baseFill;
      const strokeCol = z.rejection ? rejStroke : baseStroke;
      ctx.fillStyle = fillCol;
      ctx.fillRect(xStart, y1, zw, Math.max(3, y2 - y1));
      ctx.save();
      ctx.strokeStyle = strokeCol;
      ctx.lineWidth = z.weakened ? 1.4 : (z.rejection ? 2.2 : 1.8);
      if (z.weakened) ctx.setLineDash(z.rejection ? [8, 3, 2, 3] : [5, 4]);
      else if (z.rejection) ctx.setLineDash([10, 2]);
      ctx.beginPath();
      ctx.moveTo(xStart, y1); ctx.lineTo(W - padR, y1);
      ctx.moveTo(xStart, y2); ctx.lineTo(W - padR, y2);
      ctx.stroke();
      ctx.restore();
      const lblY = Math.max(padT + 12, y1 - 3);
      if (Math.abs(lblY - lastLblY) >= 13) {
        ctx.fillStyle = strokeCol;
        const tag = z.tag || (z.rejection ? baseTag + 'R' : baseTag);
        const lbl = `${tag} [t=${z.touches || 0}] $${z.level.toFixed(1)}`;
        ctx.fillText(lbl, xStart + 6, lblY);
        lastLblY = lblY;
      }
    }
  };
  drawZones(state.supply_zones, 'rgba(239,83,80,0.13)', '#ff6b6b', 'rgba(255,64,129,0.20)', '#ff4081', 'S');
  drawZones(state.demand_zones, 'rgba(38,166,154,0.13)', '#4be3c1', 'rgba(0,230,180,0.20)', '#00e6b4', 'D');

  // Strike line
  if (strike && strike >= lo && strike <= hi) {
    const sy = yOf(strike);
    ctx.save(); ctx.strokeStyle = '#f6c358'; ctx.setLineDash([6, 4]); ctx.lineWidth = 1.5;
    ctx.beginPath(); ctx.moveTo(padL, sy); ctx.lineTo(W - padR, sy); ctx.stroke(); ctx.restore();
    ctx.fillStyle = '#f6c358';
    ctx.fillText('STRIKE $' + strike.toFixed(2), padL + 6, sy - 4);
  }

  // Candlesticks
  const bw = Math.max(2, Math.min(14, xStep * 0.68));
  vis.forEach((b, idx) => {
    const x = xOf(idx), up = b.close >= b.open;
    const col = up ? '#26a69a' : '#ef5350';
    ctx.strokeStyle = col; ctx.fillStyle = col; ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(x, yOf(b.high)); ctx.lineTo(x, yOf(b.low)); ctx.stroke();
    const yO = yOf(b.open), yC = yOf(b.close);
    ctx.fillRect(x - bw/2, Math.min(yO, yC), bw, Math.max(1.5, Math.abs(yC - yO)));
  });

  // Signals A / B / C
  for (const s of state.signals || []) {
    const idx = tsIndex.get(s.ts);
    if (idx === undefined) continue;
    const b = vis[idx], x = xOf(idx), isYes = s.side === 'YES';
    const y = isYes ? yOf(b.low) + 16 : yOf(b.high) - 10;
    ctx.fillStyle = isYes ? '#58e1bb' : '#ff7c7c';
    ctx.font = 'bold 11px system-ui';
    ctx.fillText(`${s.grade}${isYes ? '▲' : '▼'}`, x - 8, y);
  }

  // Live price tag
  const last = vis[vis.length - 1];
  const ly = yOf(last.close);
  ctx.fillStyle = '#1b3b4b'; ctx.fillRect(W - padR + 2, ly - 9, padR - 4, 18);
  ctx.fillStyle = '#5ce1e6'; ctx.font = 'bold 11px system-ui';
  ctx.fillText('$' + last.close.toFixed(1), W - padR + 6, ly + 4);

  // Crosshair & HUD
  let hudBar = last;
  if (hoverX !== null && hoverX >= padL && hoverX <= W - padR) {
    const hiIdx = Math.max(0, Math.min(vis.length - 1, Math.floor((hoverX - padL) / xStep)));
    hudBar = vis[hiIdx];
    ctx.save(); ctx.strokeStyle = 'rgba(255,255,255,0.22)'; ctx.setLineDash([3,3]);
    ctx.beginPath(); ctx.moveTo(xOf(hiIdx), padT); ctx.lineTo(xOf(hiIdx), H - padB); ctx.stroke();
    if (hoverY !== null) { ctx.beginPath(); ctx.moveTo(padL, hoverY); ctx.lineTo(W - padR, hoverY); ctx.stroke(); }
    ctx.restore();
  }
  document.getElementById('hud').innerHTML =
    `<b>${tf}s BTC</b> ${fmtTime(hudBar.ts)} &nbsp;|&nbsp; O:${hudBar.open.toFixed(1)} H:${hudBar.high.toFixed(1)} L:${hudBar.low.toFixed(1)} C:<b>${hudBar.close.toFixed(1)}</b> &nbsp;|&nbsp; Buy:${fmtUsd(hudBar.buy_usd)} Sell:${fmtUsd(hudBar.sell_usd)}`;
}

function updatePanels() {
  if (!state) return;
  const o = state.oracle || {}, m = state.market || {}, a = state.analytics || {}, sess = state.session || {}, fh = state.feed_health || {};
  const lastBar = (state.bars && state.bars.length) ? state.bars[state.bars.length - 1] : null;
  const hdrPx = o.price !== undefined ? o.price : (lastBar ? lastBar.close : (m.brti || null));
  document.getElementById('hdr-price').textContent = hdrPx != null ? ('$' + Number(hdrPx).toFixed(2)) : '--';
  const swEl = document.getElementById('stale-warn');
  const staleParts = [];
  if (fh.bars_stale) staleParts.push(`CANDLES STALE (${Math.round(fh.bar_age_s || 0)}s old)`);
  if (fh.brti_stale) staleParts.push(`BRTI STALE (${Math.round(fh.brti_age_s || 0)}s old)`);
  if (staleParts.length) {
    swEl.textContent = 'FEED STALE WARNING: ' + staleParts.join(' | ') + ' — Fair value/edge withheld until live ticks resume.';
    swEl.style.display = 'block';
  } else {
    swEl.style.display = 'none';
  }
  const sessEl = document.getElementById('hdr-session');
  sessEl.textContent = `${sess.session || '--'} (${sess.utc_time || '--'})`;
  sessEl.className = 'pill ' + (sess.session === 'Overlap' ? 'pill-ok' : 'pill-warn');
  const warnEl = document.getElementById('hdr-session-warn');
  if (sess.open_warning) {
    warnEl.textContent = sess.open_warning;
    warnEl.style.display = 'inline-block';
  } else {
    warnEl.style.display = 'none';
  }

  document.getElementById('mkt-ticker').textContent = m.ticker || '--';
  document.getElementById('mkt-strike').textContent = m.strike ? '$' + Number(m.strike).toFixed(2) : '--';
  if (m.brti) {
    const brAge = fh.brti_age_s != null ? ` (${Math.round(fh.brti_age_s)}s)` : '';
    document.getElementById('mkt-brti').textContent = '$' + Number(m.brti).toFixed(2) + brAge;
  } else if (m.brti_last) {
    document.getElementById('mkt-brti').innerHTML = `<span class="dn">$${Number(m.brti_last).toFixed(2)} (STALE ${Math.round(fh.brti_age_s || 0)}s)</span>`;
  } else {
    document.getElementById('mkt-brti').textContent = '-- (fallback)';
  }

  const gapEl = document.getElementById('mkt-gap');
  document.getElementById('mkt-gap-src').textContent = a.spot_source || '--';
  if (a.gap !== undefined && a.gap !== null) {
    gapEl.textContent = `${a.gap >= 0 ? '+$' : '-$'}${Math.abs(a.gap).toFixed(1)}`;
    gapEl.className = a.gap >= 0 ? 'up' : 'dn';
  } else {
    gapEl.textContent = '--';
    gapEl.className = '';
  }

  const remS = m.remaining_s !== undefined ? Math.max(0, Math.round(m.remaining_s)) : null;
  const dpm = a.dollars_per_min !== undefined ? `$${a.dollars_per_min.toFixed(1)}/m` : '--';
  document.getElementById('mkt-theta').textContent = remS !== null ? `${remS}s (${dpm})` : '--';
  const tw = document.getElementById('mkt-theta-warn');
  if (a.high_theta_stretch) {
    tw.innerHTML = `<span class="pill ${a.theta_severity === 'red' ? 'pill-bad' : 'pill-warn'}">HIGH THETA / STRETCH (&gt;1.5x 60s range)</span>`;
    tw.style.display = 'block';
  } else {
    tw.style.display = 'none';
  }

  const yesExp = a.yes_expensive ? ' <span class="pill pill-bad">EXPENSIVE (&gt;80c)</span>' : '';
  const noExp = a.no_expensive ? ' <span class="pill pill-bad">EXPENSIVE (&gt;80c)</span>' : '';
  document.getElementById('mkt-yes').innerHTML = (m.yes_ask != null ? `${(m.yes_bid*100).toFixed(0)}c / ${(m.yes_ask*100).toFixed(0)}c` : '--') + yesExp;
  document.getElementById('mkt-no').innerHTML = (m.no_ask != null ? `${(m.no_bid*100).toFixed(0)}c / ${(m.no_ask*100).toFixed(0)}c` : '--') + noExp;

  const fairEl = document.getElementById('mkt-fair');
  if (a.fair_yes_c !== undefined) {
    const showSide = a.guide_side || (a.fair_yes_c >= 50 ? 'YES' : 'NO');
    const fairC = showSide === 'YES' ? a.fair_yes_c : a.fair_no_c;
    const askC = showSide === 'YES' ? a.yes_ask_c : a.no_ask_c;
    const edgeC = showSide === 'YES' ? a.yes_edge_c : a.no_edge_c;
    if (askC !== undefined) {
      fairEl.innerHTML = `${showSide} Fair ${fairC}c vs Ask ${askC}c (<span class="${edgeC >= 0 ? 'up' : 'dn'}">${edgeC >= 0 ? '+' : ''}${edgeC}c</span>)`;
    } else {
      fairEl.textContent = `YES ${a.fair_yes_c}c / NO ${a.fair_no_c}c`;
    }
  } else {
    fairEl.textContent = '--';
  }

  const guideEl = document.getElementById('mkt-guide');
  if (a.guide_ask_c !== undefined) {
    guideEl.textContent = `${a.guide_side} +10c: ${a.guide_tp10_c}c | +15c: ${a.guide_tp15_c}c`;
  } else {
    guideEl.textContent = '--';
  }

  if (o && o.tf) {
    const tfHtml = ['15s','1m','3m','15m'].map(k => {
      const t = o.tf[k]; const cls = t.dir > 0 ? 'up' : 'dn';
      return `<div class="tf-box"><div>${k}</div><div class="${cls}" style="font-weight:700">${t.dir > 0 ? '▲ UP' : '▼ DN'}</div><div style="font-size:11px;color:var(--muted)">${t.delta >= 0 ? '+' : ''}${t.delta.toFixed(0)}</div></div>`;
    }).join('');
    document.getElementById('tf-grid').innerHTML = tfHtml;

    const leanEl = document.getElementById('lean-badge');
    leanEl.textContent = o.lean;
    leanEl.className = o.lean === 'BULLISH' ? 'pill pill-ok' : (o.lean === 'BEARISH' ? 'pill pill-bad' : 'pill pill-warn');

    const f = o.flow;
    const flowRow = (label, buy, sell) => {
      const tot = buy + sell; const pct = tot > 0 ? (buy / tot) * 100 : 50;
      return `<div style="margin-bottom:6px"><div class="kv"><span>${label}</span><span><b class="up">${fmtUsd(buy)}</b> / <b class="dn">${fmtUsd(sell)}</b></span></div><div class="bar-bg"><div class="bar-buy" style="width:${pct.toFixed(1)}%"></div></div></div>`;
    };
    document.getElementById('flow-panel').innerHTML =
      flowRow('15s Flow', f.buy_15s, f.sell_15s) +
      flowRow('30s Flow (floor $30k)', f.buy_30s, f.sell_30s) +
      flowRow('60s Flow', f.buy_60s, f.sell_60s) +
      `<div class="kv"><span>Volume Gate</span><span class="pill ${f.volume_ok ? 'pill-ok' : 'pill-warn'}">${f.volume_ok ? 'ACTIVE' : 'DEAD / LOW VOL'}</span></div>`;

    document.getElementById('chop-range').textContent = '$' + o.chop.range_60s.toFixed(1);
    document.getElementById('chop-eff').textContent = o.chop.efficiency_3m.toFixed(2);
    const cEl = document.getElementById('chop-status');
    cEl.textContent = o.chop.clear ? 'CLEAR' : 'CHOP / WAIT';
    cEl.className = o.chop.clear ? 'pill pill-ok' : 'pill pill-warn';
    document.getElementById('zone-room').textContent =
      `${o.room_up != null ? '+$' + o.room_up.toFixed(0) : 'open'} / ${o.room_down != null ? '-$' + o.room_down.toFixed(0) : 'open'}`;

    const fzEl = document.getElementById('fresh-zone-note');
    if (o.into_fresh_zone || o.recent_fresh_block) {
      fzEl.innerHTML = `<span class="pill pill-warn">INTO FRESH ZONE (&le;$15 to t=0 zone; A/B downgraded to C)</span>`;
      fzEl.style.display = 'block';
    } else {
      fzEl.style.display = 'none';
    }
  } else {
    const nBars = (state.bars || []).length;
    document.getElementById('tf-grid').innerHTML = `<div style="grid-column:span 4;color:var(--muted);padding:6px">Warming 15m MTF (${nBars} bars)...</div>`;
    const leanEl = document.getElementById('lean-badge');
    leanEl.textContent = 'WARMING UP';
    leanEl.className = 'pill pill-warn';
    document.getElementById('flow-panel').innerHTML = '<div style="color:var(--muted)">Collecting live 15s/30s/60s flow...</div>';
  }

  const sigs = (state.signals || []).slice().reverse().slice(0, 8);
  document.getElementById('sig-list').innerHTML = sigs.length ? sigs.map(s => {
    const fzTag = s.fresh_zone_blocked ? ' <span class="pill pill-warn">INTO FRESH ZONE</span>' : '';
    return `<div class="sig-row"><span><b>${s.grade}</b> <span class="${s.side==='YES'?'up':'dn'}">${s.side}</span> (${s.setup})${fzTag}</span><span>${s.score}/11 · ${fmtTime(s.ts)}</span></div>`;
  }).join('') : 'No A/B signals in recent window.';
}

async function poll() {
  const bias = document.getElementById('chk-bias').checked ? 1 : 0;
  const showc = document.getElementById('chk-c').checked ? 1 : 0;
  try {
    const r = await fetch(`/api/state?tf=${tf}&bias=${bias}&show_c=${showc}`);
    if (r.ok) { state = await r.json(); updatePanels(); draw(); }
  } catch (e) {}
}
window.addEventListener('resize', draw);
poll();
setInterval(poll, 1500);
</script>
</body>
</html>
"""


def make_handler(feed: LiveTradeFeed, paper_feed=None):
    latest_chart_state: dict = {"state": None}

    def _send_json(handler: BaseHTTPRequestHandler, status: HTTPStatus, data: dict) -> None:
        payload = json.dumps(data).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    def _read_json_body(handler: BaseHTTPRequestHandler) -> dict:
        raw_len = handler.headers.get("Content-Length", "0")
        length = int(raw_len)
        if length < 0 or length > 65536:
            raise ValueError("Invalid request payload size")
        raw = handler.rfile.read(length) if length > 0 else b"{}"
        parsed = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/":
                html = CHART_HTML
                if paper_feed is not None:
                    html = html.replace(
                        "</body>",
                        '<a href="/paper" style="position:fixed;bottom:14px;right:14px;z-index:999;'
                        'background:#1e60d5;color:#fff;padding:8px 14px;border-radius:999px;'
                        'font:600 12px/1 sans-serif;text-decoration:none;'
                        'box-shadow:0 4px 14px rgba(0,0,0,0.45);border:1px solid #4c9aff;">'
                        'Open Paper Desk (/paper) &rarr;</a></body>',
                        1,
                    )
                body = html.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/paper" and paper_feed is not None:
                from .manual_paper import PAPER_HTML

                body = PAPER_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/state":
                qs = parse_qs(parsed.query)
                raw_tf = qs.get("tf", ["10"])[0]
                tf = 5 if raw_tf == "5" else (15 if raw_tf == "15" else 10)
                bias = qs.get("bias", ["0"])[0] == "1"
                show_c = qs.get("show_c", ["0"])[0] == "1"
                snap = feed.snapshot(
                    tf_seconds=tf,
                    show_c_signals=show_c,
                    require_bias_alignment=bias,
                )
                latest_chart_state["state"] = snap
                _send_json(self, HTTPStatus.OK, snap)
                return
            if parsed.path == "/api/paper/state" and paper_feed is not None:
                chart_snap = latest_chart_state["state"]
                if chart_snap is None:
                    chart_snap = feed.snapshot(tf_seconds=10)
                    latest_chart_state["state"] = chart_snap
                _send_json(self, HTTPStatus.OK, paper_feed.paper_state(chart_state=chart_snap))
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if paper_feed is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            parsed = urlparse(self.path)
            try:
                body = _read_json_body(self)
                if parsed.path == "/api/paper/buy":
                    quote = paper_feed.current_quote()
                    res = paper_feed.ledger.buy(
                        ticker=str(body.get("ticker") or quote.get("ticker") or ""),
                        side=str(body.get("side") or ""),
                        quote=quote,
                        qty=body.get("qty"),
                        spend_dollars=body.get("spend_dollars"),
                        strike=quote.get("strike"),
                        close_time=quote.get("close_time"),
                    )
                    _send_json(self, HTTPStatus.OK, res)
                    return
                if parsed.path == "/api/paper/sell":
                    quote = paper_feed.current_quote()
                    res = paper_feed.ledger.sell(
                        ticker=str(body.get("ticker") or quote.get("ticker") or ""),
                        side=str(body.get("side") or ""),
                        quote=quote,
                        qty=body.get("qty"),
                    )
                    _send_json(self, HTTPStatus.OK, res)
                    return
                if parsed.path == "/api/paper/deposit":
                    res = paper_feed.ledger.deposit(body.get("amount"))
                    _send_json(self, HTTPStatus.OK, res)
                    return
                if parsed.path == "/api/paper/reset":
                    res = paper_feed.ledger.reset_account()
                    _send_json(self, HTTPStatus.OK, res)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                _send_json(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

        def log_message(self, format, *args):
            return

    return Handler


def main() -> int:
    from .manual_paper import KalshiFastBookFeed, ManualPaperLedger

    parser = argparse.ArgumentParser(description="Live Bucko-style manual BTC15 chart server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    paper_ledger = ManualPaperLedger(ROOT / "data" / "manual_paper.sqlite3")
    paper_feed = KalshiFastBookFeed(ROOT, paper_ledger)
    feed = LiveTradeFeed(ROOT, paper_feed=paper_feed)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(feed, paper_feed=paper_feed))
    print(f"Bucko-style manual chart listening on http://{args.host}:{args.port}/ (paper desk: /paper)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        paper_feed.stop()
        paper_ledger.close()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
