# BTC15 CLI Master Handoff — Decisions, Research, User Inputs & Starter Code

**Prepared:** December 3, 2026 (Pacific Time)  
**Target Workspace:** `C:\Users\prate\Desktop\15minbtc` ([github.com/asthanatanuj/15minbtc](https://github.com/asthanatanuj/15minbtc))  
**Intended Consumer:** Local CLI coding agent (`agy` / `gemini` / Codex) running inside `C:\Users\prate\Desktop\15minbtc`.  
**Status:** Research & offline backtesting only. No live or paper trading changes authorized until backtest gates pass.

---

## 1. User Goals, Inputs & Strategic Direction

This file consolidates the user’s stated objectives and constraints across the full multi-AI audit and research session:

1. **Stay focused on 15-minute Bitcoin (`KXBTC15M` / Polymarket BTC 15m):** The user explicitly declined pivoting away to weather markets right now and wants to determine if a genuinely profitable 15-minute BTC strategy can be built inside `15minbtc`.
2. **Test Bucko AI’s sub-minute scalping mechanics first:** After reviewing YoungBuffett’s (`@stonks`) live Polymarket BTC 15-minute streams (including a reported 16-1 three-day run), the user wants to reverse-engineer and test Bucko AI’s core tools—specifically **10s/15s sub-minute bars**, **supply and demand zones (with touch-count weakening)**, **buy-side vs. sell-side dollar pressure**, **4-timeframe alignment (`15s, 1m, 3m, 15m`)**, **chop gate**, **10–20s continuation confirmation**, and **resting limit-sell exits**—before deciding what to wire into `btc15/resale_ui.py`.
3. **Venue flexibility:** The user is open to moving off Robinhood onto **Kalshi Direct** or **Polymarket US** (CFTC-regulated, available in California) to eliminate Robinhood’s double-fee drag and access $0 maker limit exits.
4. **Execution workflow:** Work on a new git branch (`research/bucko-backtest`), backtest offline on existing local SQLite databases first, verify protected files are untouched, and wait for user approval after printing the summary table before modifying UI or live modules.

---

## 2. Mandatory Guardrails & Protected State

- **Create a new git branch first:** `git checkout -b research/bucko-backtest`.
- **Protect the live settlement trial:** Do NOT stop, restart, or modify the running `uncertainty-2026-11-30-v1` collector or dashboard (development review Dec 2, 2026 8:30 PM PT; fixed evaluation end Dec 7, 2026 8:30 PM PT).
- **Verify SHA-256 hashes before and after every run** for:
  - `config.json` (must keep `paper_entries_enabled=false`, `trade_alerts_enabled=false`)
  - `artifacts/uncertainty_trial.json`
  - `artifacts/uncertainty/model.json`
  - `artifacts/index_queue/model.json`
- **Read-only database access:** Open `data/research.sqlite3`, `data/lead.sqlite3`, `data/quote_audit.sqlite3`, and `data/paper.sqlite3` strictly read-only (`?mode=ro`). Remember `data/paper.sqlite3` legacy ledger uses `UNITS = 10000`.
- **Never read or print credentials** (`data/feed_credentials.json`, `data/notification_settings.json`, Telegram tokens, signing keys).
- **Fee rounding rule:** Always use `Decimal` cent-rounding (`quantize(Decimal("0.01"), rounding=ROUND_CEILING)`), never raw `ceil(0.07 * p * (1-p) * n)` which rounds to whole dollars.
- **No spot-price settlement proxies:** Use official Kalshi settlement outcomes ($0 or $1), never Coinbase spot at close (see `Prydae/kalshi-btc-audit` finding below).

---

## 3. Verified Research Findings & Multi-AI Audit Decisions

### 3.1 Repository State (`asthanatanuj/15minbtc`)
- **Strengths:** Rigorous anti-leakage purges (`btc15/model.py`, 27h lookback purge), causal `bisect_right` quote lookups (`btc15/resale_train.py`), 60-second CF Benchmarks BRTI averaging math (`average_moments` in `btc15/settlement_research.py`), and honest self-auditing (`PROFITABILITY_REVIEW.md`).
- **Key gaps identified:**
  - `PROFITABILITY_REVIEW.md` showed **market midpoint alone (`0.1347` Brier)** beat all 1-minute candle/index/quote-anchored models (`0.1379–0.1510`) on the 84-market comparison.
  - `btc15/features.py` runs on 1-minute OHLCV bars (`cutoff % 60 == 0`), missing sub-minute ticks, zones, and live dollar flow.
  - `btc15/fees.py` and `handoff_extension/` are hardwired to manual Robinhood execution (5–15s delay + 4.0¢ round-trip taker fees at 50¢).
  - Historical 120s net-profit resale model lost **-$18.562 before fees** (-$32.641 net across 25 trades); positive matched-test results (+$86.68 / +$126.18) depended entirely on a single +$136.73 trade.

### 3.2 Venue Fee Schedules (Verified December 2026)

| Venue | Standard Taker Fee (at 50¢) | Maker / Resting Limit Fee | Notes |
|---|---|---|---|
| **Robinhood Gold** ([RHD Fee Schedule](https://cdn.robinhood.com/assets/robinhood/legal/RHD_Fee_Schedule.pdf), [Surgence Labs](https://surgence.io/blog/best-prediction-market-app)) | **2.00¢/contract per leg** (4.00¢ round trip) | **2.00¢/contract** (still charged on resting limits) | `min(ceil(5%·p·(1-p)·n), 1¢·n) + 1¢·n` exchange fee; no order-book depth. |
| **Kalshi Direct (`KXBTC15M`)** ([Kalshi Fee Schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf), [Bot for Kalshi](https://www.botforkalshi.com/blog/kalshi-15-minute-bitcoin-markets)) | **1.75¢/contract per leg** (`0.07·p·(1-p)·n`) | **$0** (`M = 0` on `KXBTC15M`) | Full order-book depth via API; resting limit-sell exit pays $0 fee. |
| **Polymarket US (API)** ([Polymarket US Docs](https://docs.polymarket.us/fees), [The Defiant](https://thedefiant.io/news/cefi/polymarket-us-adds-70-taker-fee-rebate-for-straight-api-trades)) | **1.74¢** base (`0.0695`) / **~0.52¢** with **70% API rebate** through Dec 31, 2026 | **$0** (maker rebates require ≥$10M/mo) | CFTC-regulated, available in CA; app/web Tier 1 (<$10k/mo) is 2.75¢ (`0.11`)—use API only. |

### 3.3 External Benchmarks & Real-World Audits
- **OpenMarket ([arXiv:2607.26245](https://arxiv.org/abs/2607.26245)):** 727M rows, 43 microstructure features; walk-forward model failed to beat market-implied probability (-0.116 normalized payoff units/trade); Polymarket BTC15 quotes reacted to Binance moves in a median of **347 ms**.
- **Bot for Kalshi 6,298-window study ([Bot for Kalshi](https://www.botforkalshi.com/blog/kalshi-15-minute-bitcoin-markets)):** Leading-side rule yielded **+0.67¢/contract gross vs. 1.55¢ average Kalshi taker fee** (net negative). Best cell (1m before close) was +1.1¢ gross / +0.54¢ net on Kalshi direct (t = 0.93, statistically indistinguishable from zero; net negative on Robinhood).
- **Prydae/kalshi-btc-audit ([GitHub](https://github.com/Prydae/kalshi-btc-audit), [RESULTS.md](https://github.com/Prydae/kalshi-btc-audit/blob/main/RESULTS.md)):** Across 1,056 Kalshi-verified `KXBTC15M` windows, inferring settlements from Coinbase spot instead of Kalshi’s 60s CF Benchmarks BRTI average produced a **7.95% overall label error rate** (**40.5%** within $5 of strike), creating fake +33.5¢ backtest edges that collapsed to negative/zero once corrected. Across 506 live signals, fill rate was only 49–54% and filled trades won *less* often than unfilled trades (`PR_NO`: 58.7% filled vs. 71.4% unfilled).
- **On-chain profitable Polymarket BTC5/15 wallets:** Verified winners ([Bonereaper](https://www.polyresearchrobotics.com/reports/bonereaper), [FlippingSharks](https://www.polyresearchrobotics.com/reports/flippingsharks), [Sharky6999](https://www.polyresearchrobotics.com/reports/sharky6999), [RN1](https://www.polyresearchrobotics.com/reports/rn1)) earn **0.3%–1.5% ROI** on massive turnover ($1M–$29M/mo) via two-sided fair-value market making + $0 maker fees, holding **90%–99.9% of fills to settlement** rather than reselling early.

---

## 4. Bucko AI / YoungBuffett Strategy Teardown (71-Video Course + 16 Transcripts)

Audited from [bucko.ai/videos](https://www.bucko.ai/videos), [Whop: Bucko Oracle Insights ($49/mo)](https://whop.com/bucko/bucko-oracle-dashboard/), and 16 full November 2026 transcripts (`0t2gSiXfTVY`, `it8Jcx7l-Xg`, `t8UPtB1cWGw`, `1NmFbnp8amw`, `whFAISOafHQ`, `ZVWF84I0kLs`, `RFfyxdD-VRI`, `j0uQJQkARk0`, `5Nc9aZ0akzE`, `QLnTUjLDM-k`, `M9wDzlQSB54`, `XS05KqTCHLI`, `6mcKn6XbmcQ`, `ClRq1HyqMAY`, `rfl9jRTOXh0`, `Z1Dza2uVcPk`).

### 4.1 What the Paid Tool Does
1. **Bucko Terminal (Invite-Only TradingView Pine Script on 10s/15s BTC charts):**
   - Intracandle **11-confluence calculator** grading signals **A / B / C** (A & B displayed; C hidden; `Require Bias Alignment` turned OFF to trade both ways).
   - **Bucko Map:** Dynamic **supply zones** (red boxes above price), **demand zones** (green boxes below price), **rejection zones**, and **fair-value gaps (FVGs)**.
   - **Zone weakening mechanic:** Each time price tests a zone without breaking it, the zone weakens (switches to a **dotted line**), signaling liquidity exhaustion and higher breakout probability on subsequent touches.
   - **Chop Gate:** Flags tight, low-momentum range-bound chop so the trader stays out.
2. **Bucko Oracle (Web Dashboard, 30s refresh):**
   - **4-timeframe alignment view:** `15s, 1m, 3m, 15m` side-by-side.
   - **Buy-side vs. sell-side dollar pressure:** Rolling aggressive market buy USD vs. sell USD (e.g., `$199k sell vs. $20k buy`, `$513k buy vs. $139 sell`, `$1.2M sell`).
   - **Directional lean meter + invalidation alerts:** Flags `Mixed / Wait / Invalidated` when order flow contradicts chart timeframes.
   - **Model vs. market odds + Kelly sizing** (per Whop listing).

### 4.2 His Exact Operational Rules
1. **Never trade trapped between tight supply & demand zones:** Require either a clean **break through a zone with velocity** or a clean **rejection** with **room to the next zone**.
2. **Continuation rule ("Shark Tank" filter):** Never enter on the initial signal alone. Wait **10–20 seconds** (1–2 sub-minute candles) for actual follow-through. Skip 70–80% of windows.
3. **Order-flow confirmation & dead-volume floor:** Require dollar pressure to confirm the zone break; skip "dead/trash" low-volume windows (e.g., `<$30k` rolling 30s flow).
4. **Price cap & theta filter:** Skip chasing `>80¢` asks and avoid holding far-OTM bounces late in the window where any counter-candle destroys premium.
5. **One-and-done per 15-minute window:** After taking a green scalp, stop trading that window.
6. **Resting limit-sell exit ($0 maker fee):** Immediately post a resting limit sell `+8¢ to +15¢` above entry (e.g., 69¢ → 78¢, 62¢ → 73¢, 74¢ → 84¢).
7. **Sizing & risk warning:** He uses no stop-loss ("my entry is my stop loss") and occasionally scales in once on a fresh signal. While this produces high win-rate streaks (e.g., 16-1), documented streams also show **-$202** (`whFAISOafHQ`) and **-$77.92** (`1NmFbnp8amw`) losses versus typical **+$5 to +$13** wins. **Do NOT copy unhedged averaging down; enforce strict per-window risk caps and score unfilled limit exits at true $0/$1 settlement.**

---

## 5. Exact CLI Execution Plan & Pre-Declared Gates

### Task 1 — Build & Run `btc15/bucko_backtest.py` (With Unit Tests)
1. Inspect the exact schemas of `data/research.sqlite3` and `data/lead.sqlite3` (adapt the starter code in Section 6 to match exact column/table names and join official Kalshi settlement outcomes from `data/paper.sqlite3` or cached settlement records).
2. Roll causal Coinbase trade/tick data into **10s and 15s OHLCV bars** plus rolling **15s/30s/60s aggressive buy vs. sell dollar volume**.
3. Implement causal Bucko-style signals (`receipt_ts <= decision_ts`, zero look-ahead):
   - Supply/demand swing zones + touch counts + 3-candle FVGs + room-to-next-zone.
   - Chop gate (`btc15/regimes.py` + 60s range floor) and dead-volume floor.
   - 4-timeframe alignment (`15s, 1m, 3m, 15m`) + buy/sell dollar pressure confirmation.
   - 10–20s continuation gate (next 1–2 sub-minute bars must follow through).
4. Replay one-and-done per 15-minute contract (skip `ask > 80¢`, `spread > 5¢`, `<3m` remaining) with resting limit-sell exits at `+8¢, +10¢, +12¢, +15¢` across:
   - Kalshi Direct taker (`0.07`) + $0 maker limit exit
   - Polymarket US API (`0.0695` base and `0.02085` 70%-rebate promo) + $0 maker limit exit
   - Robinhood Gold (`btc15/fees.py`)
5. Score unfilled limit exits at **official settlement ($0 or $1)**—never Coinbase spot proxies.

### Task 2 — Two Quick Closure Checks in the Same Pass
1. **Legacy 270-trade ledger receipt audit (`data/paper.sqlite3`, `UNITS = 10000`):** Report contract-weighted avg entry price vs. payout rate, gross P&L before fees, total fees, net P&L, and split by `<80¢` vs. `>=80¢`.
2. **Final-minute `average_moments` check (`btc15/settlement_research.py`):** Replay second-by-second inside the final 90 seconds against **1-leg Kalshi Direct taker fees** (holding to settlement), verifying official Kalshi settlement labels and coverage count.

### Pre-Declared Stop / Go Gate (Before Touching `btc15/resale_ui.py`)
- Print a compact table per scenario: `trades`, `distinct_contracts`, `distinct_utc_days`, `win_rate`, `limit_fill_rate`, `avg_win`, `avg_loss`, `net_pnl`, `net_pnl_ex_largest_winner`, and `status` (`GO` / `INCONCLUSIVE` / `STOP`).
- **GO to Phase 2 (UI integration into `btc15/resale_ui.py`):** Only if net P&L beats abstention (`$0`) across multiple UTC days **and** remains positive excluding the single largest winner (or if the user explicitly opts to build the UI strictly as a free manual trading dashboard).
- **STOP and report numbers** before editing `btc15/resale_ui.py`.

---

## 6. Starter Code A — `bucko_backtest.py` (Verbatim)

Adapt column/table names after inspecting `data/research.sqlite3` and `data/lead.sqlite3`, and wire official settlement outcomes where available.

```python
"""Offline read-only backtest of Bucko-style 10s sub-minute scalping on 15minbtc data.

Run on a new git branch from C:\\Users\\prate\\Desktop\\15minbtc:
    git checkout -b research/bucko-backtest
    .\\.venv\\Scripts\\python.exe -B bucko_backtest.py

Strictly read-only on data/research.sqlite3 and data/lead.sqlite3.
Never modifies config.json, trial artifacts, or live collectors.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

PROTECTED_FILES = [
    "config.json",
    "artifacts/uncertainty_trial.json",
    "artifacts/uncertainty/model.json",
    "artifacts/index_queue/model.json",
]

CENT = Decimal("0.01")
BUDGET = Decimal("10.00")


def sha256_file(path: Path) -> str | None:
    if not path.exists():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def open_ro_sqlite(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def entry_fee(price: Decimal, qty: int, venue: str) -> Decimal:
    if qty <= 0 or not (Decimal("0") <= price <= Decimal("1")):
        return Decimal("0.00")
    if venue == "kalshi_direct":
        raw = Decimal("0.07") * price * (Decimal("1") - price) * Decimal(qty)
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
    # Resting limit sell is $0 maker fee on Kalshi direct & Polymarket US; Robinhood still charges.
    if is_maker_limit and venue in ("kalshi_direct", "polymarket_us_api_promo"):
        return Decimal("0.00")
    return entry_fee(price, qty, venue)


def size_contracts(ask: Decimal, venue: str, budget: Decimal = BUDGET) -> int:
    if ask <= Decimal("0") or ask >= Decimal("1"):
        return 0
    n = int(budget / ask)
    while n > 0 and (Decimal(n) * ask + entry_fee(ask, n, venue)) > budget:
        n -= 1
    return n


def build_10s_bars_from_research(conn: sqlite3.Connection) -> tuple[list[dict], dict]:
    """Read Coinbase trade/price ticks from data/research.sqlite3 and roll into 10s bars."""
    tables = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    ]
    meta = {"tables": tables, "bars": 0}
    if "samples" not in tables:
        return [], meta

    cols = [r[1] for r in conn.execute("PRAGMA table_info(samples)").fetchall()]
    meta["samples_columns"] = cols
    col_set = {c.lower() for c in cols}

    ts_col = "receipt_ts" if "receipt_ts" in col_set else ("ts" if "ts" in col_set else cols[0])
    rows = conn.execute(f"SELECT * FROM samples ORDER BY {ts_col} ASC").fetchall()

    buckets: dict[int, dict] = {}
    for row in rows:
        d = {k.lower(): row[k] for k in row.keys()}
        ts = d.get(ts_col) or d.get("event_ts") or d.get("timestamp")
        if ts is None:
            continue
        ts_f = float(ts)
        if ts_f > 1e12:
            ts_f /= 1000.0

        price = d.get("price") or d.get("mid") or d.get("last_price")
        buy_usd = float(d.get("buy_usd") or d.get("buy_volume_usd") or 0.0)
        sell_usd = float(d.get("sell_usd") or d.get("sell_volume_usd") or 0.0)

        payload_raw = d.get("payload") or d.get("data") or d.get("details")
        if isinstance(payload_raw, str) and payload_raw.startswith("{"):
            try:
                p = json.loads(payload_raw)
                if price is None:
                    price = p.get("price") or p.get("mid") or p.get("last") or p.get("brti")
                buy_usd += float(p.get("buy_usd") or p.get("buy_notional") or 0.0)
                sell_usd += float(p.get("sell_usd") or p.get("sell_notional") or 0.0)
            except json.JSONDecodeError:
                pass

        if price is None:
            continue
        px = float(price)
        if px <= 0:
            continue

        b_ts = int(ts_f // 10) * 10
        bar = buckets.get(b_ts)
        if bar is None:
            buckets[b_ts] = {
                "ts": b_ts,
                "open": px,
                "high": px,
                "low": px,
                "close": px,
                "buy_usd": buy_usd,
                "sell_usd": sell_usd,
            }
        else:
            bar["high"] = max(bar["high"], px)
            bar["low"] = min(bar["low"], px)
            bar["close"] = px
            bar["buy_usd"] += buy_usd
            bar["sell_usd"] += sell_usd

    bars = [buckets[k] for k in sorted(buckets)]
    meta["bars"] = len(bars)
    return bars, meta


def detect_bucko_signals(bars: list[dict]) -> list[dict]:
    """Generate causal Bucko-style 10s zone-break + continuation + flow + chop-gate signals."""
    signals: list[dict] = []
    if len(bars) < 100:
        return signals

    supply_zones: list[dict] = []
    demand_zones: list[dict] = []

    for i in range(90, len(bars) - 2):
        b = bars[i]

        p = bars[i - 2]
        if p["high"] > bars[i - 3]["high"] and p["high"] > bars[i - 1]["high"]:
            supply_zones.append({"level": p["high"], "touches": 0, "ts": p["ts"]})
            supply_zones = supply_zones[-6:]
        if p["low"] < bars[i - 3]["low"] and p["low"] < bars[i - 1]["low"]:
            demand_zones.append({"level": p["low"], "touches": 0, "ts": p["ts"]})
            demand_zones = demand_zones[-6:]

        for z in supply_zones:
            if abs(b["high"] - z["level"]) <= 5.0:
                z["touches"] += 1
        for z in demand_zones:
            if abs(b["low"] - z["level"]) <= 5.0:
                z["touches"] += 1

        recent_6 = bars[i - 5 : i + 1]
        range_60s = max(x["high"] for x in recent_6) - min(x["low"] for x in recent_6)
        if range_60s < 25.0:
            continue

        recent_3 = bars[i - 2 : i + 1]
        buy_30s = sum(x["buy_usd"] for x in recent_3)
        sell_30s = sum(x["sell_usd"] for x in recent_3)
        tot_30s = buy_30s + sell_30s
        has_flow = tot_30s > 0
        if has_flow and tot_30s < 30000.0:
            continue

        dir_30s = 1 if b["close"] > bars[i - 3]["close"] else -1
        dir_1m = 1 if b["close"] > bars[i - 6]["close"] else -1
        dir_3m = 1 if b["close"] > bars[i - 18]["close"] else -1
        dir_15m = 1 if b["close"] > bars[i - 90]["close"] else -1
        mtf_sum = dir_30s + dir_1m + dir_3m + dir_15m

        nxt = bars[i + 1]
        broke_supply = any(bars[i - 1]["close"] <= z["level"] < b["close"] for z in supply_zones)
        broke_demand = any(bars[i - 1]["close"] >= z["level"] > b["close"] for z in demand_zones)

        if broke_supply and mtf_sum >= 2 and (not has_flow or buy_30s > 1.5 * sell_30s):
            if nxt["close"] > b["close"]:
                signals.append({"ts": nxt["ts"], "side": "YES", "mtf": mtf_sum, "range_60s": range_60s})
        elif broke_demand and mtf_sum <= -2 and (not has_flow or sell_30s > 1.5 * buy_30s):
            if nxt["close"] < b["close"]:
                signals.append({"ts": nxt["ts"], "side": "NO", "mtf": mtf_sum, "range_60s": range_60s})

    return signals


def load_quotes_by_ticker(conn: sqlite3.Connection) -> tuple[dict[str, list[dict]], dict]:
    tables = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    ]
    meta = {"tables": tables, "tickers": 0, "quotes": 0}
    if "quotes" not in tables:
        return {}, meta

    cols = [r[1] for r in conn.execute("PRAGMA table_info(quotes)").fetchall()]
    meta["quotes_columns"] = cols
    col_set = {c.lower() for c in cols}
    ts_col = "receipt_ts" if "receipt_ts" in col_set else ("ts" if "ts" in col_set else cols[0])

    rows = conn.execute(f"SELECT * FROM quotes ORDER BY {ts_col} ASC").fetchall()
    by_ticker: dict[str, list[dict]] = defaultdict(list)

    for row in rows:
        d = {k.lower(): row[k] for k in row.keys()}
        ticker = d.get("ticker") or d.get("market") or d.get("market_ticker")
        ts = d.get(ts_col) or d.get("quote_ts")
        if not ticker or ts is None:
            continue
        ts_f = float(ts)
        if ts_f > 1e12:
            ts_f /= 1000.0

        def norm(v):
            if v is None:
                return None
            x = float(v)
            return x / 100.0 if x > 1.0 else x

        by_ticker[ticker].append(
            {
                "ts": ts_f,
                "yes_bid": norm(d.get("yes_bid")),
                "yes_ask": norm(d.get("yes_ask")),
                "no_bid": norm(d.get("no_bid")),
                "no_ask": norm(d.get("no_ask")),
            }
        )

    meta["tickers"] = len(by_ticker)
    meta["quotes"] = sum(len(v) for v in by_ticker.values())
    return by_ticker, meta


def replay_limit_scalp(
    signals: list[dict],
    quotes_by_ticker: dict[str, list[dict]],
    tp_cents: int,
    venue: str,
    max_entry_ask: float = 0.80,
    entry_delay_s: float = 5.0,
) -> dict:
    """Replay one-and-done resting limit-sell scalp per contract; unfilled exits settle at last quote."""
    tp = Decimal(tp_cents) / Decimal("100")
    trades: list[dict] = []
    sig_ts = [s["ts"] for s in signals]

    for ticker, qlist in quotes_by_ticker.items():
        if len(qlist) < 5:
            continue
        t_start, t_end = qlist[0]["ts"], qlist[-1]["ts"]
        q_ts = [q["ts"] for q in qlist]

        idx = bisect_right(sig_ts, t_start)
        while idx < len(signals) and signals[idx]["ts"] <= t_end - 180:
            sig = signals[idx]
            idx += 1
            t_entry = sig["ts"] + entry_delay_s
            qi = bisect_right(q_ts, t_entry)
            if qi >= len(qlist) or (qlist[qi]["ts"] - t_entry) > 10.0:
                continue

            entry_q = qlist[qi]
            side = sig["side"]
            ask_f = entry_q["yes_ask"] if side == "YES" else entry_q["no_ask"]
            bid_f = entry_q["yes_bid"] if side == "YES" else entry_q["no_bid"]
            if ask_f is None or bid_f is None or ask_f > max_entry_ask or (ask_f - bid_f) > 0.05:
                continue

            ask = Decimal(str(round(ask_f, 2)))
            qty = size_contracts(ask, venue)
            if qty <= 0:
                continue

            target_sell = min(Decimal("0.99"), ask + tp)
            cost = Decimal(qty) * ask + entry_fee(ask, qty, venue)

            filled_limit = False
            exit_px = Decimal("0.00")
            for fq in qlist[qi + 1 :]:
                fb = fq["yes_bid"] if side == "YES" else fq["no_bid"]
                if fb is not None and Decimal(str(round(fb, 2))) >= target_sell:
                    filled_limit = True
                    exit_px = target_sell
                    break

            if filled_limit:
                proceeds = Decimal(qty) * exit_px - exit_fee(exit_px, qty, venue, is_maker_limit=True)
            else:
                last_b = qlist[-1]["yes_bid"] if side == "YES" else qlist[-1]["no_bid"]
                if last_b is not None and last_b >= 0.90:
                    proceeds = Decimal(qty) * Decimal("1.00")
                else:
                    proceeds = Decimal("0.00")

            net = proceeds - cost
            trades.append(
                {
                    "ticker": ticker,
                    "side": side,
                    "ask": float(ask),
                    "qty": qty,
                    "filled_limit": filled_limit,
                    "net": float(round(net, 4)),
                }
            )
            break

    if not trades:
        return {"venue": venue, "tp_cents": tp_cents, "trades": 0, "net_pnl": 0.0}

    nets = [t["net"] for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    max_win = max(nets)
    total_net = sum(nets)
    return {
        "venue": venue,
        "tp_cents": tp_cents,
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades), 4),
        "limit_fill_rate": round(sum(1 for t in trades if t["filled_limit"]) / len(trades), 4),
        "avg_win": round(sum(wins) / len(wins), 4) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else 0.0,
        "net_pnl": round(total_net, 4),
        "net_pnl_ex_largest_winner": round(total_net - max_win, 4),
        "largest_winner": round(max_win, 4),
    }


def main() -> int:
    root = Path.cwd()
    before = {rel: sha256_file(root / rel) for rel in PROTECTED_FILES}

    r_conn = open_ro_sqlite(root / "data" / "research.sqlite3")
    l_conn = open_ro_sqlite(root / "data" / "lead.sqlite3")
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
        bars, r_meta = build_10s_bars_from_research(r_conn)
        signals = detect_bucko_signals(bars)
        quotes, l_meta = load_quotes_by_ticker(l_conn)
    finally:
        r_conn.close()
        l_conn.close()

    results = []
    for venue in ("kalshi_direct", "polymarket_us_api_promo", "robinhood_gold"):
        for tp_cents in (8, 10, 12, 15):
            results.append(replay_limit_scalp(signals, quotes, tp_cents=tp_cents, venue=venue))

    after = {rel: sha256_file(root / rel) for rel in PROTECTED_FILES}
    if before != after:
        print("ERROR: Protected file hash changed!", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "research_meta": r_meta,
                "lead_meta": l_meta,
                "signals_generated": len(signals),
                "backtest_grid": results,
                "protected_files_unchanged": True,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

---

## 7. Starter Code B — Legacy 270-Trade Ledger Receipt Audit Helper (Verbatim)

Use this helper (from `btc15_closure_and_weather_scan.py`) for Task 2.1 on `data/paper.sqlite3` (`UNITS = 10000`):

```python
def audit_legacy_ledger(root: Path) -> dict:
    """Receipt-level decomposition of the legacy settled ledger in data/paper.sqlite3."""
    db_path = root / "data" / "paper.sqlite3"
    conn = open_ro_sqlite(db_path)
    if conn is None:
        return {"status": "missing_db", "path": str(db_path)}

    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        candidate_tables = [
            t for t in tables if any(k in t.lower() for k in ("trade", "position", "ledger", "order"))
        ]
        report = {"status": "ok", "tables_found": tables, "candidate_tables": candidate_tables}

        for tbl in candidate_tables:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            col_set = {c.lower() for c in cols}
            if not ({"status", "outcome", "settled", "pnl", "profit", "pnl_units"} & col_set):
                continue
            rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
            if not rows:
                continue

            scale = Decimal("10000") if any("unit" in c.lower() for c in cols) else Decimal("1")
            total_contracts = 0
            total_entry_cost = Decimal("0")
            total_gross_payout = Decimal("0")
            total_fees = Decimal("0")
            total_net = Decimal("0")
            wins = 0
            losses = 0
            high_price_net = Decimal("0")
            low_price_net = Decimal("0")

            for row in rows:
                d = {k.lower(): row[k] for k in row.keys()}
                qty = int(d.get("quantity") or d.get("contracts") or d.get("qty") or 0)
                if qty <= 0:
                    continue
                price_raw = d.get("entry_price") or d.get("ask") or d.get("price")
                if price_raw is None:
                    continue
                p = Decimal(str(price_raw))
                if p > Decimal("1"):
                    p = p / Decimal("100")

                won = None
                if "won" in d and d["won"] is not None:
                    won = bool(d["won"])
                elif "pnl_units" in d and d["pnl_units"] is not None:
                    won = Decimal(str(d["pnl_units"])) > 0
                elif "pnl" in d and d["pnl"] is not None:
                    won = Decimal(str(d["pnl"])) > 0
                if won is None:
                    continue

                fee_raw = d.get("fee_units") or d.get("fees_units") or d.get("fee") or d.get("fees") or 0
                fee = Decimal(str(fee_raw)) / (scale if "unit" in str(cols).lower() else Decimal("1"))
                gross_cost = p * Decimal(qty)
                payout = Decimal(qty) if won else Decimal("0")
                net = payout - gross_cost - fee

                total_contracts += qty
                total_entry_cost += gross_cost
                total_gross_payout += payout
                total_fees += fee
                total_net += net
                if won:
                    wins += 1
                else:
                    losses += 1
                if p >= Decimal("0.80"):
                    high_price_net += net
                else:
                    low_price_net += net

            if wins + losses > 0:
                avg_contract_price = (
                    (total_entry_cost / Decimal(total_contracts))
                    if total_contracts
                    else Decimal("0")
                )
                contract_win_rate = (
                    (total_gross_payout / Decimal(total_contracts))
                    if total_contracts
                    else Decimal("0")
                )
                report[tbl] = {
                    "trades": wins + losses,
                    "wins": wins,
                    "losses": losses,
                    "trade_win_rate": round(wins / (wins + losses), 4),
                    "total_contracts": total_contracts,
                    "contract_weighted_avg_entry_price": float(round(avg_contract_price, 4)),
                    "contract_weighted_payout_rate": float(round(contract_win_rate, 4)),
                    "gross_pnl_before_fees": float(round(total_gross_payout - total_entry_cost, 4)),
                    "total_fees": float(round(total_fees, 4)),
                    "net_pnl": float(round(total_net, 4)),
                    "net_pnl_entry_ge_80c": float(round(high_price_net, 4)),
                    "net_pnl_entry_lt_80c": float(round(low_price_net, 4)),
                }
        return report
    finally:
        conn.close()
```

---

## 8. Verified External Sources

- [Kalshi Fee Schedule (PDF, effective July 7, 2026)](https://kalshi.com/docs/kalshi-fee-schedule.pdf)
- [Robinhood Derivatives Fee Schedule (PDF, effective June 1, 2026)](https://cdn.robinhood.com/assets/robinhood/legal/RHD_Fee_Schedule.pdf)
- [Polymarket US Fee Schedule (70% API Taker Rebate through Dec 31, 2026)](https://docs.polymarket.us/fees)
- [OpenMarket: Synchronized Polymarket-Binance Dataset (arXiv:2607.26245)](https://arxiv.org/abs/2607.26245)
- [Bot for Kalshi — 6,298-Window KXBTC15M Study](https://www.botforkalshi.com/blog/kalshi-15-minute-bitcoin-markets)
- [Prydae/kalshi-btc-audit — Settlement Label & Live Execution Audit](https://github.com/Prydae/kalshi-btc-audit)
- [Bucko AI Video Course Hub](https://www.bucko.ai/videos) and [Whop: Bucko Oracle Insights](https://whop.com/bucko/bucko-oracle-dashboard/)
- [PR&R On-Chain Wallet Audits: Bonereaper](https://www.polyresearchrobotics.com/reports/bonereaper), [FlippingSharks](https://www.polyresearchrobotics.com/reports/flippingsharks), [Sharky6999](https://www.polyresearchrobotics.com/reports/sharky6999), [RN1](https://www.polyresearchrobotics.com/reports/rn1)
