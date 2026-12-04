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
from datetime import datetime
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

from .bucko_backtest import _rollup_5s_buckets, open_ro_sqlite

ROOT = Path(__file__).resolve().parent.parent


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
) -> dict:
    """Compute causal candles, supply/demand zones, FVGs, Oracle telemetry & A/B/C signals."""
    if tf_seconds not in (10, 15):
        raise ValueError("tf_seconds must be 10 or 15")

    sorted_5s = sorted(buckets_5s)
    bars_10s, bars_15s = _rollup_5s_buckets(sorted_5s, buckets_5s)
    bars = bars_10s if tf_seconds == 10 else bars_15s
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
        if prev["high"] > prev2["high"] and prev["high"] > b["high"]:
            body_top = max(prev["open"], prev["close"])
            band_low = max(prev["high"] - max_band, min(body_top, prev["high"] - 2.0))
            supply_zones = _upsert_zone(
                supply_zones,
                {
                    "id": f"S-{prev['ts']}",
                    "kind": "supply",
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
            band_high = min(prev["low"] + max_band, max(body_bot, prev["low"] + 2.0))
            demand_zones = _upsert_zone(
                demand_zones,
                {
                    "id": f"D-{prev['ts']}",
                    "kind": "demand",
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

            if grade == "C" and not show_c_signals:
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
                    "buy_30s": round(buy_30s, 0),
                    "sell_30s": round(sell_30s, 0),
                }
            )
            break  # One signal per bar

    visible_bars = bars[-max_bars:]
    min_vis_ts = visible_bars[0]["ts"]
    visible_signals = [s for s in signals if s["ts"] >= min_vis_ts]

    return {
        "tf_seconds": tf_seconds,
        "bars": visible_bars,
        "supply_zones": supply_zones,
        "demand_zones": demand_zones,
        "fvgs": bull_fvgs + bear_fvgs,
        "signals": visible_signals[-40:],
        "oracle": latest_oracle,
        "market": market_context or {},
    }


class LiveTradeFeed:
    """Incremental read-only reader of Coinbase trades + BRTI + Kalshi context."""

    def __init__(self, root: Path = ROOT, *, lookback_rows: int = 350_000):
        self.root = Path(root)
        self.lookback_rows = lookback_rows
        self.buckets_5s: dict[int, list] = {}
        self.last_rowid: int = 0
        self.lock = threading.Lock()
        self._last_poll_mono: float = 0.0
        self._load_initial()

    def _ingest_rows(self, rows) -> None:
        for rowid, ts_raw, px_raw, sz_raw, side_raw in rows:
            if rowid > self.last_rowid:
                self.last_rowid = int(rowid)
            if ts_raw is None or px_raw is None or sz_raw is None:
                continue
            ts = float(ts_raw)
            px = float(px_raw)
            sz = float(sz_raw)
            if px <= 0 or sz < 0 or not math.isfinite(ts) or not math.isfinite(px):
                continue
            b5 = int(ts // 5) * 5
            notional = px * sz
            is_buy = side_raw == "buy"
            is_sell = side_raw == "sell"
            bkt = self.buckets_5s.get(b5)
            if bkt is None:
                self.buckets_5s[b5] = [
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
        if not self.buckets_5s:
            return
        newest = max(self.buckets_5s)
        cutoff = newest - keep_seconds
        stale = [k for k in self.buckets_5s if k < cutoff]
        for k in stale:
            del self.buckets_5s[k]

    def _load_initial(self) -> None:
        conn = open_ro_sqlite(self.root / "data" / "research.sqlite3", row_factory=False)
        if conn is None:
            return
        try:
            mx_row = conn.execute("SELECT MAX(rowid) FROM trades").fetchone()
            mx = int(mx_row[0]) if mx_row and mx_row[0] is not None else 0
            start_id = max(0, mx - self.lookback_rows)
            rows = conn.execute(
                "SELECT rowid, received_at, price, size, taker_side FROM trades "
                "WHERE rowid > ? AND venue='coinbase' ORDER BY rowid ASC",
                (start_id,),
            ).fetchall()
            self._ingest_rows(rows)
            self._prune()
        finally:
            conn.close()

    def refresh(self) -> None:
        now_m = time.monotonic()
        if now_m - self._last_poll_mono < 0.5:
            return
        self._last_poll_mono = now_m
        conn = open_ro_sqlite(self.root / "data" / "research.sqlite3", row_factory=False)
        if conn is None:
            return
        try:
            rows = conn.execute(
                "SELECT rowid, received_at, price, size, taker_side FROM trades "
                "WHERE rowid > ? AND venue='coinbase' ORDER BY rowid ASC",
                (self.last_rowid,),
            ).fetchall()
            if rows:
                self._ingest_rows(rows)
                self._prune()
        finally:
            conn.close()

    def _market_context(self) -> dict:
        ctx: dict = {}
        r_conn = open_ro_sqlite(self.root / "data" / "research.sqlite3")
        if r_conn is not None:
            try:
                br = r_conn.execute(
                    "SELECT event_at, payload FROM samples WHERE source='brti' "
                    "ORDER BY event_at DESC LIMIT 1"
                ).fetchone()
                if br:
                    p = json.loads(br["payload"])
                    ctx["brti"] = float(p["value"])
                    ctx["brti_at"] = float(br["event_at"])
            except Exception:
                pass
            finally:
                r_conn.close()

        # Check live shadow status.json first for real-time Kalshi strike & order book
        shadow_path = self.root / "data" / "reports" / "late_window_shadow" / "status.json"
        if shadow_path.exists():
            try:
                st = json.loads(shadow_path.read_text(encoding="utf-8"))
                for lt in st.get("live_targets", []):
                    if lt.get("venue") == "kalshi_direct":
                        ctx["ticker"] = lt.get("ticker")
                        ctx["strike"] = lt.get("strike")
                        ctx["remaining_s"] = lt.get("remaining_s")
                        ctx["shadow_updated_at"] = st.get("updated_at")
                        break
            except Exception:
                pass

        l_conn = open_ro_sqlite(self.root / "data" / "lead.sqlite3")
        if l_conn is not None:
            try:
                q = l_conn.execute(
                    "SELECT * FROM quotes ORDER BY received_at DESC LIMIT 1"
                ).fetchone()
                if q:
                    ctx.setdefault("ticker", q["ticker"])
                    ctx["quote_at"] = float(q["quote_at"])
                    ctx["yes_bid"] = float(q["yes_bid"]) if q["yes_bid"] is not None else None
                    ctx["yes_ask"] = float(q["yes_ask"]) if q["yes_ask"] is not None else None
                    ctx["no_bid"] = float(q["no_bid"]) if q["no_bid"] is not None else None
                    ctx["no_ask"] = float(q["no_ask"]) if q["no_ask"] is not None else None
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
                            ctx["remaining_s"] = round(float(d["close_time"]) - time.time(), 1)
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
                self.buckets_5s,
                tf_seconds=tf_seconds,
                show_c_signals=show_c_signals,
                require_bias_alignment=require_bias_alignment,
                market_context=ctx,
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
  <div><span class="title">BTC15 Bucko-Style Live Terminal</span> &nbsp;<span id="hdr-price" style="font-weight:700">--</span></div>
  <div class="controls">
    <button id="btn-10s" class="active" onclick="setTf(10)">10s</button>
    <button id="btn-15s" onclick="setTf(15)">15s</button>
    <label class="toggle"><input type="checkbox" id="chk-fvg" checked onchange="draw()"> FVGs</label>
    <label class="toggle"><input type="checkbox" id="chk-bias" onchange="poll()"> Require 15m Bias</label>
    <label class="toggle"><input type="checkbox" id="chk-c" onchange="poll()"> Show C Signals</label>
    <button onclick="resetView()">Follow Live</button>
  </div>
</header>
<div class="warn">
  <b>Manual Research Chart Only (Never Places Orders):</b> Shows automated 10s/15s Supply (red) &amp; Demand (green) zones (dashed = weakened by touches), FVGs, 4-TF alignment, dollar flow &amp; chop gate. Historical automated Bucko scalping tested net negative (STOP); use strictly as a visual aid.
</div>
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
      <div class="kv"><span>Remaining</span><b id="mkt-rem">--</b></div>
      <div class="kv"><span>YES Bid / Ask</span><b id="mkt-yes">--</b></div>
      <div class="kv"><span>NO Bid / Ask</span><b id="mkt-no">--</b></div>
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

  // Automated Supply & Demand Zones (origin-anchored, solid -> dashed when weakened)
  const tsIndex = new Map(vis.map((b, idx) => [b.ts, idx]));
  const drawZones = (zones, fillCol, strokeCol, prefix) => {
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
      ctx.fillStyle = fillCol;
      ctx.fillRect(xStart, y1, zw, Math.max(3, y2 - y1));
      ctx.save();
      ctx.strokeStyle = strokeCol;
      ctx.lineWidth = z.weakened ? 1.4 : 1.8;
      if (z.weakened) ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(xStart, y1); ctx.lineTo(W - padR, y1);
      ctx.moveTo(xStart, y2); ctx.lineTo(W - padR, y2);
      ctx.stroke();
      ctx.restore();
      const lblY = Math.max(padT + 12, y1 - 3);
      if (Math.abs(lblY - lastLblY) >= 13) {
        ctx.fillStyle = strokeCol;
        const lbl = `${prefix} $${z.level.toFixed(1)}${z.touches ? ' · Weak(' + z.touches + 'x)' : ''}`;
        ctx.fillText(lbl, xStart + 6, lblY);
        lastLblY = lblY;
      }
    }
  };
  drawZones(state.supply_zones, 'rgba(239,83,80,0.13)', '#ff6b6b', 'SUPPLY');
  drawZones(state.demand_zones, 'rgba(38,166,154,0.13)', '#4be3c1', 'DEMAND');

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
  if (!state || !state.oracle || !state.oracle.tf) return;
  const o = state.oracle, m = state.market || {};
  document.getElementById('hdr-price').textContent = '$' + o.price.toFixed(2);
  document.getElementById('mkt-ticker').textContent = m.ticker || '--';
  document.getElementById('mkt-strike').textContent = m.strike ? '$' + Number(m.strike).toFixed(2) : '--';
  document.getElementById('mkt-brti').textContent = m.brti ? '$' + Number(m.brti).toFixed(2) : '--';
  document.getElementById('mkt-rem').textContent = m.remaining_s !== undefined ? Math.max(0, Math.round(m.remaining_s)) + 's' : '--';
  document.getElementById('mkt-yes').textContent = m.yes_ask != null ? `${(m.yes_bid*100).toFixed(0)}¢ / ${(m.yes_ask*100).toFixed(0)}¢` : '--';
  document.getElementById('mkt-no').textContent = m.no_ask != null ? `${(m.no_bid*100).toFixed(0)}¢ / ${(m.no_ask*100).toFixed(0)}¢` : '--';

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

  const sigs = (state.signals || []).slice().reverse().slice(0, 8);
  document.getElementById('sig-list').innerHTML = sigs.length ? sigs.map(s =>
    `<div class="sig-row"><span><b>${s.grade}</b> <span class="${s.side==='YES'?'up':'dn'}">${s.side}</span> (${s.setup})</span><span>${s.score}/11 · ${fmtTime(s.ts)}</span></div>`
  ).join('') : 'No A/B signals in recent window.';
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


def make_handler(feed: LiveTradeFeed):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/":
                body = CHART_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/state":
                qs = parse_qs(parsed.query)
                tf = 15 if qs.get("tf", ["10"])[0] == "15" else 10
                bias = qs.get("bias", ["0"])[0] == "1"
                show_c = qs.get("show_c", ["0"])[0] == "1"
                payload = json.dumps(
                    feed.snapshot(
                        tf_seconds=tf,
                        show_c_signals=show_c,
                        require_bias_alignment=bias,
                    )
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def log_message(self, format, *args):
            return

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Bucko-style manual BTC15 chart server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    feed = LiveTradeFeed(ROOT)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(feed))
    print(f"Bucko-style manual chart listening on http://{args.host}:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
