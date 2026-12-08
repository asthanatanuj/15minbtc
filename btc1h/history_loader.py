"""Causal historical data loader for 1-hour BTC (`KXBTCD`) + derivatives + equities.

Writes ONLY to data/btc1h/kxbtcd_history.sqlite3. Reads local history/bitstamp/
bitfinex/external_multi/research databases strictly read-only (?mode=ro).
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
import csv
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import sqlite3
import time
import urllib.parse
import zipfile

import numpy as np
import requests

from . import DATA_DIR, ROOT

DB_PATH = DATA_DIR / "kxbtcd_history.sqlite3"
YAHOO_SYMBOLS = ("IBIT", "QQQ", "SPY", "MSTR", "COIN", "TLT", "DX-Y.NYB")
DEFAULT_LOOKBACK_DAYS = 75


def open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS kxbtcd_markets (
            ticker TEXT PRIMARY KEY,
            event_ticker TEXT NOT NULL,
            close_time INTEGER NOT NULL,
            strike REAL NOT NULL,
            actual_yes INTEGER NOT NULL,
            open_spot REAL,
            strike_rank INTEGER,
            volume REAL,
            open_interest REAL
        );
        CREATE INDEX IF NOT EXISTS idx_kx_close ON kxbtcd_markets(close_time);

        CREATE TABLE IF NOT EXISTS kxbtcd_candlesticks (
            ticker TEXT NOT NULL,
            end_ts INTEGER NOT NULL,
            yes_bid REAL,
            yes_ask REAL,
            yes_low REAL,
            yes_high REAL,
            price_close REAL,
            volume REAL,
            open_interest REAL,
            PRIMARY KEY (ticker, end_ts)
        );
        CREATE INDEX IF NOT EXISTS idx_kxc_ts ON kxbtcd_candlesticks(end_ts);

        CREATE TABLE IF NOT EXISTS deribit_dvol (
            bar_start INTEGER PRIMARY KEY,
            available_at INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS deribit_funding (
            timestamp INTEGER PRIMARY KEY,
            interest_1h REAL NOT NULL,
            interest_8h REAL,
            index_price REAL
        );

        CREATE TABLE IF NOT EXISTS okx_candles (
            bar_size TEXT NOT NULL,
            bar_start INTEGER NOT NULL,
            available_at INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            vol_usd REAL,
            PRIMARY KEY (bar_size, bar_start)
        );

        CREATE TABLE IF NOT EXISTS okx_funding (
            funding_time INTEGER PRIMARY KEY,
            funding_rate REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS okx_rubik (
            bar_start INTEGER PRIMARY KEY,
            available_at INTEGER NOT NULL,
            oi_usd REAL,
            vol_usd REAL,
            ls_ratio REAL,
            taker_buy_usd REAL,
            taker_sell_usd REAL
        );

        CREATE TABLE IF NOT EXISTS binance_metrics (
            create_time INTEGER PRIMARY KEY,
            open_interest REAL,
            top_ls_ratio REAL,
            taker_ls_vol_ratio REAL
        );

        CREATE TABLE IF NOT EXISTS equity_bars (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            bar_start INTEGER NOT NULL,
            available_at INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL,
            PRIMARY KEY (symbol, interval, bar_start)
        );
        CREATE INDEX IF NOT EXISTS idx_eq_lookup ON equity_bars(symbol, interval, available_at);
        """
    )
    return con


def _load_coinbase_1m_closes(min_ts: int, max_ts: int) -> dict[int, float]:
    hdb = ROOT / "data" / "history.sqlite3"
    if not hdb.exists():
        return {}
    con = open_ro(hdb)
    rows = con.execute(
        "SELECT time, close FROM candles WHERE time >= ? AND time <= ? ORDER BY time",
        (min_ts - 3600, max_ts + 300),
    ).fetchall()
    con.close()
    return {int(r[0]): float(r[1]) for r in rows}


def fetch_kxbtcd_markets(con: sqlite3.Connection, session: requests.Session, lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> int:
    now = int(time.time())
    existing_max = con.execute("SELECT MAX(close_time) FROM kxbtcd_markets").fetchone()[0]
    if existing_max and existing_max > now - 7200:
        min_ts = int(existing_max) - 3600
    else:
        min_ts = now - lookback_days * 86400
    max_ts = now

    spot_map = _load_coinbase_1m_closes(min_ts - 7200, max_ts)
    if not spot_map:
        raise RuntimeError("Missing Coinbase 1m candles in data/history.sqlite3")

    # Fetch in 7-day windows so pagination stays fast and resilient
    all_raw = []
    step = 7 * 86400
    for w_start in range(min_ts, max_ts, step):
        w_end = min(w_start + step, max_ts)
        cursor = None
        while True:
            params = {
                "series_ticker": "KXBTCD",
                "status": "settled",
                "min_close_ts": w_start,
                "max_close_ts": w_end,
                "limit": 1000,
            }
            if cursor:
                params["cursor"] = cursor
            for attempt in range(4):
                try:
                    resp = session.get("https://api.elections.kalshi.com/trade-api/v2/markets", params=params, timeout=15)
                    if resp.status_code == 429:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    break
                except Exception:
                    if attempt == 3:
                        raise
                    time.sleep(0.5 * (attempt + 1))
            batch = data.get("markets", [])
            all_raw.extend(batch)
            cursor = data.get("cursor")
            if not cursor or not batch:
                break
            time.sleep(0.05)

    by_event: dict[str, list[dict]] = {}
    for m in all_raw:
        ev = m.get("event_ticker")
        st = m.get("floor_strike")
        ct_str = m.get("close_time")
        res = m.get("result")
        if not ev or st is None or not ct_str or res not in ("yes", "no"):
            continue
        ct = int(datetime.fromisoformat(ct_str.replace("Z", "+00:00")).timestamp())
        by_event.setdefault(ev, []).append(
            {
                "ticker": m["ticker"],
                "event_ticker": ev,
                "close_time": ct,
                "strike": float(st),
                "actual_yes": 1 if res == "yes" else 0,
                "volume": float(m.get("volume_fp") or 0.0),
                "open_interest": float(m.get("open_interest_fp") or 0.0),
            }
        )

    inserted = 0
    with con:
        for ev, rows in sorted(by_event.items(), key=lambda kv: kv[1][0]["close_time"]):
            ct = rows[0]["close_time"]
            open_ts = ct - 3600
            spot = spot_map.get(open_ts - 60) or spot_map.get(open_ts)
            if spot is None:
                continue
            rows_sorted = sorted(rows, key=lambda r: abs(r["strike"] - spot))
            # Keep ATM + up to +-3 nearest strikes (7 strikes/hour around open spot)
            for rank_idx, r in enumerate(rows_sorted[:7]):
                # Signed strike distance rank: approximate steps from ATM
                signed_rank = int(round((r["strike"] - rows_sorted[0]["strike"]) / 100.0))
                con.execute(
                    """
                    INSERT OR REPLACE INTO kxbtcd_markets
                    (ticker, event_ticker, close_time, strike, actual_yes, open_spot, strike_rank, volume, open_interest)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["ticker"],
                        r["event_ticker"],
                        r["close_time"],
                        r["strike"],
                        r["actual_yes"],
                        spot,
                        signed_rank if rank_idx > 0 else 0,
                        r["volume"],
                        r["open_interest"],
                    ),
                )
                inserted += 1
    return inserted


def fetch_kxbtcd_candlesticks(con: sqlite3.Connection, session: requests.Session, max_rank_abs: int = 2) -> int:
    """Batch-fetch 1-minute candlesticks for near-ATM KXBTCD contracts missing bars."""
    pending = con.execute(
        """
        SELECT m.ticker, m.close_time
        FROM kxbtcd_markets m
        LEFT JOIN (SELECT ticker, COUNT(*) AS cnt FROM kxbtcd_candlesticks GROUP BY ticker) c
          ON m.ticker = c.ticker
        WHERE ABS(m.strike_rank) <= ? AND (c.cnt IS NULL OR c.cnt = 0)
        ORDER BY m.close_time ASC
        """,
        (max_rank_abs,),
    ).fetchall()
    if not pending:
        return 0

    # Group so n_tickers * total_minutes stays strictly below Kalshi's 10,000 candlestick limit
    batches = []
    cur_batch: list[tuple[str, int]] = []
    for row in pending:
        tk, ct = row[0], int(row[1])
        if cur_batch:
            span_mins = (ct - cur_batch[0][1] + 3720) // 60 + 2
            est_candles = (len(cur_batch) + 1) * span_mins
            if len(cur_batch) >= 35 or est_candles > 8500 or ct - cur_batch[0][1] > 4 * 3600:
                batches.append(cur_batch)
                cur_batch = []
        cur_batch.append((tk, ct))
    if cur_batch:
        batches.append(cur_batch)

    print(f"  [KXBTCD candlesticks] {len(pending)} tickers -> {len(batches)} safe batches", flush=True)
    total_bars = 0
    for bi, batch in enumerate(batches):
        tickers_str = ",".join(tk for tk, _ in batch)
        start_ts = min(ct for _, ct in batch) - 3660
        end_ts = max(ct for _, ct in batch)
        params = {
            "market_tickers": tickers_str,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "period_interval": 1,
        }
        payload = None
        for attempt in range(4):
            try:
                resp = session.get("https://api.elections.kalshi.com/trade-api/v2/markets/candlesticks", params=params, timeout=15)
                if resp.status_code == 429:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                if resp.status_code == 400:
                    break
                resp.raise_for_status()
                payload = resp.json()
                break
            except Exception:
                time.sleep(0.4 * (attempt + 1))
        if not payload:
            continue

        to_insert = []
        for m in payload.get("markets", []):
            tk = m.get("market_ticker")
            for c in m.get("candlesticks", []):
                ets = c.get("end_period_ts")
                if not ets:
                    continue
                yb = c.get("yes_bid", {}).get("close_dollars")
                ya = c.get("yes_ask", {}).get("close_dollars")
                yl = c.get("yes_bid", {}).get("low_dollars")
                yh = c.get("yes_ask", {}).get("high_dollars")
                pc = c.get("price", {}).get("close_dollars")
                vol = c.get("volume_fp")
                oi = c.get("open_interest_fp")
                to_insert.append(
                    (
                        tk,
                        int(ets),
                        float(yb) if yb is not None else None,
                        float(ya) if ya is not None else None,
                        float(yl) if yl is not None else None,
                        float(yh) if yh is not None else None,
                        float(pc) if pc is not None else None,
                        float(vol) if vol is not None else None,
                        float(oi) if oi is not None else None,
                    )
                )
        if to_insert:
            with con:
                con.executemany(
                    """
                    INSERT OR IGNORE INTO kxbtcd_candlesticks
                    (ticker, end_ts, yes_bid, yes_ask, yes_low, yes_high, price_close, volume, open_interest)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    to_insert,
                )
            total_bars += len(to_insert)
        if (bi + 1) % 25 == 0 or bi == len(batches) - 1:
            print(f"  [KXBTCD candlesticks] batch {bi + 1}/{len(batches)} -> {total_bars} bars cached", flush=True)
        time.sleep(0.05)
    return total_bars


def fetch_deribit_history(con: sqlite3.Connection, session: requests.Session, lookback_days: int = 95) -> tuple[int, int]:
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - lookback_days * 86400 * 1000

    # 1. DVOL hourly in 35-day chunks (1000-pt limit per request -> ~41 days max)
    dvol_rows = []
    chunk_ms = 35 * 86400 * 1000
    for c_start in range(start_ms, now_ms, chunk_ms):
        c_end = min(c_start + chunk_ms, now_ms)
        resp = session.get(
            "https://www.deribit.com/api/v2/public/get_volatility_index_data",
            params={"currency": "BTC", "resolution": "3600", "start_timestamp": c_start, "end_timestamp": c_end},
            timeout=12,
        )
        resp.raise_for_status()
        for row in resp.json().get("result", {}).get("data", []):
            bs = int(row[0] // 1000)
            # Only closed hourly bars (available_at = bs + 3600)
            if bs + 3600 <= int(time.time()):
                dvol_rows.append((bs, bs + 3600, float(row[1]), float(row[2]), float(row[3]), float(row[4])))
        time.sleep(0.08)
    with con:
        con.executemany(
            "INSERT OR IGNORE INTO deribit_dvol (bar_start, available_at, open, high, low, close) VALUES (?, ?, ?, ?, ?, ?)",
            dvol_rows,
        )

    # 2. Funding: reuse local cache first, then top up recent days from Deribit API
    fund_rows = []
    cached_f = ROOT / "data/external_multi/raw/deribit_funding.json"
    if cached_f.exists():
        for rec in json.loads(cached_f.read_text(encoding="utf-8")):
            ts = int(rec["timestamp"] // 1000)
            fund_rows.append((ts, float(rec["interest_1h"]), float(rec.get("interest_8h") or 0.0), float(rec.get("index_price") or 0.0)))
    max_cached_ms = max((r[0] for r in fund_rows), default=int(start_ms // 1000)) * 1000
    step_ms = 28 * 86400 * 1000
    for f_start in range(max(max_cached_ms - 3600 * 1000, start_ms), now_ms, step_ms):
        f_end = min(f_start + step_ms, now_ms)
        resp = session.get(
            "https://www.deribit.com/api/v2/public/get_funding_rate_history",
            params={"instrument_name": "BTC-PERPETUAL", "start_timestamp": f_start, "end_timestamp": f_end},
            timeout=12,
        )
        resp.raise_for_status()
        for rec in resp.json().get("result", []):
            ts = int(rec["timestamp"] // 1000)
            fund_rows.append((ts, float(rec["interest_1h"]), float(rec.get("interest_8h") or 0.0), float(rec.get("index_price") or 0.0)))
        time.sleep(0.08)
    with con:
        con.executemany(
            "INSERT OR IGNORE INTO deribit_funding (timestamp, interest_1h, interest_8h, index_price) VALUES (?, ?, ?, ?)",
            fund_rows,
        )
    return len(dvol_rows), len(fund_rows)


def fetch_okx_and_binance_history(con: sqlite3.Connection, session: requests.Session, lookback_days: int = 85) -> dict:
    # 1. Load cached Binance Futures 5m metrics (OI, top L/S, taker ratio) already in data/external_multi
    m_dir = ROOT / "data/external_multi/raw/binance_um/metrics"
    bm_rows = []
    if m_dir.exists():
        for zp in sorted(m_dir.glob("*.zip")):
            try:
                with zipfile.ZipFile(zp) as zf:
                    for name in zf.namelist():
                        if not name.endswith(".csv"):
                            continue
                        reader = csv.DictReader(io.StringIO(zf.read(name).decode("utf-8", errors="ignore")))
                        for row in reader:
                            t_str = row.get("create_time")
                            if not t_str:
                                continue
                            ts = int(datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
                            oi = float(row.get("sum_open_interest") or "nan")
                            ls = float(row.get("count_toptrader_long_short_ratio") or "nan")
                            tk = float(row.get("sum_taker_long_short_vol_ratio") or "nan")
                            if math.isfinite(oi):
                                bm_rows.append((ts, oi, ls if math.isfinite(ls) else None, tk if math.isfinite(tk) else None))
            except Exception:
                continue
    if bm_rows:
        with con:
            con.executemany(
                "INSERT OR IGNORE INTO binance_metrics (create_time, open_interest, top_ls_ratio, taker_ls_vol_ratio) VALUES (?, ?, ?, ?)",
                bm_rows,
            )

    # 2. Fetch OKX SWAP 1H & 5m candles + funding history + rubik OI/LS/taker
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - lookback_days * 86400 * 1000
    okx_counts = {}
    for bar_label, bar_sec, max_pages in [("1H", 3600, 30), ("5m", 300, 120)]:
        existing_max = con.execute("SELECT MAX(bar_start) FROM okx_candles WHERE bar_size=?", (bar_label,)).fetchone()[0]
        stop_ms = max(cutoff_ms, (int(existing_max) - 3600) * 1000) if existing_max else cutoff_ms
        after = ""
        rows = []
        for _ in range(max_pages):
            params = {"instId": "BTC-USDT-SWAP", "bar": bar_label, "limit": "100"}
            if after:
                params["after"] = after
            resp = session.get("https://www.okx.com/api/v5/market/history-candles", params=params, timeout=10)
            resp.raise_for_status()
            data = resp.json().get("data", [])
            if not data:
                break
            oldest_ms = None
            for r in data:
                ts_ms = int(r[0])
                oldest_ms = ts_ms if oldest_ms is None else min(oldest_ms, ts_ms)
                if len(r) >= 9 and str(r[8]) != "1":
                    continue
                bs = ts_ms // 1000
                rows.append((bar_label, bs, bs + bar_sec, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[7]) if len(r) > 7 else 0.0))
            if oldest_ms is None or oldest_ms <= stop_ms:
                break
            after = str(oldest_ms)
            time.sleep(0.06)
        with con:
            con.executemany(
                "INSERT OR IGNORE INTO okx_candles (bar_size, bar_start, available_at, open, high, low, close, vol_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        okx_counts[bar_label] = len(rows)

    # Funding rate history (up to 3 pages of 100 8h records ~ 100 days)
    f_after = ""
    f_rows = []
    for _ in range(4):
        params = {"instId": "BTC-USDT-SWAP", "limit": "100"}
        if f_after:
            params["after"] = f_after
        resp = session.get("https://www.okx.com/api/v5/public/funding-rate-history", params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if not data:
            break
        for d in data:
            ft = int(d["fundingTime"]) // 1000
            f_rows.append((ft, float(d["fundingRate"])))
        f_after = str(min(int(d["fundingTime"]) for d in data))
        time.sleep(0.06)
    with con:
        con.executemany("INSERT OR IGNORE INTO okx_funding (funding_time, funding_rate) VALUES (?, ?)", f_rows)

    # OKX Rubik 1H & 5m stats (last ~100-1440 points depending on endpoint)
    rubik_map: dict[int, list] = {}
    for ep, idx_start, period in [
        ("https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=1H", 0, 3600),
        ("https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy=BTC&period=1H", 2, 3600),
        ("https://www.okx.com/api/v5/rubik/stat/taker-volume?ccy=BTC&instType=CONTRACTS&period=1H", 3, 3600),
    ]:
        try:
            resp = session.get(ep, timeout=10)
            resp.raise_for_status()
            for r in resp.json().get("data", []):
                bs = int(r[0]) // 1000
                rec = rubik_map.setdefault(bs, [None, None, None, None, None])
                if idx_start == 0:
                    rec[0], rec[1] = float(r[1]), float(r[2])
                elif idx_start == 2:
                    rec[2] = float(r[1])
                else:
                    rec[3], rec[4] = float(r[1]), float(r[2])
        except Exception:
            continue
    if rubik_map:
        with con:
            con.executemany(
                "INSERT OR REPLACE INTO okx_rubik (bar_start, available_at, oi_usd, vol_usd, ls_ratio, taker_buy_usd, taker_sell_usd) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(bs, bs + 3600, v[0], v[1], v[2], v[3], v[4]) for bs, v in rubik_map.items()],
            )

    return {"binance_metrics": len(bm_rows), "okx_candles": okx_counts, "okx_funding": len(f_rows), "okx_rubik": len(rubik_map)}


def fetch_yahoo_equities(con: sqlite3.Connection, session: requests.Session) -> dict[str, int]:
    """Fetch 60d of 5m + 90d of 1h equity/ETF/DXY bars with strict bar_close available_at."""
    counts = {}
    now = int(time.time())
    for sym in YAHOO_SYMBOLS:
        sym_cnt = 0
        for interval, rng, bar_sec in [("5m", "60d", 300), ("1h", "90d", 3600)]:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
            resp = session.get(url, params={"interval": interval, "range": rng}, timeout=12)
            resp.raise_for_status()
            res = resp.json()["chart"]["result"][0]
            ts_list = res.get("timestamp", [])
            q = res.get("indicators", {}).get("quote", [{}])[0]
            o_l, h_l, l_l, c_l, v_l = q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])
            rows = []
            for t, o, h, l, c, v in zip(ts_list, o_l, h_l, l_l, c_l, v_l):
                if t is None or o is None or h is None or l is None or c is None:
                    continue
                bs = int(t)
                if bs + bar_sec > now:
                    continue
                if min(o, h, l, c) <= 0:
                    continue
                rows.append((sym, interval, bs, bs + bar_sec, float(o), float(h), float(l), float(c), float(v or 0.0)))
            if rows:
                with con:
                    con.executemany(
                        """
                        INSERT OR IGNORE INTO equity_bars
                        (symbol, interval, bar_start, available_at, open, high, low, close, volume)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                sym_cnt += len(rows)
            time.sleep(0.1)
        counts[sym] = sym_cnt
    return counts


def build_all_history(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> dict:
    con = init_db(DB_PATH)
    session = requests.Session()
    session.headers.update({"User-Agent": "BTC1H-research/1.0"})
    try:
        print("1/4 Fetching Kalshi settled KXBTCD hourly markets...", flush=True)
        n_mkts = fetch_kxbtcd_markets(con, session, lookback_days=lookback_days)
        print(f"  Cached/updated {n_mkts} KXBTCD strike rows.", flush=True)

        print("2/4 Fetching Kalshi KXBTCD 1-minute candlesticks (rank <= 2)...", flush=True)
        n_bars = fetch_kxbtcd_candlesticks(con, session, max_rank_abs=2)

        print("3/4 Fetching Deribit DVOL & funding + OKX & Binance derivatives...", flush=True)
        dvol_n, fund_n = fetch_deribit_history(con, session, lookback_days=95)
        deriv_stats = fetch_okx_and_binance_history(con, session, lookback_days=85)

        print("4/4 Fetching Equities/ETF/DXY historical bars (Yahoo 5m 60d + 1h 90d)...", flush=True)
        eq_stats = fetch_yahoo_equities(con, session)

        summary = {
            "db_path": str(DB_PATH),
            "kxbtcd_markets": con.execute("SELECT COUNT(*), COUNT(DISTINCT close_time), MIN(close_time), MAX(close_time) FROM kxbtcd_markets").fetchone()[:],
            "kxbtcd_candlesticks": con.execute("SELECT COUNT(*) FROM kxbtcd_candlesticks").fetchone()[0],
            "deribit_dvol": dvol_n,
            "deribit_funding": fund_n,
            "derivatives": deriv_stats,
            "equities": eq_stats,
            "new_bars_inserted": n_bars,
        }
        print(json.dumps(summary, indent=2, default=list), flush=True)
        return summary
    finally:
        session.close()
        con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=DEFAULT_LOOKBACK_DAYS)
    args = parser.parse_args()
    build_all_history(lookback_days=args.days)


if __name__ == "__main__":
    main()
