"""Offline read-only backtest of terminal sub-minute scalping and closure checks.

Run from C:\\Users\\prate\\Desktop\\15minbtc on branch research/terminal-backtest:
    .\\.venv\\Scripts\\python.exe -B -m btc15.terminal_backtest

Strictly read-only on all local SQLite databases (?mode=ro).
Never modifies config.json, trial artifacts, live collectors, or btc15/resale_ui.py.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

import numpy as np
from scipy.special import ndtr

from .regimes import regime_features
from .settlement_research import average_moments
from .uncertainty import volatility_statistics

PROTECTED_FILES = [
    "config.json",
    "artifacts/uncertainty_trial.json",
    "artifacts/uncertainty/model.json",
    "artifacts/index_queue/model.json",
]

CENT = Decimal("0.01")
BUDGET = Decimal("10.00")
UNITS = Decimal("10000")
VENUES = (
    "kalshi_direct",
    "polymarket_us_api_base",
    "polymarket_us_api_promo",
    "robinhood_gold",
)
TP_CENTS_GRID = (8, 10, 12, 15)


def sha256_file(path: Path) -> str | None:
    if not path.exists():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def open_ro_sqlite(db_path: Path, *, row_factory: bool = True) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5.0)
    if row_factory:
        conn.row_factory = sqlite3.Row
    return conn


def entry_fee(price: Decimal, qty: int, venue: str) -> Decimal:
    """Exact Decimal cent-rounded entry taker fee per venue."""
    if qty <= 0 or not (Decimal("0") <= price <= Decimal("1")):
        return Decimal("0.00")
    if venue == "kalshi_direct":
        raw = Decimal("0.07") * price * (Decimal("1") - price) * Decimal(qty)
        return raw.quantize(CENT, rounding=ROUND_CEILING)
    if venue == "polymarket_us_api_base":
        raw = Decimal("0.0695") * price * (Decimal("1") - price) * Decimal(qty)
        return raw.quantize(CENT, rounding=ROUND_CEILING)
    if venue == "polymarket_us_api_promo":
        # 0.0695 base taker coeff with 70% API rebate -> 0.02085 effective
        raw = Decimal("0.02085") * price * (Decimal("1") - price) * Decimal(qty)
        return raw.quantize(CENT, rounding=ROUND_CEILING)
    if venue == "robinhood_gold":
        comm = (Decimal("0.05") * price * (Decimal("1") - price) * Decimal(qty)).quantize(
            CENT, rounding=ROUND_CEILING
        )
        cap = CENT * Decimal(qty)
        return min(comm, cap) + cap
    raise ValueError(f"Unknown venue: {venue}")


def exit_fee(price: Decimal, qty: int, venue: str, is_maker_limit: bool) -> Decimal:
    """Resting limit sell is $0 maker fee on Kalshi Direct & Polymarket US; Robinhood still charges."""
    if is_maker_limit and venue in ("kalshi_direct", "polymarket_us_api_base", "polymarket_us_api_promo"):
        return Decimal("0.00")
    return entry_fee(price, qty, venue)


def size_contracts(ask: Decimal, venue: str, budget: Decimal = BUDGET) -> int:
    """Largest whole-contract quantity affordable within budget including entry fee."""
    if ask <= Decimal("0") or ask >= Decimal("1"):
        return 0
    n = int(budget / ask)
    while n > 0 and (Decimal(n) * ask + entry_fee(ask, n, venue)) > budget:
        n -= 1
    return n


def build_subminute_bars_from_trades(conn: sqlite3.Connection) -> tuple[list[dict], list[dict], dict]:
    """Roll causal Coinbase trades (grouped by received_at) into 10s & 15s OHLCV + rolling flow."""
    tables = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    ]
    meta: dict = {"tables": tables, "trade_rows": 0, "bars_10s": 0, "bars_15s": 0}
    if "trades" not in tables:
        return [], [], meta

    prev_factory = conn.row_factory
    conn.row_factory = None
    buckets_5s: dict[int, list] = {}
    trade_count = 0
    try:
        cur = conn.execute(
            "SELECT received_at, price, size, taker_side FROM trades "
            "WHERE venue='coinbase' ORDER BY received_at ASC, event_at ASC, trade_id ASC"
        )
        for ts_raw, px_raw, sz_raw, side_raw in cur:
            if ts_raw is None or px_raw is None or sz_raw is None:
                continue
            ts = float(ts_raw)
            px = float(px_raw)
            sz = float(sz_raw)
            if px <= 0 or sz < 0 or not math.isfinite(ts) or not math.isfinite(px):
                continue
            trade_count += 1
            b5 = int(ts // 5) * 5
            notional = px * sz
            is_buy = side_raw == "buy"
            is_sell = side_raw == "sell"
            bucket = buckets_5s.get(b5)
            if bucket is None:
                buckets_5s[b5] = [
                    px,
                    px,
                    px,
                    px,
                    notional if is_buy else 0.0,
                    notional if is_sell else 0.0,
                    1,
                ]
            else:
                if px > bucket[1]:
                    bucket[1] = px
                if px < bucket[2]:
                    bucket[2] = px
                bucket[3] = px
                if is_buy:
                    bucket[4] += notional
                elif is_sell:
                    bucket[5] += notional
                bucket[6] += 1
    finally:
        conn.row_factory = prev_factory

    meta["trade_rows"] = trade_count
    if not buckets_5s:
        return [], [], meta

    sorted_5s = sorted(buckets_5s)
    bars_10s, bars_15s = _rollup_5s_buckets(sorted_5s, buckets_5s)
    meta["bars_10s"] = len(bars_10s)
    meta["bars_15s"] = len(bars_15s)
    return bars_10s, bars_15s, meta


def _rollup_5s_buckets(sorted_5s: list[int], buckets_5s: dict[int, list]) -> tuple[list[dict], list[dict]]:
    """Aggregate 5s buckets into causal 10s/15s OHLCV bars with rolling 15s/30s/60s flow."""
    bars_10s_map: dict[int, dict] = {}
    bars_15s_map: dict[int, dict] = {}

    for b5 in sorted_5s:
        o, h, l, c, buy_u, sell_u, cnt = buckets_5s[b5]

        b10 = (b5 // 10) * 10
        cur10 = bars_10s_map.get(b10)
        if cur10 is None:
            bars_10s_map[b10] = {
                "ts": b10,
                "close_ts": b10 + 10,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "buy_usd": buy_u,
                "sell_usd": sell_u,
                "trades": cnt,
            }
        else:
            if h > cur10["high"]:
                cur10["high"] = h
            if l < cur10["low"]:
                cur10["low"] = l
            cur10["close"] = c
            cur10["buy_usd"] += buy_u
            cur10["sell_usd"] += sell_u
            cur10["trades"] += cnt

        b15 = (b5 // 15) * 15
        cur15 = bars_15s_map.get(b15)
        if cur15 is None:
            bars_15s_map[b15] = {
                "ts": b15,
                "close_ts": b15 + 15,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "buy_usd": buy_u,
                "sell_usd": sell_u,
                "trades": cnt,
            }
        else:
            if h > cur15["high"]:
                cur15["high"] = h
            if l < cur15["low"]:
                cur15["low"] = l
            cur15["close"] = c
            cur15["buy_usd"] += buy_u
            cur15["sell_usd"] += sell_u
            cur15["trades"] += cnt

    bars_10s = [bars_10s_map[k] for k in sorted(bars_10s_map)]
    bars_15s = [bars_15s_map[k] for k in sorted(bars_15s_map)]

    # Attach exact causal rolling 15s / 30s / 60s aggressive buy/sell dollar volume at close_ts.
    for bar in bars_10s:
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

    return bars_10s, bars_15s


def build_10s_bars_from_ticks(ticks: list[tuple[float, float, float, str]]) -> tuple[list[dict], list[dict]]:
    """Pure helper for unit tests: roll (received_at, price, size, taker_side) into 10s/15s bars."""
    buckets_5s: dict[int, list] = {}
    for ts, px, sz, side in sorted(ticks, key=lambda r: r[0]):
        b5 = int(ts // 5) * 5
        notional = px * sz
        is_buy = side == "buy"
        is_sell = side == "sell"
        bucket = buckets_5s.get(b5)
        if bucket is None:
            buckets_5s[b5] = [
                px,
                px,
                px,
                px,
                notional if is_buy else 0.0,
                notional if is_sell else 0.0,
                1,
            ]
        else:
            bucket[1] = max(bucket[1], px)
            bucket[2] = min(bucket[2], px)
            bucket[3] = px
            if is_buy:
                bucket[4] += notional
            elif is_sell:
                bucket[5] += notional
            bucket[6] += 1
    if not buckets_5s:
        return [], []
    return _rollup_5s_buckets(sorted(buckets_5s), buckets_5s)


def _causal_1m_regimes(bars_10s: list[dict]) -> dict[int, dict]:
    """Compute causal 1-minute regime_features from completed 10s bars (no look-ahead)."""
    minute_bars: dict[int, list[float]] = {}
    for b in bars_10s:
        m = (b["ts"] // 60) * 60
        cur = minute_bars.get(m)
        if cur is None:
            minute_bars[m] = [b["open"], b["high"], b["low"], b["close"]]
        else:
            cur[1] = max(cur[1], b["high"])
            cur[2] = min(cur[2], b["low"])
            cur[3] = b["close"]

    sorted_mins = sorted(minute_bars)
    out: dict[int, dict] = {}
    if len(sorted_mins) < 1442:
        return out

    closes_buf: list[list[float]] = []
    prev_m: int | None = None
    for m in sorted_mins:
        if prev_m is not None and m - prev_m != 60:
            closes_buf.clear()
        closes_buf.append(minute_bars[m])
        prev_m = m
        if len(closes_buf) >= 1441:
            arr = np.asarray(closes_buf[-1441:], dtype=float)
            feats = regime_features(arr)
            # Known once minute m completes at m + 60.
            out[m + 60] = {
                "regime_code": int(feats[0]),
                "trend_efficiency_60m": float(feats[2]),
                "quiet_regime": bool(feats[6] > 0.5),
            }
    return out


def detect_terminal_signals(
    bars_10s: list[dict],
    bars_15s: list[dict] | None = None,
    *,
    min_range_60s: float = 25.0,
    min_flow_30s_usd: float = 30000.0,
    min_room_usd: float = 15.0,
    min_efficiency_3m: float = 0.15,
    require_weakened_zone: bool = False,
) -> list[dict]:
    """Generate causal terminal 10s zone-break + continuation + flow + chop-gate signals."""
    signals: list[dict] = []
    if len(bars_10s) < 95:
        return signals

    bar15_close_ts: list[int] = []
    bar15_closes: list[float] = []
    if bars_15s:
        bar15_close_ts = [b["close_ts"] for b in bars_15s]
        bar15_closes = [b["close"] for b in bars_15s]

    regimes_by_ts = _causal_1m_regimes(bars_10s)
    latest_regime: dict | None = None
    regime_times = sorted(regimes_by_ts)
    reg_idx = 0

    supply_zones: list[dict] = []
    demand_zones: list[dict] = []
    bull_fvgs: list[dict] = []
    bear_fvgs: list[dict] = []

    for i in range(2, len(bars_10s) - 1):
        b = bars_10s[i]
        nxt = bars_10s[i + 1]
        decision_ts = nxt["close_ts"]

        while reg_idx < len(regime_times) and regime_times[reg_idx] <= b["close_ts"]:
            latest_regime = regimes_by_ts[regime_times[reg_idx]]
            reg_idx += 1

        # 1. Causal 3-bar swing pivot confirmed at bar i close (pivot is i-1).
        piv = bars_10s[i - 1]
        if piv["high"] > bars_10s[i - 2]["high"] and piv["high"] > b["high"]:
            supply_zones.append({"level": piv["high"], "touches": 0, "ts": b["close_ts"]})
            supply_zones = supply_zones[-10:]
        if piv["low"] < bars_10s[i - 2]["low"] and piv["low"] < b["low"]:
            demand_zones.append({"level": piv["low"], "touches": 0, "ts": b["close_ts"]})
            demand_zones = demand_zones[-10:]

        # 2. Causal 3-candle Fair Value Gaps (FVGs) completed at bar i.
        if b["low"] > bars_10s[i - 2]["high"]:
            bull_fvgs.append({"low": bars_10s[i - 2]["high"], "high": b["low"], "ts": b["close_ts"]})
            bull_fvgs = bull_fvgs[-8:]
        elif b["high"] < bars_10s[i - 2]["low"]:
            bear_fvgs.append({"low": b["high"], "high": bars_10s[i - 2]["low"], "ts": b["close_ts"]})
            bear_fvgs = bear_fvgs[-8:]

        # 3. Zone touch-count weakening (prior zones tested without breaking on bar i).
        for z in supply_zones:
            if z["ts"] < b["close_ts"] and z["level"] - 5.0 <= b["high"] and b["close"] <= z["level"]:
                z["touches"] += 1
        for z in demand_zones:
            if z["ts"] < b["close_ts"] and b["low"] <= z["level"] + 5.0 and b["close"] >= z["level"]:
                z["touches"] += 1

        # 4. Identify broken supply/demand zones on bar i before pruning broken zones.
        broken_supply = [
            z
            for z in supply_zones
            if z["ts"] < b["close_ts"] and bars_10s[i - 1]["close"] <= z["level"] < b["close"]
        ]
        broken_demand = [
            z
            for z in demand_zones
            if z["ts"] < b["close_ts"] and bars_10s[i - 1]["close"] >= z["level"] > b["close"]
        ]

        # Prune zones that have been cleanly broken through.
        supply_zones = [z for z in supply_zones if z["ts"] == b["close_ts"] or b["close"] <= z["level"]]
        demand_zones = [z for z in demand_zones if z["ts"] == b["close_ts"] or b["close"] >= z["level"]]

        if i < 90:
            continue

        # Require contiguous bars around the decision + continuation and no huge 15m outage.
        if nxt["ts"] - b["ts"] != 10 or b["ts"] - bars_10s[i - 1]["ts"] != 10:
            continue
        if b["ts"] - bars_10s[i - 5]["ts"] != 50:
            continue
        if b["ts"] - bars_10s[i - 90]["ts"] > 960:
            continue

        if not broken_supply and not broken_demand:
            continue

        # 5. Chop gate: 60s range floor + 3m directional efficiency + 1m quiet regime filter.
        recent_6 = bars_10s[i - 5 : i + 1]
        range_60s = max(x["high"] for x in recent_6) - min(x["low"] for x in recent_6)
        if range_60s < min_range_60s:
            continue

        recent_18 = bars_10s[i - 17 : i + 1]
        rets_3m = [
            math.log(recent_18[k]["close"] / recent_18[k - 1]["close"])
            for k in range(1, len(recent_18))
            if recent_18[k - 1]["close"] > 0 and recent_18[k]["close"] > 0
        ]
        eff_denom = sum(abs(r) for r in rets_3m)
        efficiency_3m = abs(sum(rets_3m)) / eff_denom if eff_denom > 1e-12 else 0.0
        if efficiency_3m < min_efficiency_3m:
            continue
        if latest_regime is not None and latest_regime["quiet_regime"]:
            continue

        # 6. Dead-volume floor & aggressive dollar-flow confirmation (15s/30s/60s).
        buy_15s = float(b.get("buy_15s", b["buy_usd"]))
        sell_15s = float(b.get("sell_15s", b["sell_usd"]))
        buy_30s = float(b.get("buy_30s", sum(x["buy_usd"] for x in bars_10s[i - 2 : i + 1])))
        sell_30s = float(b.get("sell_30s", sum(x["sell_usd"] for x in bars_10s[i - 2 : i + 1])))
        buy_60s = float(b.get("buy_60s", sum(x["buy_usd"] for x in recent_6)))
        sell_60s = float(b.get("sell_60s", sum(x["sell_usd"] for x in recent_6)))

        tot_30s = buy_30s + sell_30s
        if tot_30s < min_flow_30s_usd:
            continue

        # 7. 4-timeframe alignment (15s, 1m, 3m, 15m).
        if bar15_close_ts:
            j15 = bisect_right(bar15_close_ts, b["close_ts"]) - 1
            if j15 >= 1 and (b["close_ts"] - bar15_close_ts[j15]) <= 15:
                dir_15s = 1 if bar15_closes[j15] > bar15_closes[j15 - 1] else -1
            else:
                dir_15s = 1 if b["close"] > bars_10s[i - 2]["close"] else -1
        else:
            dir_15s = 1 if b["close"] > bars_10s[i - 2]["close"] else -1

        dir_1m = 1 if b["close"] > bars_10s[i - 6]["close"] else -1
        dir_3m = 1 if b["close"] > bars_10s[i - 18]["close"] else -1
        dir_15m = 1 if b["close"] > bars_10s[i - 90]["close"] else -1
        mtf_sum = dir_15s + dir_1m + dir_3m + dir_15m

        # 8. Room-to-next-zone & 10-20s continuation confirmation.
        if broken_supply and mtf_sum >= 2 and buy_30s > 1.5 * sell_30s and buy_15s >= sell_15s:
            if require_weakened_zone and not any(z["touches"] >= 1 for z in broken_supply):
                continue
            overhead = [z["level"] for z in supply_zones if z["level"] > b["close"]]
            room = (min(overhead) - b["close"]) if overhead else float("inf")
            if room < min_room_usd:
                continue
            if nxt["close"] > b["close"]:
                signals.append(
                    {
                        "ts": decision_ts,
                        "side": "YES",
                        "mtf": mtf_sum,
                        "range_60s": range_60s,
                        "efficiency_3m": efficiency_3m,
                        "buy_30s": buy_30s,
                        "sell_30s": sell_30s,
                        "buy_60s": buy_60s,
                        "sell_60s": sell_60s,
                        "max_zone_touches": max(z["touches"] for z in broken_supply),
                        "fvg_aligned": any(f["low"] <= b["close"] <= f["high"] + 15.0 for f in bull_fvgs),
                    }
                )
        elif broken_demand and mtf_sum <= -2 and sell_30s > 1.5 * buy_30s and sell_15s >= buy_15s:
            if require_weakened_zone and not any(z["touches"] >= 1 for z in broken_demand):
                continue
            below = [z["level"] for z in demand_zones if z["level"] < b["close"]]
            room = (b["close"] - max(below)) if below else float("inf")
            if room < min_room_usd:
                continue
            if nxt["close"] < b["close"]:
                signals.append(
                    {
                        "ts": decision_ts,
                        "side": "NO",
                        "mtf": mtf_sum,
                        "range_60s": range_60s,
                        "efficiency_3m": efficiency_3m,
                        "buy_30s": buy_30s,
                        "sell_30s": sell_30s,
                        "buy_60s": buy_60s,
                        "sell_60s": sell_60s,
                        "max_zone_touches": max(z["touches"] for z in broken_demand),
                        "fvg_aligned": any(f["low"] - 15.0 <= b["close"] <= f["high"] for f in bear_fvgs),
                    }
                )

    return signals


def load_quotes_by_ticker(conn: sqlite3.Connection) -> tuple[dict[str, list[dict]], dict]:
    tables = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    ]
    meta: dict = {"tables": tables, "tickers": 0, "quotes": 0}
    if "quotes" not in tables:
        return {}, meta

    cols = [r[1] for r in conn.execute("PRAGMA table_info(quotes)").fetchall()]
    meta["quotes_columns"] = cols
    rows = conn.execute(
        "SELECT ticker, quote_at, received_at, yes_bid, yes_ask, no_bid, no_ask "
        "FROM quotes ORDER BY received_at ASC, quote_at ASC"
    ).fetchall()
    by_ticker: dict[str, list[dict]] = defaultdict(list)

    def norm(v):
        if v is None:
            return None
        x = float(v)
        return x / 100.0 if x > 1.0 else x

    for row in rows:
        ticker = row["ticker"]
        ts = row["received_at"] if row["received_at"] is not None else row["quote_at"]
        if not ticker or ts is None:
            continue
        by_ticker[ticker].append(
            {
                "ts": float(ts),
                "quote_at": float(row["quote_at"]) if row["quote_at"] is not None else float(ts),
                "yes_bid": norm(row["yes_bid"]),
                "yes_ask": norm(row["yes_ask"]),
                "no_bid": norm(row["no_bid"]),
                "no_ask": norm(row["no_ask"]),
            }
        )

    meta["tickers"] = len(by_ticker)
    meta["quotes"] = sum(len(v) for v in by_ticker.values())
    return dict(by_ticker), meta


def load_official_markets(
    lead_conn: sqlite3.Connection | None,
    history_conn: sqlite3.Connection | None,
) -> dict[str, dict]:
    """Load official Kalshi outcomes & metadata (never spot-price settlement proxies)."""
    markets: dict[str, dict] = {}
    if history_conn is not None:
        tables = {
            r[0]
            for r in history_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "markets" in tables:
            for row in history_conn.execute("SELECT ticker, close_time, raw FROM markets").fetchall():
                raw = json.loads(row["raw"])
                res = raw.get("result")
                actual_yes = 1 if res == "yes" else (0 if res == "no" else None)
                markets[row["ticker"]] = {
                    "close_time": int(row["close_time"]),
                    "actual_yes": actual_yes,
                    "strike": float(raw["floor_strike"]) if raw.get("floor_strike") is not None else None,
                    "source": "history.markets",
                }
    if lead_conn is not None:
        tables = {
            r[0]
            for r in lead_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "outcomes" in tables:
            for row in lead_conn.execute(
                "SELECT ticker, close_time, actual_yes FROM outcomes"
            ).fetchall():
                t = row["ticker"]
                cur = markets.get(t, {})
                cur["close_time"] = int(row["close_time"])
                cur["actual_yes"] = int(row["actual_yes"])
                cur["source"] = "lead.outcomes"
                markets[t] = cur
    return markets


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _summarize_trades(trades: list[dict], venue: str, tp_cents: int | None) -> dict:
    if not trades:
        return {
            "venue": venue,
            "tp_cents": tp_cents,
            "trades": 0,
            "distinct_contracts": 0,
            "distinct_utc_days": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "limit_fill_rate": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "net_pnl": 0.0,
            "net_pnl_ex_largest_winner": 0.0,
            "largest_winner": 0.0,
            "status": "INCONCLUSIVE",
        }

    nets = [t["net"] for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    max_win = max(max(nets), 0.0)
    total_net = sum(nets)
    net_ex = total_net - max_win
    contracts = len({t["ticker"] for t in trades})
    days = len({_utc_day(t["entry_ts"]) for t in trades})

    if days < 2:
        status = "INCONCLUSIVE"
    elif total_net > 0 and net_ex > 0:
        status = "GO"
    else:
        status = "STOP"

    return {
        "venue": venue,
        "tp_cents": tp_cents,
        "trades": len(trades),
        "distinct_contracts": contracts,
        "distinct_utc_days": days,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades), 4),
        "limit_fill_rate": round(sum(1 for t in trades if t.get("filled_limit")) / len(trades), 4),
        "avg_win": round(sum(wins) / len(wins), 4) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else 0.0,
        "net_pnl": round(total_net, 4),
        "net_pnl_ex_largest_winner": round(net_ex, 4),
        "largest_winner": round(max_win, 4),
        "status": status,
    }


def replay_limit_scalp(
    signals: list[dict],
    quotes_by_ticker: dict[str, list[dict]],
    official_markets: dict[str, dict],
    tp_cents: int,
    venue: str,
    max_entry_ask: float = 0.80,
    max_spread: float = 0.05,
    min_remaining_s: float = 180.0,
    entry_delay_s: float = 5.0,
    budget: Decimal = BUDGET,
) -> dict:
    """Replay one-and-done resting limit-sell scalp; unfilled exits settle at official outcome."""
    tp = Decimal(tp_cents) / Decimal("100")
    trades: list[dict] = []
    sig_ts = [s["ts"] for s in signals]
    skipped_unsettled = 0

    for ticker, qlist in quotes_by_ticker.items():
        if len(qlist) < 5:
            continue
        meta = official_markets.get(ticker)
        if meta is None or meta.get("actual_yes") not in (0, 1):
            skipped_unsettled += 1
            continue
        close_time = float(meta["close_time"])
        actual_yes = int(meta["actual_yes"])

        t_start = qlist[0]["ts"]
        q_ts = [q["ts"] for q in qlist]
        idx = bisect_right(sig_ts, t_start)

        while idx < len(signals) and signals[idx]["ts"] <= close_time - min_remaining_s:
            sig = signals[idx]
            idx += 1
            t_entry = sig["ts"] + entry_delay_s
            qi = bisect_right(q_ts, t_entry)
            if qi >= len(qlist) or (qlist[qi]["ts"] - t_entry) > 10.0:
                continue

            entry_q = qlist[qi]
            if entry_q["quote_at"] > close_time - min_remaining_s + entry_delay_s + 10.0:
                continue
            side = sig["side"]
            ask_f = entry_q["yes_ask"] if side == "YES" else entry_q["no_ask"]
            bid_f = entry_q["yes_bid"] if side == "YES" else entry_q["no_bid"]
            if (
                ask_f is None
                or bid_f is None
                or ask_f <= 0.0
                or ask_f > max_entry_ask
                or (ask_f - bid_f) > max_spread
                or ask_f < bid_f
            ):
                continue

            ask = Decimal(str(round(ask_f, 2)))
            qty = size_contracts(ask, venue, budget=budget)
            if qty <= 0:
                continue

            target_sell = min(Decimal("0.99"), ask + tp)
            cost = Decimal(qty) * ask + entry_fee(ask, qty, venue)

            filled_limit = False
            exit_px = Decimal("0.00")
            for fq in qlist[qi + 1 :]:
                if fq["quote_at"] > close_time:
                    break
                fb = fq["yes_bid"] if side == "YES" else fq["no_bid"]
                if fb is not None and Decimal(str(round(fb, 2))) >= target_sell:
                    filled_limit = True
                    exit_px = target_sell
                    break

            if filled_limit:
                proceeds = Decimal(qty) * exit_px - exit_fee(
                    exit_px, qty, venue, is_maker_limit=True
                )
            else:
                won_settlement = (side == "YES" and actual_yes == 1) or (
                    side == "NO" and actual_yes == 0
                )
                proceeds = Decimal(qty) * Decimal("1.00") if won_settlement else Decimal("0.00")

            net = proceeds - cost
            trades.append(
                {
                    "ticker": ticker,
                    "entry_ts": entry_q["ts"],
                    "side": side,
                    "ask": float(ask),
                    "qty": qty,
                    "filled_limit": filled_limit,
                    "net": float(round(net, 4)),
                }
            )
            break

    summary = _summarize_trades(trades, venue, tp_cents)
    summary["skipped_unsettled_tickers"] = skipped_unsettled
    return summary


def audit_legacy_ledger(root: Path) -> dict:
    """Receipt-level decomposition of the legacy settled ledger in data/paper.sqlite3 (UNITS=10000)."""
    db_path = root / "data" / "paper.sqlite3"
    conn = open_ro_sqlite(db_path)
    if conn is None:
        return {"status": "missing_db", "path": str(db_path)}

    try:
        tables = [
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        ]
        if "paper_orders" not in tables:
            return {"status": "missing_table", "tables_found": tables}

        rows = conn.execute("SELECT * FROM paper_orders WHERE status='settled'").fetchall()
        buckets = {
            "all": {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "contracts": 0,
                "gross_entry": Decimal("0"),
                "gross_payout": Decimal("0"),
                "fees": Decimal("0"),
                "actual_cost": Decimal("0"),
            },
            "lt_80c": {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "contracts": 0,
                "gross_entry": Decimal("0"),
                "gross_payout": Decimal("0"),
                "fees": Decimal("0"),
                "actual_cost": Decimal("0"),
            },
            "ge_80c": {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "contracts": 0,
                "gross_entry": Decimal("0"),
                "gross_payout": Decimal("0"),
                "fees": Decimal("0"),
                "actual_cost": Decimal("0"),
            },
        }

        for row in rows:
            qty = int(row["quantity"])
            if qty <= 0:
                continue
            price = Decimal(str(row["entry_price"]))
            actual_cost = Decimal(row["cost"]) / UNITS
            actual_payout = Decimal(row["payout"]) / UNITS
            gross_entry = price * Decimal(qty)
            fee_paid = actual_cost - gross_entry
            won = str(row["side"]).lower() == str(row["outcome"]).lower()

            keys = ("all", "ge_80c" if price >= Decimal("0.80") else "lt_80c")
            for k in keys:
                b = buckets[k]
                b["trades"] += 1
                if won:
                    b["wins"] += 1
                else:
                    b["losses"] += 1
                b["contracts"] += qty
                b["gross_entry"] += gross_entry
                b["gross_payout"] += actual_payout
                b["fees"] += fee_paid
                b["actual_cost"] += actual_cost

        def finalize(b: dict) -> dict:
            n = b["trades"]
            c = b["contracts"]
            gross_pnl = b["gross_payout"] - b["gross_entry"]
            net_pnl = b["gross_payout"] - b["actual_cost"]
            return {
                "trades": n,
                "wins": b["wins"],
                "losses": b["losses"],
                "trade_win_rate": round(b["wins"] / n, 4) if n else 0.0,
                "total_contracts": c,
                "contract_weighted_avg_entry_price": float(
                    round(b["gross_entry"] / Decimal(c), 4)
                )
                if c
                else 0.0,
                "contract_weighted_payout_rate": float(
                    round(b["gross_payout"] / Decimal(c), 4)
                )
                if c
                else 0.0,
                "gross_pnl_before_fees": float(round(gross_pnl, 4)),
                "total_fees": float(round(b["fees"], 4)),
                "net_pnl": float(round(net_pnl, 4)),
            }

        return {
            "status": "ok",
            "units": int(UNITS),
            "all": finalize(buckets["all"]),
            "entry_lt_80c": finalize(buckets["lt_80c"]),
            "entry_ge_80c": finalize(buckets["ge_80c"]),
        }
    finally:
        conn.close()


def _causal_brti_integral(
    brti_events: np.ndarray,
    brti_receipts: np.ndarray,
    brti_values: np.ndarray,
    start: float,
    as_of: float,
) -> float | None:
    """Causal piecewise-constant observed BRTI integral on [start, as_of]."""
    lo = int(np.searchsorted(brti_events, start - 2.0, side="left"))
    hi = int(np.searchsorted(brti_events, as_of, side="right"))
    points: dict[float, float] = {}
    for idx in range(lo, hi):
        if brti_receipts[idx] <= as_of:
            points[float(brti_events[idx])] = float(brti_values[idx])
    before = [t for t in points if t <= start]
    if not before:
        return None
    at = max(before)
    val = points[at]
    total = 0.0
    for nxt in sorted(t for t in points if t > start):
        if nxt - at > 2.1:
            return None
        total += val * (nxt - max(at, start))
        at = nxt
        val = points[nxt]
    if as_of - at > 2.1:
        return None
    return total + val * (as_of - max(at, start))


def audit_final_minute_average_moments(
    research_conn: sqlite3.Connection,
    quotes_by_ticker: dict[str, list[dict]],
    official_markets: dict[str, dict],
    *,
    min_confidence: float = 0.80,
    min_net_edge: float = 0.03,
    max_spread: float = 0.05,
    budget: Decimal = BUDGET,
    delays_s: tuple[float, ...] = (0.0, 2.0, 5.0),
) -> dict:
    """Second-by-second final-90s average_moments replay vs 1-leg Kalshi Direct taker fees."""
    rows = research_conn.execute(
        "SELECT event_at, available_at, json_extract(payload, '$.value') "
        "FROM samples WHERE source='brti' ORDER BY event_at ASC, available_at ASC"
    ).fetchall()
    if not rows:
        return {"status": "no_brti_data"}

    brti = np.asarray(rows, dtype=float)
    brti_events = brti[:, 0]
    brti_receipts = brti[:, 1]
    brti_values = brti[:, 2]

    tickers_eligible = [
        t
        for t in quotes_by_ticker
        if t in official_markets
        and official_markets[t].get("actual_yes") in (0, 1)
        and official_markets[t].get("strike") is not None
        and official_markets[t]["strike"] > 0
    ]

    coverage = {
        "quote_tickers": len(quotes_by_ticker),
        "with_official_outcome_and_strike": len(tickers_eligible),
        "with_brti_vol_coverage": 0,
        "with_fresh_quote_in_final_90s": 0,
    }

    trades_by_delay_cap90: dict[float, list[dict]] = {d: [] for d in delays_s}
    trades_by_delay_uncapped: dict[float, list[dict]] = {d: [] for d in delays_s}
    vol_cache: dict[int, float | None] = {}

    for ticker in sorted(tickers_eligible):
        meta = official_markets[ticker]
        close_time = int(meta["close_time"])
        strike = float(meta["strike"])
        actual_yes = int(meta["actual_yes"])
        qlist = quotes_by_ticker[ticker]
        q_ts = [q["ts"] for q in qlist]

        had_vol = False
        had_quote = False
        entered_cap90: set[float] = set()
        entered_uncapped: set[float] = set()

        for t in range(close_time - 90, close_time):
            if len(entered_cap90) == len(delays_s) and len(entered_uncapped) == len(delays_s):
                break

            # 1. Causal latest BRTI (event_at <= t, available_at <= t, age <= 5s).
            b_hi = int(np.searchsorted(brti_events, t, side="right"))
            b_lo = int(np.searchsorted(brti_events, t - 5.0, side="left"))
            spot = None
            best_ev = -1.0
            for bi in range(b_hi - 1, b_lo - 1, -1):
                if brti_receipts[bi] <= t and brti_events[bi] >= best_ev:
                    best_ev = float(brti_events[bi])
                    spot = float(brti_values[bi])
                    break
            if spot is None or spot <= 0:
                continue

            # 2. Causal 5-second BRTI adaptive volatility (completed 5s boundary + 1s buffer).
            vol_end = (t // 5) * 5 - 5
            if vol_end not in vol_cache:
                v_lo = int(np.searchsorted(brti_events, vol_end - 3602, side="left"))
                v_hi = int(np.searchsorted(brti_events, vol_end, side="right"))
                try:
                    stats = volatility_statistics(brti[v_lo:v_hi], vol_end)
                    vol_cache[vol_end] = float(stats["adaptive_variance"])
                except ValueError:
                    vol_cache[vol_end] = None
            adaptive_var = vol_cache[vol_end]
            if adaptive_var is None:
                continue
            had_vol = True

            # 3. Causal average_moments in final 90s (partial settlement window when < 60s).
            remaining = float(close_time - t)
            integral = None
            if remaining < 60.0:
                integral = _causal_brti_integral(
                    brti_events, brti_receipts, brti_values, float(close_time - 60), float(t)
                )
                if integral is None:
                    continue

            sigma = spot * math.sqrt(adaptive_var) / 10000.0
            mean, variance = average_moments(spot, sigma, remaining, observed_integral=integral)
            if variance <= 0:
                continue
            p_yes = float(np.clip(ndtr((mean - strike) / math.sqrt(variance)), 1e-6, 1.0 - 1e-6))

            # 4. Causal fresh Kalshi quote at second t (received_at <= t, age <= 5s).
            qi = bisect_right(q_ts, float(t)) - 1
            if qi < 0 or (t - q_ts[qi]) > 5.0:
                continue
            q = qlist[qi]
            if q["quote_at"] > close_time:
                continue
            had_quote = True

            side = "YES" if p_yes >= 0.5 else "NO"
            prob = p_yes if side == "YES" else (1.0 - p_yes)
            if prob < min_confidence:
                continue

            ask_f = q["yes_ask"] if side == "YES" else q["no_ask"]
            bid_f = q["yes_bid"] if side == "YES" else q["no_bid"]
            if (
                ask_f is None
                or bid_f is None
                or not (0.0 < ask_f < 1.0)
                or (ask_f - bid_f) > max_spread
                or ask_f < bid_f
            ):
                continue

            ask_sig = Decimal(str(round(ask_f, 2)))
            qty_sig = size_contracts(ask_sig, "kalshi_direct", budget=budget)
            if qty_sig <= 0:
                continue
            fee_sig = float(entry_fee(ask_sig, qty_sig, "kalshi_direct") / Decimal(qty_sig))
            if prob - float(ask_sig) - fee_sig < min_net_edge:
                continue

            won = (side == "YES" and actual_yes == 1) or (side == "NO" and actual_yes == 0)

            for delay_s in delays_s:
                if delay_s == 0.0:
                    fill_q = q
                else:
                    fi = bisect_right(q_ts, float(t) + delay_s)
                    if (
                        fi >= len(qlist)
                        or (qlist[fi]["ts"] - (t + delay_s)) > 10.0
                        or qlist[fi]["quote_at"] > close_time
                    ):
                        continue
                    fill_q = qlist[fi]

                fill_ask_f = fill_q["yes_ask"] if side == "YES" else fill_q["no_ask"]
                fill_bid_f = fill_q["yes_bid"] if side == "YES" else fill_q["no_bid"]
                if (
                    fill_ask_f is None
                    or fill_bid_f is None
                    or not (0.0 < fill_ask_f < 1.0)
                    or (fill_ask_f - fill_bid_f) > max_spread
                    or fill_ask_f < fill_bid_f
                ):
                    continue

                fill_ask = Decimal(str(round(fill_ask_f, 2)))
                qty = size_contracts(fill_ask, "kalshi_direct", budget=budget)
                if qty <= 0:
                    continue
                cost = Decimal(qty) * fill_ask + entry_fee(fill_ask, qty, "kalshi_direct")
                proceeds = Decimal(qty) if won else Decimal("0.00")
                trade_rec = {
                    "ticker": ticker,
                    "entry_ts": float(fill_q["ts"]),
                    "remaining_s": int(remaining),
                    "side": side,
                    "prob": round(prob, 4),
                    "ask": float(fill_ask),
                    "qty": qty,
                    "won": won,
                    "net": float(round(proceeds - cost, 4)),
                }
                if ask_f < 0.90 and delay_s not in entered_cap90:
                    trades_by_delay_cap90[delay_s].append(trade_rec)
                    entered_cap90.add(delay_s)
                if delay_s not in entered_uncapped:
                    trades_by_delay_uncapped[delay_s].append(trade_rec)
                    entered_uncapped.add(delay_s)

        if had_vol:
            coverage["with_brti_vol_coverage"] += 1
        if had_quote:
            coverage["with_fresh_quote_in_final_90s"] += 1

    return {
        "status": "ok",
        "coverage": coverage,
        "policy_ask_lt_90c_by_delay": {
            f"{d:.0f}s": _summarize_trades(trades_by_delay_cap90[d], f"kalshi_direct_final90s_lt90_d{d:.0f}s", None)
            for d in delays_s
        },
        "policy_ask_uncapped_by_delay": {
            f"{d:.0f}s": _summarize_trades(trades_by_delay_uncapped[d], f"kalshi_direct_final90s_all_d{d:.0f}s", None)
            for d in delays_s
        },
    }


def _format_gate_table(rows: list[dict]) -> str:
    headers = (
        "venue",
        "tp_cents",
        "trades",
        "distinct_contracts",
        "distinct_utc_days",
        "win_rate",
        "limit_fill_rate",
        "avg_win",
        "avg_loss",
        "net_pnl",
        "net_pnl_ex_largest_winner",
        "status",
    )
    lines = [" | ".join(headers), " | ".join("---" for _ in headers)]
    for r in rows:
        lines.append(
            " | ".join(
                [
                    str(r.get("venue", "")),
                    str(r.get("tp_cents", "-")),
                    str(r.get("trades", 0)),
                    str(r.get("distinct_contracts", 0)),
                    str(r.get("distinct_utc_days", 0)),
                    f"{r.get('win_rate', 0.0):.4f}",
                    f"{r.get('limit_fill_rate', 0.0):.4f}",
                    f"{r.get('avg_win', 0.0):.4f}",
                    f"{r.get('avg_loss', 0.0):.4f}",
                    f"{r.get('net_pnl', 0.0):.4f}",
                    f"{r.get('net_pnl_ex_largest_winner', 0.0):.4f}",
                    str(r.get("status", "INCONCLUSIVE")),
                ]
            )
        )
    return "\n".join(lines)


def main() -> int:
    root = Path.cwd()
    before = {rel: sha256_file(root / rel) for rel in PROTECTED_FILES}

    r_conn = open_ro_sqlite(root / "data" / "research.sqlite3")
    l_conn = open_ro_sqlite(root / "data" / "lead.sqlite3")
    h_conn = open_ro_sqlite(root / "data" / "history.sqlite3")
    if r_conn is None or l_conn is None:
        print(
            json.dumps(
                {
                    "error": "Missing local SQLite databases. Run from C:\\Users\\prate\\Desktop\\15minbtc.",
                    "research_exists": r_conn is not None,
                    "lead_exists": l_conn is not None,
                },
                indent=2,
            )
        )
        return 1

    try:
        bars_10s, bars_15s, r_meta = build_subminute_bars_from_trades(r_conn)
        signals_all = detect_terminal_signals(bars_10s, bars_15s, require_weakened_zone=False)
        signals_weakened = detect_terminal_signals(bars_10s, bars_15s, require_weakened_zone=True)
        quotes, l_meta = load_quotes_by_ticker(l_conn)
        official_markets = load_official_markets(l_conn, h_conn)

        results = []
        for venue in VENUES:
            for tp_cents in TP_CENTS_GRID:
                results.append(
                    replay_limit_scalp(
                        signals_all,
                        quotes,
                        official_markets,
                        tp_cents=tp_cents,
                        venue=venue,
                    )
                )

        weakened_results = []
        for venue in ("kalshi_direct", "polymarket_us_api_promo"):
            for tp_cents in TP_CENTS_GRID:
                res = replay_limit_scalp(
                    signals_weakened,
                    quotes,
                    official_markets,
                    tp_cents=tp_cents,
                    venue=venue,
                )
                res["filter"] = "weakened_zone_ge_1_touch"
                weakened_results.append(res)

        ledger_audit = audit_legacy_ledger(root)
        final_minute_check = audit_final_minute_average_moments(
            r_conn, quotes, official_markets
        )
    finally:
        r_conn.close()
        l_conn.close()
        if h_conn is not None:
            h_conn.close()

    after = {rel: sha256_file(root / rel) for rel in PROTECTED_FILES}
    if before != after:
        print("ERROR: Protected file hash changed!", file=sys.stderr)
        return 1

    any_go = any(r["status"] == "GO" for r in results)
    payload = {
        "research_meta": r_meta,
        "lead_meta": l_meta,
        "official_markets_loaded": len(official_markets),
        "signals_all": len(signals_all),
        "signals_weakened_zone": len(signals_weakened),
        "backtest_grid": results,
        "weakened_zone_subcheck": weakened_results,
        "legacy_ledger_audit": ledger_audit,
        "final_minute_average_moments_check": final_minute_check,
        "overall_gate": "GO" if any_go else "STOP",
        "protected_files_unchanged": True,
        "protected_sha256": after,
    }
    print("=== TERMINAL BACKTEST GATE TABLE ===")
    print(_format_gate_table(results))
    print("\n=== FULL JSON REPORT ===")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
