"""Isolated causal Terminal-terminal movement training and quote-based simulation.

python -B -m btc15.terminal_pressure build
python -B -m btc15.terminal_pressure train --run <directory>

Source databases are opened read-only. No model pointers, broker APIs, or live
collector changes. Terminal rules are replayed incrementally on CLOSED bars;
continuation signals become features only when their confirmation bar closes.
"""
from __future__ import annotations

import argparse
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time

import joblib
import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import softmax
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.metrics import accuracy_score, balanced_accuracy_score, log_loss
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .terminal_backtest import _rollup_5s_buckets
from .terminal_chart import _upsert_zone, compute_contract_analytics, utc_session_info
from .fees import GOLD, fee_total, sized_order
from .resale_check import valid_quote

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "btc15-terminal-pressure-v1"
VALIDATION_START = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
TEST_START = datetime(2026, 12, 2, 12, tzinfo=timezone.utc).timestamp()
PURGE = 3 * 3600
SPOT_HORIZON = 60
CONTRACT_HORIZON = 120
STEP = 30
CLASSES = ("DOWN", "FLAT", "UP")
PROTECTED = (
    "config.json", "artifacts/uncertainty_trial.json",
    "artifacts/uncertainty/model.json", "artifacts/index_queue/model.json",
    "artifacts/contract_direction_display.json", "artifacts/minute_model.json",
    "artifacts/model.json",
)


def hashes(root):
    return {p: hashlib.sha256((root / p).read_bytes()).hexdigest()
            for p in PROTECTED if (root / p).exists()}


def write_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding="utf-8")


def read_only(path):
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def partition(at, label_at):
    """Three-hour embargo before each boundary; do not split a 15m window."""
    close = (int(at) // 900 + 1) * 900
    if close < VALIDATION_START and label_at < VALIDATION_START - PURGE:
        return "train"
    if VALIDATION_START <= at < TEST_START and label_at < TEST_START - PURGE:
        return "validation"
    if at >= TEST_START:
        return "historical_test"
    return None


class Series:
    def __init__(self, rows):
        self.rows = rows
        self.times = np.asarray([r["available_at"] for r in rows])

    def at(self, at, max_age=5):
        pos = bisect_right(self.times, at) - 1
        for i in range(pos, max(-1, pos - 12), -1):
            row = self.rows[i]
            if at - row["available_at"] > max_age:
                break
            if 0 <= at - row["event_at"] <= max_age:
                return row
        return None


class NumericRows:
    """Expose row access while keeping the large recorded feed in numeric arrays."""
    def __init__(self, owner):
        self.owner = owner

    def __len__(self):
        return len(self.owner.times)

    def __getitem__(self, key):
        if isinstance(key, slice):
            return [self[i] for i in range(*key.indices(len(self)))]
        s = self.owner
        return dict(available_at=float(s.times[key]), event_at=float(s.events[key]),
                    payload={n: float(v) for n, v in zip(s.fields, s.values[key]) if np.isfinite(v)})


class NumericSeries(Series):
    def __init__(self, times, events, values, fields):
        self.times = np.frombuffer(times, dtype=np.float64)
        self.events = np.frombuffer(events, dtype=np.float64)
        self.fields = fields
        self.values = np.frombuffer(values, dtype=np.float64).reshape((-1, len(fields)))
        self.rows = NumericRows(self)

    def column(self, name):
        return self.values[:, self.fields.index(name)]

    def first_after(self, due, tolerance=2):
        pos = bisect_left(self.times, due)
        for row in self.rows[pos:pos + 12]:
            if row["available_at"] > due + tolerance:
                break
            if due <= row["event_at"] <= row["available_at"]:
                return row
        return None


class QuoteBook:
    def __init__(self, rows):
        self.rows = [r for r in rows if valid_quote(r)]
        self.times = [r["received_at"] for r in self.rows]

    def at(self, at):
        i = bisect_right(self.times, at) - 1
        if i >= 0 and 0 <= at - self.rows[i]["received_at"] <= 5:
            return self.rows[i]
        return None

    def after(self, due, deadline):
        i = bisect_left(self.times, due)
        for q in self.rows[i:i + 30]:
            if q["received_at"] > deadline:
                break
            if q["quote_at"] >= due:
                return q
        return None


class TerminalState:
    """Streaming terminal rules, with explicit pending confirmation state.

    Uses the terminal's idle expiry, four-nearest-zone pruning and FVG rules.
    Unlike the display's repeated trailing-three-hour reconstruction, this
    replay retains causally evolving state between updates. No future bars
    can modify an already emitted feature vector.
    """
    def __init__(self, tf):
        self.tf = tf
        self.bars = deque(maxlen=10800 // tf + 2)
        self.supply, self.demand, self.bull, self.bear = [], [], [], []
        self.signals = deque(maxlen=80)
        self.pending = None
        self.oracle = None

    def _confirm(self, current):
        p = self.pending
        if not p or current["ts"] - p["bar"]["ts"] != self.tf:
            return
        for side, kind, weakened, fvg, fresh_block in p["candidates"]:
            yes = side == 1
            flow = p["flow"]
            cont = current["close"] > p["bar"]["close"] if yes else current["close"] < p["bar"]["close"]
            room = p["room_up"] if yes else p["room_down"]
            flow30 = flow[30][0] > 1.5 * flow[30][1] if yes else flow[30][1] > 1.5 * flow[30][0]
            flow_other = all(a >= b if yes else b >= a for a, b in (flow[15], flow[60]))
            mtf = p["mtf"] >= 2 if yes else p["mtf"] <= -2
            full = p["mtf"] == (4 if yes else -4)
            score = sum((True, weakened, room is None or room >= 15, fvg,
                         p["range"] >= 25, p["eff"] >= .15, sum(flow[30]) >= 30000,
                         flow30, flow_other, mtf, cont))
            if full and score < 11:
                score += 1
            grade = "A" if cont and score >= 9 else "B" if cont and score >= 7 else "C"
            blocked = grade in ("A", "B") and fresh_block
            if blocked:
                grade = "C"
            self.signals.append(dict(close_ts=current["close_ts"], side=side,
                                     grade=grade, score=score, setup=kind,
                                     continuation=cont, fresh_zone_blocked=blocked,
                                     weakened=weakened))
            break

    def push(self, bar, fifteen, fifteen_times):
        if self.bars and bar["ts"] != self.bars[-1]["ts"] + self.tf:
            self.__init__(self.tf)
        self._confirm(bar)
        self.pending = None
        self.bars.append(bar)
        if len(self.bars) < 3:
            return
        bars = list(self.bars)
        b, prev, prev2 = bars[-1], bars[-2], bars[-3]
        recent60 = bars[-60 // self.tf:]
        rng = max(x["high"] for x in recent60) - min(x["low"] for x in recent60)
        band, gap = max(4, min(14, .25 * rng)), max(12, .30 * rng)
        body = abs(prev["close"] - prev["open"])
        for kind, pivot in (("supply", prev["high"] > prev2["high"] and prev["high"] > b["high"]),
                            ("demand", prev["low"] < prev2["low"] and prev["low"] < b["low"])):
            if not pivot:
                continue
            supply = kind == "supply"
            level = prev["high"] if supply else prev["low"]
            edge = max(prev["open"], prev["close"]) if supply else min(prev["open"], prev["close"])
            wick = level - edge if supply else edge - level
            rejection = wick > 0 and wick >= 2 * body
            lo = max(level - band, min(edge, level - 2)) if supply else level
            hi = level if supply else min(level + band, max(edge, level + 2))
            z = dict(id=f"{kind}-{prev['ts']}", kind=kind, level=level, low=lo, high=hi,
                     rejection=rejection, tag=("SR" if supply else "DR") if rejection else ("S" if supply else "D"),
                     touches=0, weakened=False, created_ts=prev["ts"],
                     confirmed_ts=b["close_ts"], last_touched_ts=b["close_ts"])
            zones = self.supply if supply else self.demand
            _upsert_zone(zones, z, kind=kind, min_gap=gap, max_band=band)
        if b["low"] > prev2["high"]:
            self.bull.append(dict(low=prev2["high"], high=b["low"], ts=prev["ts"]))
            self.bull = self.bull[-8:]
        elif b["high"] < prev2["low"]:
            self.bear.append(dict(low=b["high"], high=prev2["low"], ts=prev["ts"]))
            self.bear = self.bear[-8:]
        self.bull = [f for f in self.bull if f["ts"] == prev["ts"] or b["low"] > f["low"]]
        self.bear = [f for f in self.bear if f["ts"] == prev["ts"] or b["high"] < f["high"]]
        for zones, supply in ((self.supply, True), (self.demand, False)):
            for z in zones:
                touched = (b["high"] >= z["level"] - 5 and b["close"] <= z["level"]) if supply else (
                    b["low"] <= z["level"] + 5 and b["close"] >= z["level"])
                if z["confirmed_ts"] < b["close_ts"] and touched:
                    z["touches"] += 1
                    z["last_touched_ts"] = b["close_ts"]
                    z["weakened"] = True
        broken_s = [z for z in self.supply if z["confirmed_ts"] < b["close_ts"] and prev["close"] <= z["level"] < b["close"]]
        broken_d = [z for z in self.demand if z["confirmed_ts"] < b["close_ts"] and prev["close"] >= z["level"] > b["close"]]
        rejected_s = [z for z in self.supply if z["confirmed_ts"] < b["close_ts"] and b["high"] >= z["level"] - 5
                      and b["close"] < b["open"] and b["close"] <= z["level"]]
        rejected_d = [z for z in self.demand if z["confirmed_ts"] < b["close_ts"] and b["low"] <= z["level"] + 5
                      and b["close"] > b["open"] and b["close"] >= z["level"]]
        for name, supply in (("supply", True), ("demand", False)):
            zones = getattr(self, name)
            zones = [z for z in zones if z["confirmed_ts"] == b["close_ts"] or (
                (b["close"] <= z["level"] if supply else b["close"] >= z["level"])
                and not (z["touches"] >= 4 and abs(z["level"] - b["close"]) > 10)
                and b["close_ts"] - z["last_touched_ts"] <= 1800)]
            setattr(self, name, sorted(zones, key=lambda z: abs(z["level"] - b["close"]))[:4])
        if len(bars) <= 900 // self.tf:
            return
        returns = np.diff(np.log([x["close"] for x in bars[-180 // self.tf:]]))
        denom = float(np.abs(returns).sum())
        efficiency = abs(float(returns.sum())) / denom if denom else 0.
        j = bisect_right(fifteen_times, b["close_ts"]) - 1
        if j >= 1 and b["close_ts"] - fifteen_times[j] <= 30:
            delta15 = fifteen[j]["close"] - fifteen[j - 1]["close"]
        else:
            delta15 = b["close"] - prev["close"]
        deltas = [delta15] + [b["close"] - bars[-1 - n // self.tf]["close"] for n in (60, 180, 900)]
        dirs = [1 if d > 0 else -1 for d in deltas]
        mtf = sum(dirs)
        flow = {n: (float(b.get(f"buy_{n}s", 0)), float(b.get(f"sell_{n}s", 0))) for n in (15, 30, 60)}
        up = [z["level"] - b["close"] for z in self.supply if z["level"] > b["close"]]
        down = [b["close"] - z["level"] for z in self.demand if z["level"] < b["close"]]
        room_up, room_down = min(up) if up else None, min(down) if down else None
        fresh_up = any(not z["weakened"] and 0 < z["level"] - b["close"] <= 15 for z in self.supply)
        fresh_down = any(not z["weakened"] and 0 < b["close"] - z["level"] <= 15 for z in self.demand)
        flow_dir = 1 if flow[30][0] > 1.2 * flow[30][1] else -1 if flow[30][1] > 1.2 * flow[30][0] else 0
        clear, volume_ok = rng >= 25 and efficiency >= .15, sum(flow[30]) >= 30000
        lean = 1 if clear and volume_ok and mtf >= 2 and flow_dir == 1 else (
            -1 if clear and volume_ok and mtf <= -2 and flow_dir == -1 else 0)
        invalid = (mtf >= 2 and flow_dir == -1) or (mtf <= -2 and flow_dir == 1)
        self.oracle = dict(price=b["close"], bar_close_ts=b["close_ts"], deltas=deltas, dirs=dirs,
                           mtf=mtf, flow=flow, range=rng, eff=efficiency, clear=clear,
                           volume_ok=volume_ok, lean=lean, invalid=invalid,
                           room_up=room_up, room_down=room_down,
                           fresh_up=fresh_up, fresh_down=fresh_down)
        candidates = []
        for side, kind, hits in ((1, "break_supply", broken_s), (1, "reject_demand", rejected_d),
                                 (-1, "break_demand", broken_d), (-1, "reject_supply", rejected_s)):
            if hits:
                fvg = any(f["low"] <= b["close"] <= f["high"] + 15 for f in self.bull) if side == 1 else (
                    any(f["low"] - 15 <= b["close"] <= f["high"] for f in self.bear))
                candidates.append((side, kind, any(z["touches"] >= 1 for z in hits), fvg,
                                   fresh_up if side == 1 else fresh_down))
        self.pending = dict(bar=b, candidates=candidates, mtf=mtf, flow=flow, range=rng,
                            eff=efficiency, room_up=room_up, room_down=room_down)

    def features(self, at):
        o, bars = self.oracle, list(self.bars)
        if not o or o["bar_close_ts"] != at:
            return None
        px, b = o["price"], bars[-1]
        p, t = {}, {}
        for i, n in enumerate((15, 60, 180, 900)):
            p[f"return_{n}"] = o["deltas"][i] / px * 10000
        p.update(body=(b["close"] - b["open"]) / px * 10000,
                 candle_range=(b["high"] - b["low"]) / px * 10000,
                 upper_wick=(b["high"] - max(b["close"], b["open"])) / px * 10000,
                 lower_wick=(min(b["close"], b["open"]) - b["low"]) / px * 10000)
        ret = np.diff(np.log([x["close"] for x in bars[-900 // self.tf:]]))
        p["volatility_60"] = max(float(np.std(ret)) * math.sqrt(60 / self.tf) * 10000, .01)
        p["range_60"] = o["range"] / px * 10000
        t.update(efficiency=o["eff"], chop_clear=float(o["clear"]), volume_ok=float(o["volume_ok"]),
                 mtf=o["mtf"], lean=o["lean"], invalidated=float(o["invalid"]),
                 fresh_up=float(o["fresh_up"]), fresh_down=float(o["fresh_down"]),
                 room_up=o["room_up"] / px * 10000 if o["room_up"] is not None else np.nan,
                 room_down=o["room_down"] / px * 10000 if o["room_down"] is not None else np.nan)
        for n, (buy, sell) in o["flow"].items():
            t[f"buy_log_{n}"] = math.log1p(buy)
            t[f"sell_log_{n}"] = math.log1p(sell)
            t[f"flow_{n}"] = (buy - sell) / (buy + sell) if buy + sell else 0.
        t["flow_acceleration"] = t["flow_15"] - t["flow_60"]
        for name, zones in (("supply", self.supply), ("demand", self.demand)):
            near = min(zones, key=lambda z: abs(z["level"] - px)) if zones else None
            t[name + "_count"] = len(zones)
            t[name + "_weak_count"] = sum(z["weakened"] for z in zones)
            t[name + "_rejection_count"] = sum(z["rejection"] for z in zones)
            t[name + "_distance"] = abs(near["level"] - px) / px * 10000 if near else np.nan
            t[name + "_width"] = (near["high"] - near["low"]) / px * 10000 if near else np.nan
            t[name + "_touches"] = near["touches"] if near else 0.
            t[name + "_age"] = min(at - near["confirmed_ts"], 10800) / 3600 if near else np.nan
        for name, gaps in (("bull_fvg", self.bull), ("bear_fvg", self.bear)):
            near = min(gaps, key=lambda f: abs((f["low"] + f["high"]) / 2 - px)) if gaps else None
            t[name + "_count"] = len(gaps)
            t[name + "_distance"] = ((near["low"] + near["high"]) / 2 - px) / px * 10000 if near else np.nan
            t[name + "_width"] = (near["high"] - near["low"]) / px * 10000 if near else np.nan
        recent = [s for s in self.signals if 0 <= at - s["close_ts"] <= 300]
        last = recent[-1] if recent else None
        for grade in ("A", "B", "C"):
            t["signal_" + grade + "_60"] = sum(s["grade"] == grade and at - s["close_ts"] <= 60 for s in recent)
        t.update(signal_side=last["side"] if last else 0, signal_score=last["score"] if last else 0,
                 signal_age=(at - last["close_ts"]) / 300 if last else 1,
                 signal_break=float("break" in last["setup"]) if last else 0,
                 signal_continuation=float(last["continuation"]) if last else 0,
                 signal_fresh_block=float(last["fresh_zone_blocked"]) if last else 0)
        return {**{f"price_{self.tf}_{k}": v for k, v in p.items()},
                **{f"terminal_{self.tf}_{k}": v for k, v in t.items()}}


def load_series(root, source, as_of):
    if source == "coinbase_micro":
        fields = ["mid", "spread_bps", "bid_depth_10_usd", "ask_depth_10_usd",
                  "book_imbalance_10", "microprice_offset_bps", "best_bid_size_btc",
                  "best_ask_size_btc", "bbo_ofi_schema"]
        fields += [f"{field}_{n}s" for n in (10, 30, 60) for field in
                   ("coverage", "trade_count", "flow_imbalance", "return")]
        fields = [n + "_bps" if n.startswith("return_") else n for n in fields]
        fields += [f"bbo_ofi_coverage_{n}s" for n in (10, 30, 60)]
        fields += [f"bbo_ofi_{n}s_depth_units" for n in (10, 30, 60)]
        fields += [f"bbo_update_count_{n}s" for n in (10, 30, 60)]
    else:
        fields = ["value", "avg_60s", "avg_count"] if source == "brti" else ["mid", "spread_bps", "book_imbalance_10"]
    times, events, values = array("d"), array("d"), array("d")
    with read_only(root / "data/research.sqlite3") as con:
        for r in con.execute("SELECT event_at,available_at,payload FROM samples "
                             "WHERE source=? AND available_at<=? ORDER BY available_at,event_at", (source, as_of)):
            payload = json.loads(r["payload"])
            times.append(r["available_at"])
            events.append(r["event_at"])
            values.extend(float(payload.get(n, np.nan)) for n in fields)
    print(f"Loaded {source}: {len(times):,} timestamped observations", flush=True)
    return NumericSeries(times, events, values, fields)


def trade_buckets(root, as_of):
    """Use max(receipt,event) as knowledge time, including clock-skew handling."""
    buckets, n = {}, 0
    with read_only(root / "data/research.sqlite3") as con:
        con.row_factory = None
        cur = con.execute("SELECT received_at,event_at,price,size,taker_side FROM trades "
                          "WHERE venue='coinbase' AND received_at<=? AND event_at<=? "
                          "ORDER BY received_at,event_at,trade_id", (as_of, as_of))
        for received, event, price, size, side in cur:
            if min(price, size) <= 0 or not math.isfinite(price + size + event + received):
                continue
            n += 1
            stamp = max(received, event)
            at = int(stamp // 5) * 5
            usd = price * size
            if at not in buckets:
                buckets[at] = [price, price, price, price, 0., 0., 0, stamp, stamp]
            b = buckets[at]
            b[1], b[2] = max(b[1], price), min(b[2], price)
            if stamp < b[7]:
                b[0], b[7] = price, stamp
            if stamp >= b[8]:
                b[3], b[8] = price, stamp
            b[4 if side == "buy" else 5] += usd
            b[6] += 1
            if n % 2000000 == 0:
                print(f"Aggregated {n:,} observed trades", flush=True)
    return {k: v[:7] for k, v in buckets.items()}, n


def make_bars(buckets):
    times = sorted(buckets)
    ten, fifteen = _rollup_5s_buckets(times, buckets)
    five = []
    for at in times:
        o, h, l, c, buy, sell, count = buckets[at]
        b = dict(ts=at, close_ts=at + 5, open=o, high=h, low=l, close=c,
                 buy_usd=buy, sell_usd=sell, trades=count)
        five.append(b)
    for bars in (five, fifteen):
        for b in bars:
            for n in (15, 30, 60):
                prior = [buckets[k] for k in range(b["close_ts"] - n, b["close_ts"], 5) if k in buckets]
                b[f"buy_{n}s"] = sum(v[4] for v in prior)
                b[f"sell_{n}s"] = sum(v[5] for v in prior)
    return {5: five, 10: [b for b in ten if all(k in buckets for k in range(b["ts"], b["close_ts"], 5))],
            15: [b for b in fifteen if all(k in buckets for k in range(b["ts"], b["close_ts"], 5))]}


def load_context(root, as_of):
    forecasts = defaultdict(list)
    with read_only(root / "data/paper.sqlite3") as con:
        for r in con.execute("SELECT details FROM minute_forecasts WHERE cutoff<=?", (as_of,)):
            f = json.loads(r["details"])
            created = f.get("forecast_created_at")
            if created and created <= as_of and f.get("target") and f.get("close_time"):
                forecasts[int(f["close_time"])].append(f)
    for values in forecasts.values():
        values.sort(key=lambda f: f["forecast_created_at"])
    books = defaultdict(list)
    with read_only(root / "data/lead.sqlite3") as con:
        for r in con.execute("SELECT * FROM quotes WHERE received_at<=? ORDER BY ticker,received_at,quote_at", (as_of,)):
            books[r["ticker"]].append(dict(r))
    return forecasts, {ticker: QuoteBook(q) for ticker, q in books.items()}


def context_features(at, states, micro, series, forecast, book):
    result = {}
    used = [at]
    for tf, state in states.items():
        f = state.features(at)
        if f is None:
            return None
        result.update(f)
    m = micro["payload"]
    used.extend((micro["available_at"], micro["event_at"]))
    for n in (10, 30, 60):
        result[f"price_micro_return_{n}"] = m[f"return_{n}s_bps"]
        result[f"pressure_trade_flow_{n}"] = m[f"flow_imbalance_{n}s"]
        result[f"pressure_trade_count_{n}"] = math.log1p(m[f"trade_count_{n}s"])
        previous = series["coinbase_micro"].at(at - n)
        prev_m = previous["payload"] if previous and previous["payload"].get("coverage_60s") == 1 else None
        result[f"pressure_flow_change_{n}"] = (m[f"flow_imbalance_{n}s"] - prev_m[f"flow_imbalance_{n}s"]) if prev_m else np.nan
        if previous:
            used.extend((previous["available_at"], previous["event_at"]))
    result.update(pressure_book_imbalance=m["book_imbalance_10"],
                  pressure_microprice=m["microprice_offset_bps"],
                  pressure_bid_depth=math.log1p(m["bid_depth_10_usd"]),
                  pressure_ask_depth=math.log1p(m["ask_depth_10_usd"]),
                  price_spread=m["spread_bps"])
    queue_ok = m.get("bbo_ofi_schema") == 1 and all(m.get(f"bbo_ofi_coverage_{n}s") == 1 for n in (10, 30, 60))
    result["pressure_queue_available"] = float(queue_ok)
    bid_size, ask_size = m.get("best_bid_size_btc", 0), m.get("best_ask_size_btc", 0)
    result["pressure_top_queue"] = (bid_size - ask_size) / (bid_size + ask_size) if queue_ok and bid_size + ask_size else np.nan
    for n in (10, 30, 60):
        result[f"pressure_queue_ofi_{n}"] = math.tanh(m[f"bbo_ofi_{n}s_depth_units"] / 10) if queue_ok else np.nan
        result[f"pressure_queue_updates_{n}"] = math.log1p(m[f"bbo_update_count_{n}s"]) if queue_ok else np.nan
    mids = []
    for name in ("bitstamp_quote", "bitfinex_quote", "kraken_quote"):
        row = series[name].at(at, 10)
        value = math.log(row["payload"]["mid"] / m["mid"]) * 10000 if row else np.nan
        result["pressure_" + name + "_basis"] = value
        if row:
            mids.append(row["payload"]["mid"])
            used.extend((row["available_at"], row["event_at"]))
    result["pressure_venue_count"] = len(mids)
    result["pressure_venue_dispersion"] = (max(mids) - min(mids)) / m["mid"] * 10000 if len(mids) > 1 else np.nan
    phase = 2 * math.pi * (at % 86400) / 86400
    result.update(context_time_sin=math.sin(phase), context_time_cos=math.cos(phase))
    session = utc_session_info(at)["session"]
    for name in ("Asia", "London", "Overlap", "NY"):
        result["context_session_" + name] = float(session == name)
    q = book.at(at) if book else None
    for side in ("yes", "no"):
        for field in ("bid", "ask"):
            result[f"quote_{side}_{field}"] = q[f"{side}_{field}"] if q else np.nan
        result[f"quote_{side}_spread"] = q[f"{side}_ask"] - q[f"{side}_bid"] if q else np.nan
        for n in (10, 30, 60):
            old = book.at(at - n) if book else None
            result[f"quote_{side}_change_{n}"] = q[f"{side}_bid"] - old[f"{side}_bid"] if q and old else np.nan
            if old:
                used.append(old["received_at"])
    if q:
        used.append(q["received_at"])
    index = series["brti"].at(at)
    spot = index["payload"]["value"] if index else m["mid"]
    if index:
        used.extend((index["available_at"], index["event_at"]))
    result["context_index_available"] = float(index is not None)
    result["context_index_spot_basis"] = math.log(spot / m["mid"]) * 10000 if index else np.nan
    result["context_forecast_available"] = float(forecast is not None)
    remaining = forecast["close_time"] - at if forecast else None
    strike = forecast["target"] if forecast else None
    if forecast:
        used.append(forecast["forecast_created_at"])
    result["context_minutes_remaining"] = remaining / 60 if remaining is not None else np.nan
    result["context_strike_distance"] = math.log(spot / strike) * 10000 if strike else np.nan
    observed = None
    if remaining is not None and 0 < remaining < 60 and index:
        start = forecast["close_time"] - 60
        brti = series["brti"]
        i, j = bisect_left(brti.times, start - 2), bisect_right(brti.times, at)
        points = sorted({r["event_at"]: r["payload"]["value"] for r in brti.rows[i:j]
                         if r["available_at"] <= at and r["event_at"] <= at}.items())
        before = [k for k, pair in enumerate(points) if pair[0] <= start]
        if before:
            pos = before[-1]
            segment = points[pos:] + [(at, spot)]
            if all(0 <= segment[k + 1][0] - segment[k][0] <= 2.1 for k in range(len(segment) - 1)):
                observed = sum(v * (nxt - max(ts, start)) for (ts, v), (nxt, _) in zip(segment, segment[1:]))
    analytics = compute_contract_analytics(
        spot=spot, spot_source="BRTI" if index else "Spot fallback", strike=strike,
        remaining_s=remaining, range_60s=states[10].oracle["range"],
        recent_closes=[b["close"] for b in list(states[10].bars)[-90:]], tf_seconds=10,
        lean_side="YES" if states[10].oracle["lean"] == 1 else "NO" if states[10].oracle["lean"] == -1 else "",
        yes_ask=q["yes_ask"] if q else None, no_ask=q["no_ask"] if q else None,
        observed_integral=observed)
    for key in ("dollars_per_min", "high_theta_stretch", "fair_yes_c", "fair_no_c",
                "yes_expensive", "no_expensive", "yes_edge_c", "no_edge_c",
                "guide_tp10_c", "guide_tp15_c", "guide_expensive"):
        result["context_" + key] = float(analytics[key]) if key in analytics else np.nan
    assert max(used) <= at, "Future information entered a feature vector"
    return result


def make_protocol(as_of, protected):
    return dict(schema=SCHEMA, as_of=as_of, protected_hashes=protected,
                decision_step_seconds=STEP, spot_horizon_seconds=SPOT_HORIZON,
                contract_horizon_seconds=CONTRACT_HORIZON,
                validation_start=VALIDATION_START, test_start=TEST_START,
                embargo_seconds=PURGE, research_only=True, automatic_promotion=False,
                spot_target="Future 60s midpoint return: DOWN/FLAT/UP, threshold max(2bps,0.5*past15m realized 60s volatility).",
                contract_target="YES and NO bid changes 120..130s after the decision; missing labels remain explicit.",
                feature_groups=["prices_context", "terminal", "terminal_pressure"],
                classifier_candidates=["regularized_logistic", "shallow_boosting"],
                regression_candidates=["ridge", "shallow_boosting"],
                classifier_selection="Minimum chronological validation log loss; temperature in [1,5] on validation only.",
                regression_selection="Minimum chronological validation equal-contract mean squared bid error.",
                early_alarm="Fixed directional probability >=0.60; prior30s move < half meaningful-move threshold; 60s cooldown.",
                execution="Recorded Robinhood quotes; $10 whole-contract budget; existing Gold fee assumptions; "
                          "1c adverse slippage per leg; 2c expected net buffer; <=5c spread, ask<90c; "
                          "5s delayed entry and fixed 15s stress; exit decision+120..130s; one entry per contract; "
                          "missing exits retain zero-recovery and $1-payout bounds.",
                terminal_replay="Incremental causal equivalent of indicator rules on closed 5/10/15s bars, reset after bar gaps; "
                                "idle expiry and nearest-zone pruning retained. State can persist beyond the display's "
                                "trailing-3h reconstruction, so this is not a pixel-exact historical display replay.",
                limitations=["Previously inspected historical dates are development evidence, not a prospective trial.",
                             "Repeated snapshots and overlapping labels are correlated; report contract/day aggregates.",
                             "Queue coverage is much shorter than price/flow coverage.",
                             "Public quotes do not establish executable size, actual fills, or venue latency."])


def build(root, directory=None, as_of=None):
    as_of = float(as_of or time.time())
    directory = directory or root / "artifacts/terminal_pressure_runs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory.mkdir(parents=True, exist_ok=False)
    protocol = make_protocol(as_of, hashes(root))
    write_json(directory / "protocol.json", protocol)
    print(f"Frozen protocol and data cutoff: {directory}", flush=True)
    buckets, trades = trade_buckets(root, as_of)
    bars = make_bars(buckets)
    del buckets
    print(f"Built closed-bar inputs from {trades:,} trades", flush=True)
    series = {s: load_series(root, s, as_of) for s in
              ("coinbase_micro", "brti", "bitstamp_quote", "bitfinex_quote", "kraken_quote")}
    forecasts, books = load_context(root, as_of)
    forecast_times = {close: [f["forecast_created_at"] for f in values] for close, values in forecasts.items()}
    micro = series["coinbase_micro"]
    good = micro.column("coverage_60s") == 1
    gaps = np.zeros(len(micro.rows), dtype=int)
    gaps[1:] = (np.diff(micro.times) > 5) | (~good[:-1]) | (~good[1:])
    gaps = np.cumsum(gaps)
    states = {tf: TerminalState(tf) for tf in (5, 10, 15)}
    positions = {tf: 0 for tf in states}
    fifteen_times = [b["close_ts"] for b in bars[15]]
    start = int(math.ceil(micro.times[0] / STEP) * STEP) + 900
    stop = int((as_of - CONTRACT_HORIZON - 15) // STEP) * STEP
    features, metadata, names, skipped = [], [], None, Counter()
    for at in range(start, stop + 1, STEP):
        for tf in states:
            while positions[tf] < len(bars[tf]) and bars[tf][positions[tf]]["close_ts"] <= at:
                states[tf].push(bars[tf][positions[tf]], bars[15], fifteen_times)
                positions[tf] += 1
        current = micro.at(at)
        if current is None or current["payload"].get("coverage_60s") != 1:
            skipped["missing_fresh_microstructure"] += 1
            continue
        close = (at // 900 + 1) * 900
        candidates = forecasts.get(close, [])
        fpos = bisect_right(forecast_times.get(close, []), at) - 1
        forecast = candidates[fpos] if fpos >= 0 else None
        ticker = forecast["ticker"] if forecast else None
        book = books.get(ticker)
        vector = context_features(at, states, current, series, forecast, book)
        if vector is None:
            skipped["incomplete_closed_bar_warmup"] += 1
            continue
        if names is None:
            names = list(vector)
        assert list(vector) == names
        future = micro.first_after(at + SPOT_HORIZON)
        begin_i = bisect_left(micro.times, at - 2)
        end_i = bisect_right(micro.times, future["available_at"]) - 1 if future else -1
        label_ok = future is not None and end_i >= begin_i and gaps[end_i] == gaps[begin_i] and good[end_i]
        threshold = max(2., .5 * vector["price_5_volatility_60"])
        spot_return = math.log(future["payload"]["mid"] / current["payload"]["mid"]) * 10000 if label_ok else None
        spot_class = (2 if spot_return > threshold else 0 if spot_return < -threshold else 1) if label_ok else None
        crossing_side, crossing_seconds = None, None
        if label_ok:
            lo, hi = bisect_right(micro.times, at), bisect_right(micro.times, at + SPOT_HORIZON)
            changes = np.log(micro.column("mid")[lo:hi] / current["payload"]["mid"]) * 10000
            crossings = np.flatnonzero(np.abs(changes) >= threshold)
            if len(crossings):
                first = int(crossings[0])
                crossing_side = 1 if changes[first] > 0 else -1
                crossing_seconds = float(micro.times[lo + first] - at)
        quote = book.at(at) if book else None
        exit_quote = book.after(at + CONTRACT_HORIZON, at + CONTRACT_HORIZON + 10) if book and close > at + CONTRACT_HORIZON + 10 else None
        entry5 = book.after(at + 5, min(at + 15, close - CONTRACT_HORIZON - 1)) if book else None
        entry15 = book.after(at + 15, min(at + 25, close - CONTRACT_HORIZON - 1)) if book else None
        label_at = max(at + CONTRACT_HORIZON + 10, future["available_at"] if future else at + SPOT_HORIZON)
        phase = partition(at, label_at)
        if phase is None:
            skipped["embargo"] += 1
            continue
        features.append([vector[n] for n in names])
        metadata.append(dict(decision_at=at, close_time=close, ticker=ticker, phase=phase,
                             spot_class=spot_class, spot_return_bps=spot_return, threshold_bps=threshold,
                             spot_label_at=future["available_at"] if label_ok else None,
                             crossing_side=crossing_side, crossing_seconds=crossing_seconds,
                             quiet_before=abs(current["payload"]["return_30s_bps"]) < threshold / 2,
                             queue_available=bool(vector["pressure_queue_available"]),
                             quote=quote, entry5=entry5, entry15=entry15, exit_quote=exit_quote,
                             contract_eligible=bool(quote and close > at + CONTRACT_HORIZON + 10),
                             contract_delta=[exit_quote[s + "_bid"] - quote[s + "_bid"] for s in ("yes", "no")]
                             if quote and exit_quote and close > at + CONTRACT_HORIZON + 10 else None))
        if len(metadata) % 2000 == 0:
            print(f"Built {len(metadata):,} causal training decisions through {datetime.fromtimestamp(at, timezone.utc).isoformat()}", flush=True)
    x = np.asarray(features, dtype=float)
    if not len(metadata):
        raise ValueError("No eligible causal snapshots")
    joblib.dump(dict(X=x, rows=metadata, feature_names=names, protocol=protocol), directory / "dataset.joblib", compress=3)
    summary = dict(rows=len(metadata), features=len(names), raw_trades=trades, skips=dict(skipped),
                   partitions={phase: dict(rows=sum(r["phase"] == phase for r in metadata),
                       queue_rows=sum(r["phase"] == phase and r["queue_available"] for r in metadata),
                       spot_labeled=sum(r["phase"] == phase and r["spot_class"] is not None for r in metadata),
                       contract_labeled=sum(r["phase"] == phase and r["contract_delta"] is not None for r in metadata))
                       for phase in ("train", "validation", "historical_test")},
                   protected_files_unchanged=hashes(root) == protocol["protected_hashes"])
    write_json(directory / "dataset_summary.json", summary)
    if not summary["protected_files_unchanged"]:
        raise ValueError("Protected files changed during the run")
    print(json.dumps(dict(output=str(directory), **summary), indent=2), flush=True)
    return directory


def group_weights(rows):
    counts = Counter(r["close_time"] for r in rows)
    w = np.array([1 / counts[r["close_time"]] for r in rows], dtype=float)
    return w * len(w) / w.sum()


def feature_indices(names, group):
    if group == "prices_context":
        return [i for i, n in enumerate(names) if n.startswith(("price_", "context_", "quote_"))]
    if group == "terminal":
        return [i for i, n in enumerate(names) if not n.startswith("pressure_")]
    if group == "terminal_pressure":
        return list(range(len(names)))
    raise ValueError(group)


def classifier(kind):
    if kind == "regularized_logistic":
        return make_pipeline(SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True),
                             StandardScaler(), LogisticRegression(C=.05, max_iter=1500, random_state=17))
    return make_pipeline(SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True),
                         HistGradientBoostingClassifier(max_iter=100, max_depth=3, max_leaf_nodes=8,
                             min_samples_leaf=100, l2_regularization=10,
                             early_stopping=False, random_state=17))


def regressor(kind):
    if kind == "ridge":
        return make_pipeline(SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True),
                             StandardScaler(), Ridge(alpha=100))
    return make_pipeline(SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True),
                         HistGradientBoostingRegressor(max_iter=100, max_depth=3, max_leaf_nodes=8,
                             min_samples_leaf=100, l2_regularization=10,
                             early_stopping=False, random_state=17))


def fit_estimator(model, x, y, weights):
    if hasattr(model, "steps"):
        key = model.steps[-1][0] + "__sample_weight"
        return model.fit(x, y, **{key: weights})
    return model.fit(x, y, sample_weight=weights)


def class_probabilities(model, x, temperature=1.):
    result = np.full((len(x), 3), 1e-12)
    result[:, model.classes_.astype(int)] = model.predict_proba(x)
    return softmax(np.log(np.maximum(result, 1e-12)) / temperature, axis=1)


def class_metrics(rows, p):
    y = np.array([r["spot_class"] for r in rows])
    w = group_weights(rows)
    guess = p.argmax(axis=1)
    confidence = p.max(axis=1)
    direction = y != 1
    high = confidence >= .8
    onehot = np.eye(3)[y]
    return dict(rows=len(rows), contracts=len(set(r["close_time"] for r in rows)),
                accuracy=float(accuracy_score(y, guess, sample_weight=w)),
                balanced_accuracy=float(balanced_accuracy_score(y, guess, sample_weight=w)),
                log_loss=float(log_loss(y, p, labels=[0, 1, 2], sample_weight=w)),
                brier=float(np.average(np.sum((p - onehot) ** 2, axis=1), weights=w)),
                direction_accuracy_on_nonflat=float(np.average(
                    (np.where(p[:, 2] >= p[:, 0], 2, 0) == y)[direction], weights=w[direction])) if direction.any() else None,
                class_counts=dict(Counter(CLASSES[int(i)] for i in y)),
                above80_rows=int(high.sum()),
                above80_accuracy=float(np.average((guess == y)[high], weights=w[high])) if high.any() else None)


def early_alarms(rows, p):
    alarms, busy = [], 0.
    for r, prob in zip(rows, p):
        at = r["decision_at"]
        side = 1 if prob[2] >= prob[0] else -1
        confidence = float(prob[2] if side == 1 else prob[0])
        if at < busy or not r["quiet_before"] or confidence < .6:
            continue
        busy = at + SPOT_HORIZON
        hit = r["crossing_side"] == side
        alarms.append(dict(decision_at=at, side=side, confidence=confidence,
                           first_cross_correct=hit,
                           horizon_class_correct=r["spot_class"] == (2 if side == 1 else 0),
                           lead_seconds=r["crossing_seconds"] if hit else None))
    correct = [r for r in alarms if r["first_cross_correct"]]
    return dict(alarms=len(alarms), correct_first_cross=len(correct),
                false_or_no_cross=len(alarms) - len(correct),
                first_cross_precision=len(correct) / len(alarms) if alarms else None,
                horizon_class_accuracy=float(np.mean([r["horizon_class_correct"] for r in alarms])) if alarms else None,
                median_seconds_to_threshold=float(np.median([r["lead_seconds"] for r in correct])) if correct else None,
                rows=alarms)


def regression_metrics(rows, delta):
    truth = np.array([r["contract_delta"] for r in rows])
    w = group_weights(rows)
    error = delta - truth
    actual = np.where(truth > .0005, 2, np.where(truth < -.0005, 0, 1))
    predicted = np.where(delta > .0005, 2, np.where(delta < -.0005, 0, 1))
    return dict(rows=len(rows), contracts=len(set(r["close_time"] for r in rows)),
                mean_squared_bid_error=float(np.average(np.mean(error ** 2, axis=1), weights=w)),
                mean_absolute_bid_error_cents=100 * float(np.average(np.mean(np.abs(error), axis=1), weights=w)),
                direction_accuracy=float(np.average(np.mean(predicted == actual, axis=1), weights=w)))


def predicted_exit_prices(row, delta):
    return np.clip([row["quote"][side + "_bid"] + d for side, d in zip(("yes", "no"), delta)], 0, 1)


def expected_order(ask, spread, predicted_bid):
    if ask >= .90 or spread > .05 + 1e-9 or ask + .01 >= 1:
        return None
    quantity, cost = sized_order(ask + .01, 10, GOLD)
    exit_price = max(0., float(predicted_bid) - .01)
    if not quantity or exit_price <= 0:
        return None
    net = quantity * exit_price - fee_total(exit_price, quantity, GOLD) - cost
    return (net, quantity, cost) if net / quantity >= .02 - 1e-9 else None


def trade_simulation(rows, deltas, delay=5):
    trades, used, skips = [], set(), Counter()
    for row, delta in zip(rows, deltas):
        ticker = row["ticker"]
        if ticker in used:
            continue
        current = row["quote"]
        expected = predicted_exit_prices(row, delta)
        options = []
        for i, side in enumerate(("yes", "no")):
            order = expected_order(current[side + "_ask"], current[side + "_ask"] - current[side + "_bid"], expected[i])
            if order:
                options.append((order[0], i, side))
        if not options:
            skips["no_predicted_net_edge"] += 1
            continue
        _, i, side = max(options)
        entry = row["entry5" if delay == 5 else "entry15"]
        if entry is None:
            skips["missing_delayed_entry"] += 1
            continue
        order = expected_order(entry[side + "_ask"], entry[side + "_ask"] - entry[side + "_bid"], expected[i])
        if not order:
            skips["failed_delayed_price_recheck"] += 1
            continue
        _, quantity, cost = order
        used.add(ticker)
        trade = dict(ticker=ticker, side=side, decision_at=row["decision_at"], entry_at=entry["received_at"],
                     entry_ask=entry[side + "_ask"], quantity=quantity, cost=cost,
                     predicted_exit_bid=float(expected[i]), entry_delay_seconds=entry["received_at"] - row["decision_at"])
        exit_quote = row["exit_quote"]
        if exit_quote is None:
            trade.update(state="missing_exit", lower_net=-cost, upper_net=quantity - cost)
        else:
            bid = exit_quote[side + "_bid"]
            price = max(0., bid - .01)
            exit_fee = fee_total(price, quantity, GOLD) if price > 0 else quantity * .01
            proceeds = max(0., quantity * price - exit_fee)
            net = proceeds - cost
            trade.update(state="closed" if proceeds > 0 else "uneconomical_exit_zero_recovery",
                         exit_at=exit_quote["received_at"], exit_bid=bid, net=net,
                         lower_net=net, upper_net=net,
                         gross=quantity * (bid - entry[side + "_ask"]),
                         fees=fee_total(entry[side + "_ask"] + .01, quantity, GOLD) + exit_fee)
        trades.append(trade)
    closed = [t for t in trades if t["state"] != "missing_exit"]
    lower = [t["lower_net"] for t in trades]
    day = defaultdict(float)
    for t in trades:
        key = datetime.fromtimestamp(t["entry_at"], timezone.utc).strftime("%Y-%m-%d")
        day[key] += t["lower_net"]
    positive = max([0.] + [t["lower_net"] for t in trades])
    return dict(entries=len(trades), completed=len(closed),
                missing_exits=len(trades) - len(closed), wins=sum(t.get("net", 0) > 0 for t in closed),
                completed_win_rate=sum(t.get("net", 0) > 0 for t in closed) / len(closed) if closed else None,
                completed_net=round(sum(t["net"] for t in closed), 4),
                net_zero_recovery_bound=round(sum(lower), 4),
                net_upper_missing_pay_one=round(sum(t["upper_net"] for t in trades), 4),
                net_bound_excluding_largest_winner=round(sum(lower) - positive, 4),
                daily_zero_recovery_net={k: round(v, 4) for k, v in sorted(day.items())},
                skips=dict(skips), trades=trades)


def daily_classification(rows, p):
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        groups[datetime.fromtimestamp(row["decision_at"], timezone.utc).strftime("%Y-%m-%d")].append(i)
    return {day: class_metrics([rows[i] for i in indices], p[indices]) for day, indices in sorted(groups.items())}


def train(root, directory):
    data = joblib.load(directory / "dataset.joblib")
    x, rows, names = data["X"], data["rows"], data["feature_names"]
    protocol = data["protocol"]
    if (directory / "report.json").exists():
        raise ValueError("This frozen run was already scored; use its saved report rather than refitting after test inspection")
    before = hashes(root)
    if before != protocol["protected_hashes"]:
        raise ValueError("Protected files changed since the data snapshot")
    phases = ("train", "validation", "historical_test")
    spot_ids = {phase: np.array([i for i, r in enumerate(rows) if r["phase"] == phase and r["spot_class"] is not None])
                for phase in phases}
    contract_ids = {phase: np.array([i for i, r in enumerate(rows) if r["phase"] == phase and r["contract_delta"] is not None])
                    for phase in phases}
    eligible_ids = {phase: np.array([i for i, r in enumerate(rows) if r["phase"] == phase and r["contract_eligible"]])
                    for phase in phases}
    if any(len(ids) < 100 for ids in spot_ids.values()) or any(len(ids) < 100 for ids in contract_ids.values()):
        raise ValueError("Insufficient examples in one chronological partition")
    spot_rows = {phase: [rows[i] for i in spot_ids[phase]] for phase in phases}
    contract_rows = {phase: [rows[i] for i in contract_ids[phase]] for phase in phases}
    y = np.array([r["spot_class"] for r in spot_rows["train"]])
    val_y = np.array([r["spot_class"] for r in spot_rows["validation"]])
    weights = group_weights(spot_rows["train"])
    val_weights = group_weights(spot_rows["validation"])
    prior = np.bincount(y, weights=weights, minlength=3) + 1
    prior /= prior.sum()
    report = dict(protocol=protocol, rows=len(rows), features=len(names), feature_names=names,
                  spot={}, contract={}, baselines={}, selections={},
                  data_summary=json.loads((directory / "dataset_summary.json").read_text()),
                  implementation=dict(missing_inputs="Training-only median imputation with missingness indicators; empty training columns use zero plus missingness flag.",
                                      source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()),
                  created_at=time.time())
    saved, spot_predictions, contract_predictions = {}, {}, {}
    # All choices use training and validation only. Test scoring follows
    # selection, with no threshold changes or refitting on the test period.
    with threadpool_limits(limits=2):
        for group in protocol["feature_groups"]:
            indices = feature_indices(names, group)
            fitted, candidates = {}, {}
            for kind in protocol["classifier_candidates"]:
                model = classifier(kind)
                fit_estimator(model, x[spot_ids["train"]][:, indices], y, weights)
                raw = class_probabilities(model, x[spot_ids["validation"]][:, indices])
                objective = lambda t: log_loss(val_y, softmax(np.log(np.maximum(raw, 1e-12)) / t, axis=1),
                                               labels=[0, 1, 2], sample_weight=val_weights)
                temperature = float(minimize_scalar(objective, bounds=(1, 5), method="bounded").x)
                prob = class_probabilities(model, x[spot_ids["validation"]][:, indices], temperature)
                score = class_metrics(spot_rows["validation"], prob)
                candidates[kind] = dict(validation=score, temperature=temperature)
                fitted[kind] = (model, temperature)
            choice = min(candidates, key=lambda k: candidates[k]["validation"]["log_loss"])
            model, temperature = fitted[choice]
            saved["spot_" + group] = dict(model=model, temperature=temperature, indices=indices, selected=choice)
            report["spot"][group] = dict(candidates=candidates, selected_by_validation=choice)
            print(f"Selected {group} spot model on validation: {choice}", flush=True)
            reg_fitted, reg_candidates = {}, {}
            truth = np.array([r["contract_delta"] for r in contract_rows["train"]])
            reg_weights = group_weights(contract_rows["train"])
            for kind in protocol["regression_candidates"]:
                models = []
                for side in (0, 1):
                    estimator = regressor(kind)
                    fit_estimator(estimator, x[contract_ids["train"]][:, indices], truth[:, side], reg_weights)
                    models.append(estimator)
                delta = np.column_stack([m.predict(x[contract_ids["validation"]][:, indices]) for m in models])
                reg_candidates[kind] = dict(validation=regression_metrics(contract_rows["validation"], delta))
                reg_fitted[kind] = models
            reg_choice = min(reg_candidates, key=lambda k: reg_candidates[k]["validation"]["mean_squared_bid_error"])
            saved["contract_" + group] = dict(models=reg_fitted[reg_choice], indices=indices, selected=reg_choice)
            report["contract"][group] = dict(candidates=reg_candidates, selected_by_validation=reg_choice)
            print(f"Selected {group} contract model on validation: {reg_choice}", flush=True)
        report["selections"]["spot_primary"] = min(report["spot"],
            key=lambda g: report["spot"][g]["candidates"][report["spot"][g]["selected_by_validation"]]["validation"]["log_loss"])
        report["selections"]["contract_primary"] = min(report["contract"],
            key=lambda g: report["contract"][g]["candidates"][report["contract"][g]["selected_by_validation"]]["validation"]["mean_squared_bid_error"])
        write_json(directory / "selection_before_test.json", report["selections"])
        joblib.dump(dict(schema=SCHEMA, feature_names=names, models=saved,
                         selections=report["selections"], protocol=protocol),
                    directory / "models.joblib", compress=3)
        for group in protocol["feature_groups"]:
            spec = saved["spot_" + group]
            for phase in ("validation", "historical_test"):
                prob = class_probabilities(spec["model"], x[spot_ids[phase]][:, spec["indices"]], spec["temperature"])
                report["spot"][group][phase] = class_metrics(spot_rows[phase], prob)
                alarm = early_alarms(spot_rows[phase], prob)
                report["spot"][group][phase]["early_alarms"] = {k: v for k, v in alarm.items() if k != "rows"}
                if phase == "historical_test":
                    spot_predictions[group] = prob
                    report["spot"][group]["daily_test"] = daily_classification(spot_rows[phase], prob)
                    queue = np.array([r["queue_available"] for r in spot_rows[phase]])
                    report["spot"][group]["queue_available_test"] = class_metrics(
                        [r for r, ok in zip(spot_rows[phase], queue) if ok], prob[queue]) if queue.any() else None
                    write_json(directory / (group + "_early_alarms.json"), alarm["rows"])
            spec = saved["contract_" + group]
            for phase in ("validation", "historical_test"):
                delta = np.column_stack([m.predict(x[contract_ids[phase]][:, spec["indices"]]) for m in spec["models"]])
                report["contract"][group][phase] = regression_metrics(contract_rows[phase], delta)
                eligible = [rows[i] for i in eligible_ids[phase]]
                all_delta = np.column_stack([m.predict(x[eligible_ids[phase]][:, spec["indices"]]) for m in spec["models"]])
                for delay in (5, 15):
                    sim = trade_simulation(eligible, all_delta, delay)
                    trades = sim.pop("trades")
                    report["contract"][group][phase][f"simulation_delay_{delay}"] = sim
                    write_json(directory / f"{group}_{phase}_trades_delay{delay}.json", trades)
                if phase == "historical_test":
                    contract_predictions[group] = all_delta
        test_rows = spot_rows["historical_test"]
        prior_p = np.tile(prior, (len(test_rows), 1))
        report["baselines"]["training_prior_spot"] = class_metrics(test_rows, prior_p)
        momentum_idx = names.index("price_micro_return_30")
        momentum = x[spot_ids["historical_test"], momentum_idx]
        momentum_guess = np.where(momentum > np.array([r["threshold_bps"] for r in test_rows]) / 2, 2,
                                  np.where(momentum < -np.array([r["threshold_bps"] for r in test_rows]) / 2, 0, 1))
        report["baselines"]["simple_momentum_spot_accuracy"] = float(np.average(
            momentum_guess == np.array([r["spot_class"] for r in test_rows]), weights=group_weights(test_rows)))
        zeros = np.zeros((len(contract_rows["historical_test"]), 2))
        report["baselines"]["unchanged_contract_bid"] = regression_metrics(contract_rows["historical_test"], zeros)
        report["baselines"]["abstention_net"] = 0
    report["protected_files_unchanged"] = hashes(root) == before
    if not report["protected_files_unchanged"]:
        raise ValueError("Protected files changed during fitting")
    export = []
    for j, row in enumerate(test_rows):
        export.append(dict(decision_at=row["decision_at"], close_time=row["close_time"],
                           actual_class=CLASSES[row["spot_class"]], return_bps=row["spot_return_bps"],
                           threshold_bps=row["threshold_bps"], quiet_before=row["quiet_before"],
                           predictions={g: [float(v) for v in p[j]] for g, p in spot_predictions.items()}))
    write_json(directory / "historical_test_predictions.json", export)
    write_json(directory / "report.json", report)
    summary_lines = [
        "BTC15 TERMINAL TERMINAL RESEARCH MODEL",
        f"Frozen data cutoff UTC: {datetime.fromtimestamp(protocol['as_of'], timezone.utc).isoformat()}",
        f"Historical test begins UTC: {datetime.fromtimestamp(TEST_START, timezone.utc).isoformat()}",
        f"Features: {len(names)}; decisions: {len(rows)}",
        "BTC 60-second classification: DOWN / FLAT / UP",
    ]
    for group, r in report["spot"].items():
        m = r["historical_test"]
        summary_lines.append(f"{group}: accuracy={m['accuracy']:.4%}, balanced={m['balanced_accuracy']:.4%}, "
                             f"log_loss={m['log_loss']:.5f}, alarms={m['early_alarms']['alarms']}, "
                             f"first_cross_precision={m['early_alarms']['first_cross_precision']}")
    summary_lines.append("Contract 120-second forecasts and 10 USD one-entry-per-contract simulations:")
    for group, r in report["contract"].items():
        m = r["historical_test"]
        sim = m["simulation_delay_5"]
        summary_lines.append(f"{group}: bid MAE cents={m['mean_absolute_bid_error_cents']:.4f}; "
                             f"entries={sim['entries']}, completed={sim['completed']}, "
                             f"net lower USD={sim['net_zero_recovery_bound']:.4f}, "
                             f"net upper USD={sim['net_upper_missing_pay_one']:.4f}")
    summary_lines += ["Selection: " + json.dumps(report["selections"]),
                      "Protected files unchanged: " + str(report["protected_files_unchanged"]),
                      "Historical research only. No automatic promotion or orders."]
    (directory / "results.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
    print("\n".join(summary_lines), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("build", "train"))
    parser.add_argument("--run", type=Path)
    parser.add_argument("--as-of", type=float)
    args = parser.parse_args()
    if args.stage == "build":
        build(ROOT, args.run, args.as_of)
    else:
        if args.run is None:
            parser.error("--run is required for training")
        train(ROOT, args.run)


if __name__ == "__main__":
    main()
