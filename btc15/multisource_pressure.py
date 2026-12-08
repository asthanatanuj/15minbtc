"""Multi-source historical L2, trade, derivatives, and Kalshi contract research pipeline.

Zero Tardis requests. Strictly isolated from `data/research.sqlite3` live writes,
protected model configs, and existing runs (`20261204-pressure-v1`, `20261204-tardis-v1`).

Usage:
    python -B -u -m btc15.multisource_pressure download
    python -B -u -m btc15.multisource_pressure features
    python -B -u -m btc15.multisource_pressure train
"""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right, insort
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tarfile
import time
import zipfile

import joblib
import numpy as np
import requests

from .terminal_backtest import entry_fee
from .terminal_pressure import (
    CLASSES,
    TerminalState,
    class_metrics,
    class_probabilities,
    classifier,
    context_features,
    early_alarms,
    fit_estimator,
    group_weights,
    hashes,
    make_bars,
    regression_metrics,
    regressor,
    trade_simulation,
    write_json,
)
from .terminal_pressure_audit import paired_day_interval
from .data import market_window
from .tardis_coinbase import (
    BASELINE,
    CACHE as TARDIS_CACHE,
    day_features as tardis_day_features,
    numerical_runtime,
    rebuild_micro,
    save_json,
    shared_indices,
)

ROOT = Path(__file__).resolve().parents[1]
MULTI_CACHE = ROOT / "data/external_multi"
DEFAULT_RUN = ROOT / "artifacts/terminal_pressure_runs/20261204-multisource-v1"

PQ_START = date(2026, 3, 5)
PQ_END = date(2026, 4, 8)
OKX_START = date(2026, 6, 1)
OKX_END = date(2026, 11, 23)  # Strictly before local collection (2026-11-25)
KALSHI_START = date(2026, 10, 5)
KALSHI_END = date(2026, 11, 23)
OKX_SWAP_CT_VAL_USD = 100.0
LOCAL_PRE_OCT_CUTOFF = datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp()
EXT_VAL_START = datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp()
EXT_TEST_START = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
EXT_PURGE_S = 3 * 3600


def _date_range(start: date, end: date) -> list[date]:
    days, cur = [], start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def _download_file(session: requests.Session, url: str, dest: Path, *, timeout=(15, 90)) -> dict:
    dest.parent.mkdir(parents=True, exist_ok=True)
    meta_path = dest.with_suffix(dest.suffix + ".json")
    if dest.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if dest.stat().st_size == meta.get("bytes") and dest.stat().st_size > 0:
            return dict(meta, cached=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    for attempt in range(3):
        try:
            with session.get(url, stream=True, timeout=timeout) as resp:
                if resp.status_code == 404:
                    return {"url": url, "status": 404, "missing": True}
                resp.raise_for_status()
                expected = resp.headers.get("Content-Length")
                n = 0
                with tmp.open("wb") as out:
                    for chunk in resp.iter_content(chunk_size=128 * 1024):
                        if chunk:
                            out.write(chunk)
                            n += len(chunk)
                if expected and int(expected) != n:
                    raise ValueError(f"Short download {n} != {expected}")
            tmp.replace(dest)
            meta = {"url": url, "bytes": dest.stat().st_size, "downloaded_at": time.time()}
            save_json(meta_path, meta)
            return dict(meta, cached=False)
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            if attempt == 2:
                return {"url": url, "error": str(exc)[:250]}
            time.sleep(1.5 * (attempt + 1))


def fetch_predict_quant_list(session: requests.Session) -> list[str]:
    resp = session.get(
        "https://huggingface.co/api/datasets/predict-quant/binance-future-orderbook/tree/main/BTCUSDT",
        timeout=20,
    )
    resp.raise_for_status()
    return sorted(
        item["path"].split("/")[-1][:10]
        for item in resp.json()
        if item.get("path", "").endswith("_BTCUSDT_depth20.parquet")
    )


def fetch_okx_catalog(start_day: date, end_day: date) -> tuple[dict[str, dict], dict[str, dict]]:
    """Query OKX public archive metadata for L2 orderbooks (UTC) & trades (UTC+8 rolled)."""
    catalog_path = MULTI_CACHE / "okx_catalog.json"
    if catalog_path.exists():
        cached = json.loads(catalog_path.read_text(encoding="utf-8"))
        if cached.get("start") == start_day.isoformat() and cached.get("end") == end_day.isoformat():
            return cached["ob"], cached["trades"]

    session = requests.Session()
    session.headers["User-Agent"] = "BTC15-multisource/1.0"
    ob_map, tr_map = {}, {}
    # Query OKX in 7-day chunks, including end_day + 1 for trades UTC+8 spillover.
    cursor = start_day
    query_end = end_day + timedelta(days=1)
    while cursor <= query_end:
        chunk_end = min(cursor + timedelta(days=6), query_end)
        b_ms = int(datetime(cursor.year, cursor.month, cursor.day, tzinfo=timezone.utc).timestamp() * 1000)
        e_ms = int(datetime(chunk_end.year, chunk_end.month, chunk_end.day, tzinfo=timezone.utc).timestamp() * 1000)
        for mod, store in ((5, ob_map), (1, tr_map)):
            for attempt in range(4):
                time.sleep(0.35)
                r = session.get(
                    "https://www.okx.com/api/v5/public/market-data-history",
                    params={
                        "module": str(mod),
                        "instType": "SWAP",
                        "instFamilyList": "BTC-USD",
                        "dateAggrType": "daily",
                        "begin": str(b_ms),
                        "end": str(e_ms),
                    },
                    timeout=15,
                )
                j = r.json()
                if j.get("code") == "0":
                    for block in j.get("data") or []:
                        for det in block.get("details") or []:
                            for g in det.get("groupDetails") or []:
                                fn = g.get("filename", "")
                                m_dt = re.search(r"(\d{4}-\d{2}-\d{2})", fn)
                                if m_dt:
                                    store[m_dt.group(1)] = g
                    break
                time.sleep(1.2 * (attempt + 1))
        cursor = chunk_end + timedelta(days=1)

    MULTI_CACHE.mkdir(parents=True, exist_ok=True)
    save_json(catalog_path, {"start": start_day.isoformat(), "end": end_day.isoformat(), "ob": ob_map, "trades": tr_map})
    return ob_map, tr_map


def download_kalshi_candlesticks() -> dict:
    """Download 1-minute real Kalshi bid/ask/price/OI bars for Oct 5 .. Nov 24 KXBTC15M contracts."""
    db_path = MULTI_CACHE / "kalshi_candlesticks.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS candlesticks (
            ticker TEXT NOT NULL,
            end_ts INTEGER NOT NULL,
            open_time INTEGER NOT NULL,
            close_time INTEGER NOT NULL,
            strike REAL NOT NULL,
            actual_yes INTEGER NOT NULL,
            yes_bid_close REAL,
            yes_ask_close REAL,
            price_close REAL,
            volume REAL,
            open_interest REAL,
            PRIMARY KEY (ticker, end_ts)
        )
        """
    )
    existing_tickers = {r[0] for r in con.execute("SELECT DISTINCT ticker FROM candlesticks")}

    hcon = sqlite3.connect((ROOT / "data/history.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    start_ts = int(datetime(KALSHI_START.year, KALSHI_START.month, KALSHI_START.day, tzinfo=timezone.utc).timestamp())
    kalshi_end_dt = datetime(KALSHI_END.year, KALSHI_END.month, KALSHI_END.day, tzinfo=timezone.utc) + timedelta(days=1)
    end_ts = int(kalshi_end_dt.timestamp())
    markets = hcon.execute(
        "SELECT raw FROM markets WHERE close_time >= ? AND close_time <= ? ORDER BY close_time",
        (start_ts, end_ts),
    ).fetchall()
    hcon.close()

    todo = []
    for (raw_txt,) in markets:
        m = json.loads(raw_txt)
        try:
            op, cl, strike = market_window(m)
        except Exception:
            continue
        res = str(m.get("result") or "").lower()
        if str(m.get("status") or "").lower() not in ("finalized", "settled") or res not in ("yes", "no"):
            continue
        if m["ticker"] in existing_tickers:
            continue
        todo.append((m["ticker"], op, cl, strike, 1 if res == "yes" else 0))

    session = requests.Session()
    session.headers["User-Agent"] = "BTC15-kalshi-hist/1.0"

    batches = []
    cur_batch = []
    for item in todo:
        if cur_batch:
            span_mins = (item[2] - cur_batch[0][1] + 120) / 60.0
            if len(cur_batch) >= 16 or span_mins * (len(cur_batch) + 1) > 4500:
                batches.append(cur_batch)
                cur_batch = []
        cur_batch.append(item)
    if cur_batch:
        batches.append(cur_batch)

    fetched_contracts = 0
    for b_idx, batch in enumerate(batches, 1):
        meta_by_ticker = {t: (op, cl, st, ay) for t, op, cl, st, ay in batch}
        for attempt in range(4):
            resp = session.get(
                "https://external-api.kalshi.com/trade-api/v2/markets/candlesticks",
                params={
                    "market_tickers": ",".join(meta_by_ticker),
                    "period_interval": 1,
                    "start_ts": min(x[1] for x in batch) - 60,
                    "end_ts": max(x[2] for x in batch) + 60,
                },
                timeout=20,
            )
            if resp.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            rows_to_insert = []
            for mkt in resp.json().get("markets") or []:
                t = mkt.get("market_ticker") or mkt.get("ticker")
                if t not in meta_by_ticker:
                    continue
                op, cl, st, ay = meta_by_ticker[t]
                for c in mkt.get("candlesticks") or []:
                    yb_d = c.get("yes_bid") or {}
                    ya_d = c.get("yes_ask") or {}
                    px_d = c.get("price") or {}
                    yb = yb_d.get("close_dollars") if yb_d.get("close_dollars") is not None else yb_d.get("close")
                    ya = ya_d.get("close_dollars") if ya_d.get("close_dollars") is not None else ya_d.get("close")
                    px = px_d.get("close_dollars") if px_d.get("close_dollars") is not None else px_d.get("close")
                    vol = c.get("volume_fp") if c.get("volume_fp") is not None else c.get("volume")
                    oi = c.get("open_interest_fp") if c.get("open_interest_fp") is not None else c.get("open_interest")
                    rows_to_insert.append(
                        (
                            t,
                            int(c["end_period_ts"]),
                            op,
                            cl,
                            st,
                            ay,
                            float(yb) if yb is not None else None,
                            float(ya) if ya is not None else None,
                            float(px) if px is not None else None,
                            float(vol or 0.0),
                            float(oi or 0.0),
                        )
                    )
            with con:
                con.executemany("INSERT OR REPLACE INTO candlesticks VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows_to_insert)
            fetched_contracts += len(batch)
            break
        if b_idx % 25 == 0 or b_idx == len(batches):
            print(f"Kalshi candlesticks: fetched {fetched_contracts}/{len(todo)} new contracts", flush=True)

    total_contracts = con.execute("SELECT COUNT(DISTINCT ticker) FROM candlesticks").fetchone()[0]
    total_bars = con.execute("SELECT COUNT(*) FROM candlesticks").fetchone()[0]
    con.close()
    return {"contracts": total_contracts, "bars": total_bars}


def download_deribit_and_binance_metrics() -> dict:
    """Fetch Deribit BTC-PERPETUAL funding & Binance Vision daily futures metrics (fast)."""
    session = requests.Session()
    session.headers["User-Agent"] = "BTC15-derivs/1.0"

    # 1. Deribit BTC-PERPETUAL 1h funding history across Oct 1 .. Dec 4
    funding_path = MULTI_CACHE / "raw/deribit_funding.json"
    if not funding_path.exists():
        funding_rows = []
        cur_ms = int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
        end_ms = int(datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc).timestamp() * 1000)
        while cur_ms < end_ms:
            nxt_ms = min(cur_ms + 7 * 86400 * 1000, end_ms)
            r = session.get(
                "https://www.deribit.com/api/v2/public/get_funding_rate_history",
                params={"instrument_name": "BTC-PERPETUAL", "start_timestamp": cur_ms, "end_timestamp": nxt_ms},
                timeout=15,
            )
            r.raise_for_status()
            funding_rows.extend(r.json().get("result") or [])
            cur_ms = nxt_ms
        dedup = {row["timestamp"]: row for row in funding_rows}
        funding_path.parent.mkdir(parents=True, exist_ok=True)
        save_json(funding_path, [dedup[k] for k in sorted(dedup)])

    # 2. Binance Futures metrics (OI, top-trader L/S ratio) for OKX & PQ windows
    metrics_dir = MULTI_CACHE / "raw/binance_um/metrics"
    days = _date_range(PQ_START, PQ_END) + _date_range(OKX_START, KALSHI_END)
    tasks = [
        (
            f"https://data.binance.vision/data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-{d.isoformat()}.zip",
            metrics_dir / f"BTCUSDT-metrics-{d.isoformat()}.zip",
        )
        for d in sorted(set(days))
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pair: _download_file(requests.Session(), pair[0], pair[1]), tasks))
    ok = sum(1 for r in results if not r.get("error") and not r.get("missing"))
    return {"deribit_funding_points": len(json.loads(funding_path.read_text(encoding="utf-8"))), "binance_metrics_files": ok}


def download_all() -> dict:
    """Download predict-quant + Binance Vision, OKX SWAP L2+trades, Kalshi candlesticks, and metrics."""
    MULTI_CACHE.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers["User-Agent"] = "BTC15-multisource/1.0"

    # 1. Predict-quant + Binance Futures aggTrades
    pq_dates = fetch_predict_quant_list(session)
    pq_tasks = []
    for d_str in pq_dates:
        pq_tasks.append((
            f"https://huggingface.co/datasets/predict-quant/binance-future-orderbook/resolve/main/BTCUSDT/{d_str}_BTCUSDT_depth20.parquet",
            MULTI_CACHE / "raw/predict_quant" / f"{d_str}_BTCUSDT_depth20.parquet",
        ))
        pq_tasks.append((
            f"https://data.binance.vision/data/futures/um/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-{d_str}.zip",
            MULTI_CACHE / "raw/binance_um/aggTrades" / f"BTCUSDT-aggTrades-{d_str}.zip",
        ))
    print(f"Downloading {len(pq_tasks)} Binance Spring L2/trade files across {len(pq_dates)} days...", flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pq_res = list(pool.map(lambda p: _download_file(requests.Session(), p[0], p[1]), pq_tasks))
    pq_ok = sum(1 for r in pq_res if not r.get("error") and not r.get("missing"))
    print(f"Binance Spring download done: {pq_ok}/{len(pq_tasks)} ok", flush=True)

    # 2. OKX BTC-USD-SWAP L2 (5000lv) & trades (UTC+8 rolled -> include OKX_END + 1d trades)
    ob_cat, tr_cat = fetch_okx_catalog(OKX_START, OKX_END)
    okx_tasks = []
    for d in _date_range(OKX_START, OKX_END):
        d_str = d.isoformat()
        if d_str in ob_cat:
            okx_tasks.append((
                ob_cat[d_str]["url"],
                MULTI_CACHE / "raw/okx_swap" / d_str / "L2orderbook-5000lv.tar.gz",
            ))
    for d in _date_range(OKX_START, OKX_END + timedelta(days=1)):
        d_str = d.isoformat()
        if d_str in tr_cat:
            okx_tasks.append((
                tr_cat[d_str]["url"],
                MULTI_CACHE / "raw/okx_swap" / d_str / "trades.zip",
            ))
    print(f"Downloading {len(okx_tasks)} OKX BTC-USD-SWAP L2 & trade files ({OKX_START}..{OKX_END})...", flush=True)
    okx_ok = 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_download_file, requests.Session(), url, dest, timeout=(15, 120)) for url, dest in okx_tasks]
        for idx, fut in enumerate(futures, 1):
            r = fut.result()
            if not r.get("error") and not r.get("missing"):
                okx_ok += 1
            if idx % 40 == 0 or idx == len(futures):
                print(f"  OKX downloads: {idx}/{len(futures)} ({okx_ok} ok)", flush=True)

    # 3. Kalshi candlesticks + Deribit funding + Binance metrics
    kalshi_info = download_kalshi_candlesticks()
    deriv_info = download_deribit_and_binance_metrics()
    manifest = {
        "updated_at": time.time(),
        "predict_quant_files_ok": pq_ok,
        "okx_files_ok": okx_ok,
        "okx_files_total": len(okx_tasks),
        "kalshi": kalshi_info,
        "derivatives": deriv_info,
    }
    save_json(MULTI_CACHE / "manifest.json", manifest)
    print(json.dumps(manifest, indent=2), flush=True)
    return manifest


def _trades_dict_from_arrays(
    event_us: np.ndarray,
    known_us: np.ndarray,
    price: np.ndarray,
    size_btc: np.ndarray,
    is_buy: np.ndarray,
    usd: np.ndarray,
    *,
    trade_ids: np.ndarray | None = None,
    max_quiet_gap_us: int = 120_000_000,
) -> dict:
    """Build causal trade series + 5s OHLCV buckets matching `tardis_coinbase.read_trades`."""
    order = np.argsort(known_us, kind="mergesort")
    event_us = event_us[order]
    known_us = known_us[order]
    price = price[order]
    size_btc = size_btc[order]
    is_buy = is_buy[order]
    usd = usd[order]
    if trade_ids is not None:
        trade_ids = trade_ids[order]

    event_mono = np.maximum.accumulate(event_us)
    known_mono = np.maximum.accumulate(np.maximum(event_mono, known_us))

    reset = np.ones(len(known_mono), dtype=bool)
    if trade_ids is not None:
        reset[1:] = (np.diff(trade_ids) != 1) | (np.diff(event_us) < 0) | (np.diff(known_mono) > max_quiet_gap_us)
    else:
        reset[1:] = (np.diff(known_mono) > 5_000_000) | (np.diff(event_us) < 0)
    since = np.maximum.accumulate(np.where(reset, known_mono, known_mono[0]))

    bucket = known_mono // 5_000_000 * 5
    start = np.r_[0, np.flatnonzero(np.diff(bucket)) + 1]
    end = np.r_[start[1:], len(bucket)]
    buy_usd = np.where(is_buy, usd, 0.0)
    sell_usd = np.where(is_buy, 0.0, usd)
    highs = np.maximum.reduceat(price, start)
    lows = np.minimum.reduceat(price, start)
    buy_sum = np.add.reduceat(buy_usd, start)
    sell_sum = np.add.reduceat(sell_usd, start)
    buckets = {
        int(bucket[a]): [float(price[a]), float(h), float(l), float(price[b - 1]),
                           float(bu), float(se), int(b - a)]
        for a, b, h, l, bu, se in zip(start, end, highs, lows, buy_sum, sell_sum)
    }

    # For feeds with proven sequential trade_id continuity (zero dropped trades),
    # explicitly materialize empty 5s bars across brief quiet stretches so TerminalState doesn't reset.
    if trade_ids is not None and len(start) > 1:
        b_times = [int(bucket[a]) for a in start]
        max_fill_s = max_quiet_gap_us // 1_000_000
        for idx_b in range(len(b_times) - 1):
            b0, b1 = b_times[idx_b], b_times[idx_b + 1]
            if 5 < b1 - b0 <= max_fill_s and since[start[idx_b + 1]] == since[start[idx_b]]:
                prev_c = buckets[b0][3]
                for mid_b in range(b0 + 5, b1, 5):
                    buckets[mid_b] = [prev_c, prev_c, prev_c, prev_c, 0.0, 0.0, 0]

    return dict(
        event=event_mono,
        known=known_mono,
        since=since,
        buy_cum=np.r_[0.0, np.cumsum(np.where(is_buy, size_btc, 0.0))],
        sell_cum=np.r_[0.0, np.cumsum(np.where(is_buy, 0.0, size_btc))],
        buckets=buckets,
        count=len(known_mono),
        resets=int(reset.sum()),
    )


def read_binance_pq_day(day: date) -> tuple[dict, dict]:
    """Read predict-quant 20-level L2 snapshots + Binance Vision aggTrades for one UTC day."""
    pl = numerical_runtime()
    pq_path = MULTI_CACHE / "raw/predict_quant" / f"{day.isoformat()}_BTCUSDT_depth20.parquet"
    tr_path = MULTI_CACHE / "raw/binance_um/aggTrades" / f"BTCUSDT-aggTrades-{day.isoformat()}.zip"

    # Read trades from zip CSV cleanly (handles both header and headerless CSVs).
    with zipfile.ZipFile(tr_path) as zf:
        raw_bytes = zf.read(zf.namelist()[0])
    first_line = raw_bytes[:128].decode("utf-8", errors="ignore").splitlines()[0]
    has_hdr = "transact_time" in first_line or "price" in first_line
    df_t = pl.read_csv(
        io.BytesIO(raw_bytes),
        has_header=has_hdr,
        new_columns=None if has_hdr else ["agg_trade_id", "price", "quantity", "first_trade_id", "last_trade_id", "transact_time", "is_buyer_maker"],
    )
    price = df_t["price"].cast(pl.Float64).to_numpy()
    qty = df_t["quantity"].cast(pl.Float64).to_numpy()
    ev_ms = df_t["transact_time"].cast(pl.Int64).to_numpy()
    is_maker_str = df_t["is_buyer_maker"].cast(pl.String).str.to_lowercase()
    is_buy = (is_maker_str != "true").to_numpy()
    valid_t = np.isfinite(price) & np.isfinite(qty) & (price > 0) & (qty > 0)
    ev_us = ev_ms[valid_t] * 1000
    trades = _trades_dict_from_arrays(ev_us, ev_us, price[valid_t], qty[valid_t], is_buy[valid_t], price[valid_t] * qty[valid_t])

    # Read top-20 snapshot Parquet deduplicated into 50ms closed bins before JSON parsing.
    df_b = (
        pl.read_parquet(pq_path, columns=["E", "T", "bids", "asks"])
        .with_columns(
            pl.max_horizontal("E", "T").fill_null(pl.col("E")).alias("known_ms"),
            pl.min_horizontal("E", "T").fill_null(pl.col("E")).alias("event_ms"),
        )
        .sort("known_ms")
        .with_columns((pl.col("known_ms") * 1000).cum_max().alias("known_us"))
        .with_columns((pl.col("known_us") // 50_000).alias("batch"))
        .group_by("batch")
        .agg(pl.all().last())
        .sort("batch")
    )
    batches = df_b["batch"].to_numpy()
    events_ms = df_b["event_ms"].to_numpy()
    bids_raw = df_b["bids"].to_list()
    asks_raw = df_b["asks"].to_list()

    n = len(batches)
    ev_arr = np.empty(n, dtype=np.int64)
    kn_arr = np.empty(n, dtype=np.int64)
    bid_arr = np.empty(n, dtype=np.float64)
    bq_arr = np.empty(n, dtype=np.float64)
    ask_arr = np.empty(n, dtype=np.float64)
    aq_arr = np.empty(n, dtype=np.float64)
    bd10_arr = np.empty(n, dtype=np.float64)
    ad10_arr = np.empty(n, dtype=np.float64)
    k = 0
    for bat, evm, bs, as_ in zip(batches, events_ms, bids_raw, asks_raw):
        bl = json.loads(bs)[:10]
        al = json.loads(as_)[:10]
        if not bl or not al:
            continue
        b0p, b0q = float(bl[0][0]), float(bl[0][1])
        a0p, a0q = float(al[0][0]), float(al[0][1])
        if not (0 < b0p < a0p and b0q > 0 and a0q > 0):
            continue
        ev_arr[k] = int(evm) * 1000
        kn_arr[k] = (int(bat) + 1) * 50_000
        bid_arr[k], bq_arr[k] = b0p, b0q
        ask_arr[k], aq_arr[k] = a0p, a0q
        bd10_arr[k] = sum(float(p) * float(q) for p, q in bl)
        ad10_arr[k] = sum(float(p) * float(q) for p, q in al)
        k += 1

    book = dict(
        event=ev_arr[:k],
        known=kn_arr[:k],
        bid=bid_arr[:k],
        bid_size=bq_arr[:k],
        ask=ask_arr[:k],
        ask_size=aq_arr[:k],
        bid_depth=bd10_arr[:k],
        ask_depth=ad10_arr[:k],
        count=k,
    )
    return trades, book


def _read_okx_trade_zip(zip_path: Path, begin_ms: int, end_ms: int):
    pl = numerical_runtime()
    with zipfile.ZipFile(zip_path) as zf:
        raw_bytes = zf.read(zf.namelist()[0])
    df = pl.read_csv(
        io.BytesIO(raw_bytes),
        schema_overrides={"trade_id": pl.Int64, "price": pl.Float64, "size": pl.Float64, "created_time": pl.Int64},
    ).select("trade_id", "side", "price", "size", "created_time")
    return df.filter((pl.col("created_time") >= begin_ms) & (pl.col("created_time") < end_ms))


def read_okx_day(day: date) -> tuple[dict, dict]:
    """Read OKX BTC-USD-SWAP 5000lv L2 orderbook (UTC) and merged UTC trades (D and D+1 UTC+8 zips)."""
    pl = numerical_runtime()
    begin_ms = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = begin_ms + 86_400_000

    tr_d = MULTI_CACHE / "raw/okx_swap" / day.isoformat() / "trades.zip"
    tr_d1 = MULTI_CACHE / "raw/okx_swap" / (day + timedelta(days=1)).isoformat() / "trades.zip"
    frames = [_read_okx_trade_zip(tr_d, begin_ms, end_ms)]
    if tr_d1.exists():
        frames.append(_read_okx_trade_zip(tr_d1, begin_ms, end_ms))
    df_t = pl.concat(frames)
    t_ids = df_t["trade_id"].to_numpy()
    price = df_t["price"].to_numpy()
    contracts = df_t["size"].to_numpy()
    ev_ms = df_t["created_time"].to_numpy()
    is_buy = (df_t["side"].str.to_lowercase() == "buy").to_numpy()
    valid = np.isfinite(price) & np.isfinite(contracts) & (price > 0) & (contracts > 0)
    usd = contracts[valid] * OKX_SWAP_CT_VAL_USD
    size_btc = usd / price[valid]
    ev_us = ev_ms[valid] * 1000
    trades = _trades_dict_from_arrays(
        ev_us, ev_us, price[valid], size_btc, is_buy[valid], usd, trade_ids=t_ids[valid]
    )

    # Reconstruct top-10 L2 book incrementally from OKX 5000lv daily tar.gz.
    # Retain a +/-20% band around BBO (refreshed at each 15m snapshot) to cut 5,000-level churn by ~20x.
    ob_path = MULTI_CACHE / "raw/okx_swap" / day.isoformat() / "L2orderbook-5000lv.tar.gz"
    bids: dict[float, float] = {}
    asks: dict[float, float] = {}
    bid_px: list[float] = []
    ask_px: list[float] = []
    band_lo, band_hi = 0.0, float("inf")

    ev_list, kn_list = [], []
    b_list, bq_list, a_list, aq_list, bd_list, ad_list = [], [], [], [], [], []
    last_known_us = 0

    with tarfile.open(ob_path, "r:gz") as tf:
        for mem in tf:
            if not mem.isfile():
                continue
            fh = tf.extractfile(mem)
            for raw_line in fh:
                if not raw_line:
                    continue
                obj = json.loads(raw_line)
                ts_ms = int(obj["ts"])
                if obj.get("action") == "snapshot":
                    raw_b = obj.get("bids", [])[:300]
                    raw_a = obj.get("asks", [])[:300]
                    b_pairs = [(float(x[0]), float(x[1])) for x in raw_b if float(x[1]) > 0]
                    a_pairs = [(float(x[0]), float(x[1])) for x in raw_a if float(x[1]) > 0]
                    b_max = max((p for p, _ in b_pairs), default=0.0)
                    a_min = min((p for p, _ in a_pairs), default=0.0)
                    band_lo = b_max * 0.85 if b_max > 0 else 0.0
                    band_hi = a_min * 1.15 if a_min > 0 else float("inf")
                    bids = {p: q for p, q in b_pairs if p >= band_lo}
                    asks = {p: q for p, q in a_pairs if p <= band_hi}
                    bid_px = sorted(bids)
                    ask_px = sorted(asks)
                else:
                    for p_s, q_s, *_ in obj.get("bids", []):
                        p = float(p_s)
                        if p < band_lo and p not in bids:
                            continue
                        q = float(q_s)
                        if q <= 0:
                            if bids.pop(p, None) is not None:
                                idx = bisect_left(bid_px, p)
                                if idx < len(bid_px) and bid_px[idx] == p:
                                    bid_px.pop(idx)
                        else:
                            if p not in bids:
                                insort(bid_px, p)
                            bids[p] = q
                    for p_s, q_s, *_ in obj.get("asks", []):
                        p = float(p_s)
                        if p > band_hi and p not in asks:
                            continue
                        q = float(q_s)
                        if q <= 0:
                            if asks.pop(p, None) is not None:
                                idx = bisect_left(ask_px, p)
                                if idx < len(ask_px) and ask_px[idx] == p:
                                    ask_px.pop(idx)
                        else:
                            if p not in asks:
                                insort(ask_px, p)
                            asks[p] = q
                if not bid_px or not ask_px:
                    continue
                b0, a0 = bid_px[-1], ask_px[0]
                if not (0 < b0 < a0):
                    continue
                b0q_c, a0q_c = bids[b0], asks[a0]
                if b0q_c <= 0 or a0q_c <= 0:
                    continue
                ev_us = ts_ms * 1000
                kn_us = max(last_known_us, (ev_us // 50_000 + 1) * 50_000)
                last_known_us = kn_us
                top_bids = bid_px[-10:]
                top_asks = ask_px[:10]
                ev_list.append(ev_us)
                kn_list.append(kn_us)
                b_list.append(b0)
                bq_list.append((b0q_c * OKX_SWAP_CT_VAL_USD) / b0)
                a_list.append(a0)
                aq_list.append((a0q_c * OKX_SWAP_CT_VAL_USD) / a0)
                bd_list.append(sum(bids[p] * OKX_SWAP_CT_VAL_USD for p in top_bids))
                ad_list.append(sum(asks[p] * OKX_SWAP_CT_VAL_USD for p in top_asks))

    book = dict(
        event=np.asarray(ev_list, dtype=np.int64),
        known=np.asarray(kn_list, dtype=np.int64),
        bid=np.asarray(b_list, dtype=np.float64),
        bid_size=np.asarray(bq_list, dtype=np.float64),
        ask=np.asarray(a_list, dtype=np.float64),
        ask_size=np.asarray(aq_list, dtype=np.float64),
        bid_depth=np.asarray(bd_list, dtype=np.float64),
        ask_depth=np.asarray(ad_list, dtype=np.float64),
        count=len(kn_list),
    )
    return trades, book


def rebuild_micro_multisource(day: date, trades: dict, book: dict, *, max_trade_idle_us: int = 5_000_000) -> "NumericSeries":
    """Causal 1s microstructure builder allowing contiguous id-verified quiet trade seconds."""
    from .terminal_pressure import NumericSeries

    begin = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    sec = np.arange(begin, begin + 86400, dtype=np.float64)
    now = (sec * 1e6).astype(np.int64)
    known = book["known"]
    bpos = np.searchsorted(known, now, side="right") - 1
    valid_pos = bpos >= 0
    idx = np.maximum(bpos, 0)
    bid, ask = book["bid"], book["ask"]
    bq, aq = book["bid_size"], book["ask_size"]
    gap = np.r_[True, np.diff(known) > 5_000_000]
    since = np.maximum.accumulate(np.where(gap, known, known[0]))
    ofi = np.zeros(len(known))
    ofi[1:] = (
        np.where(bid[1:] >= bid[:-1], bq[1:], 0)
        - np.where(bid[1:] <= bid[:-1], bq[:-1], 0)
        - np.where(ask[1:] <= ask[:-1], aq[1:], 0)
        + np.where(ask[1:] >= ask[:-1], aq[:-1], 0)
    )
    ofi[gap] = 0.0
    depth = np.r_[(bq[0] + aq[0]) / 2, (bq[:-1] + aq[:-1] + bq[1:] + aq[1:]) / 4]
    cumulative_ofi = np.r_[0.0, np.cumsum(ofi)]
    cumulative_depth = np.r_[0.0, np.cumsum(depth)]
    mid = (bid[idx] + ask[idx]) / 2.0
    fresh = valid_pos & (now - known[idx] <= 5_000_000) & (now - book["event"][idx] <= 5_000_000)
    fresh &= now >= book["event"][idx]
    tpos = np.searchsorted(trades["known"], now, side="right")
    tidx = np.maximum(tpos - 1, 0)
    tvalid = (tpos > 0) & (now - trades["known"][tidx] <= max_trade_idle_us)
    out = dict(
        mid=mid,
        spread_bps=(ask[idx] - bid[idx]) / mid * 10000.0,
        bid_depth_10_usd=book["bid_depth"][idx],
        ask_depth_10_usd=book["ask_depth"][idx],
        book_imbalance_10=(book["bid_depth"][idx] - book["ask_depth"][idx]) / (book["bid_depth"][idx] + book["ask_depth"][idx]),
        microprice_offset_bps=((ask[idx] * bq[idx] + bid[idx] * aq[idx]) / (bq[idx] + aq[idx]) / mid - 1.0) * 10000.0,
        best_bid_size_btc=bq[idx],
        best_ask_size_btc=aq[idx],
        bbo_ofi_schema=np.ones(len(sec)),
    )
    for n in (10, 30, 60):
        lower = np.minimum(np.searchsorted(trades["event"], now - n * 1_000_000, side="left"), tpos)
        buy = trades["buy_cum"][tpos] - trades["buy_cum"][lower]
        sell = trades["sell_cum"][tpos] - trades["sell_cum"][lower]
        coverage = fresh & tvalid & (now - trades["since"][tidx] >= n * 1_000_000)
        coverage &= now - since[idx] >= n * 1_000_000
        earlier = np.maximum(np.arange(len(sec)) - n, 0)
        out[f"coverage_{n}s"] = coverage.astype(float)
        out[f"trade_count_{n}s"] = tpos - lower
        out[f"flow_imbalance_{n}s"] = np.divide(buy - sell, buy + sell, out=np.zeros(len(sec)), where=buy + sell > 0)
        out[f"return_{n}s_bps"] = np.log(mid / mid[earlier]) * 10000.0
        lo = np.searchsorted(known, now - n * 1_000_000, side="right")
        hi = bpos + 1
        lo = np.minimum(lo, hi)
        count = hi - lo
        flow = cumulative_ofi[hi] - cumulative_ofi[lo]
        mean_depth = np.divide(cumulative_depth[hi] - cumulative_depth[lo], count, out=np.zeros(len(sec)), where=count > 0)
        out[f"bbo_ofi_coverage_{n}s"] = (fresh & (now - since[idx] >= n * 1_000_000)).astype(float)
        out[f"bbo_ofi_{n}s_depth_units"] = np.divide(flow, mean_depth, out=np.zeros(len(sec)), where=mean_depth > 0)
        out[f"bbo_update_count_{n}s"] = count
    fields = list(out)
    values = np.column_stack([out[f] for f in fields]).astype(float)
    keep = fresh & np.isfinite(mid)
    return NumericSeries(sec[keep].copy(), book["event"][idx[keep]].astype(float) / 1e6, values[keep].copy(), fields)


def day_features_from_source(
    day: date,
    trades: dict,
    book: dict,
    feature_names: list[str],
    source_label: str,
    *,
    max_trade_idle_us: int = 5_000_000,
) -> dict:
    """Build exact 30s causal decision table and 60s spot targets matching `tardis_coinbase`."""
    from .terminal_pressure import Series

    started = time.time()
    micro = rebuild_micro_multisource(day, trades, book, max_trade_idle_us=max_trade_idle_us)
    bars = make_bars(trades["buckets"])
    fifteen_times = [b["close_ts"] for b in bars[15]]
    states = {tf: TerminalState(tf) for tf in (5, 10, 15)}
    positions = {tf: 0 for tf in states}
    series = {s: Series([]) for s in ("brti", "bitstamp_quote", "bitfinex_quote", "kraken_quote")}
    series["coinbase_micro"] = micro
    good = micro.column("coverage_60s") == 1
    gaps = np.r_[False, (np.diff(micro.times) > 5) | (~good[:-1]) | (~good[1:])].cumsum()
    begin = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    rows, features = [], []
    for at in range(begin + 900, begin + 86400 - 65, 30):
        for tf in states:
            while positions[tf] < len(bars[tf]) and bars[tf][positions[tf]]["close_ts"] <= at:
                states[tf].push(bars[tf][positions[tf]], bars[15], fifteen_times)
                positions[tf] += 1
        current = micro.at(at)
        if not current or current["payload"].get("coverage_60s") != 1:
            continue
        vector = context_features(at, states, current, series, None, None)
        if vector is None:
            continue
        future = micro.first_after(at + 60)
        if future is None:
            continue
        lo = int(np.searchsorted(micro.times, at - 2))
        hi = int(np.searchsorted(micro.times, future["available_at"], side="right")) - 1
        if hi < lo or gaps[hi] != gaps[lo] or not good[hi]:
            continue
        threshold = max(2.0, 0.5 * vector["price_5_volatility_60"])
        change = float(np.log(future["payload"]["mid"] / current["payload"]["mid"]) * 10000)
        label = 2 if change > threshold else 0 if change < -threshold else 1
        start = int(np.searchsorted(micro.times, at, side="right"))
        end = int(np.searchsorted(micro.times, at + 60, side="right"))
        changes = np.log(micro.column("mid")[start:end] / current["payload"]["mid"]) * 10000
        hits = np.flatnonzero(np.abs(changes) >= threshold)
        hit = int(hits[0]) if len(hits) else None
        features.append([vector[n] for n in feature_names])
        rows.append(
            dict(
                decision_at=at,
                close_time=(at // 900 + 1) * 900,
                spot_class=label,
                spot_return_bps=change,
                threshold_bps=threshold,
                spot_label_at=future["available_at"],
                queue_available=True,
                quiet_before=abs(current["payload"]["return_30s_bps"]) < threshold / 2,
                crossing_side=(1 if changes[hit] > 0 else -1) if hit is not None else None,
                crossing_seconds=float(micro.times[start + hit] - at) if hit is not None else None,
                source=source_label,
                date=day.isoformat(),
            )
        )
    return dict(
        X=np.asarray(features, dtype=float),
        rows=rows,
        feature_names=feature_names,
        source=source_label,
        date=day.isoformat(),
        raw_trades=trades["count"],
        trade_resets=trades["resets"],
        book_50ms_states=book["count"],
        valid_micro_seconds=len(micro.times),
        queue_valid_seconds=int(good.sum()),
        elapsed_seconds=round(time.time() - started, 2),
        decisions=len(rows),
    )


def _okx_worker(item):
    os.environ["POLARS_MAX_THREADS"] = "1"
    d, out_str, names = item
    out = Path(out_str)
    trades, book = read_okx_day(day=d)
    if trades["count"] < 100 or book["count"] < 100:
        return None
    data = day_features_from_source(d, trades, book, names, "okx_btc_usd_swap", max_trade_idle_us=120_000_000)
    if data["decisions"] >= 100:
        tmp = out.with_suffix(f".{os.getpid()}.joblib.tmp")
        joblib.dump(data, tmp, compress=1)
        tmp.replace(out)
        return {k: v for k, v in data.items() if k not in ("X", "rows", "feature_names")}
    return None


def build_features(*, force: bool = False) -> dict:
    """Build per-day compressed microstructure feature tables for Binance PQ and OKX SWAP."""
    os.environ.setdefault("POLARS_MAX_THREADS", "2")
    baseline = joblib.load(BASELINE / "dataset.joblib")
    names = baseline["feature_names"]
    feat_dir = MULTI_CACHE / "features"
    feat_dir.mkdir(parents=True, exist_ok=True)
    summary = []

    # 1. Binance Futures (predict-quant + aggTrades)
    for pq_file in sorted((MULTI_CACHE / "raw/predict_quant").glob("*_BTCUSDT_depth20.parquet")):
        d_str = pq_file.name[:10]
        day = date.fromisoformat(d_str)
        tr_file = MULTI_CACHE / "raw/binance_um/aggTrades" / f"BTCUSDT-aggTrades-{d_str}.zip"
        if not tr_file.exists():
            continue
        out = feat_dir / f"pq_{d_str}.joblib"
        if out.exists() and not force:
            cached = joblib.load(out)
            summary.append({k: v for k, v in cached.items() if k not in ("X", "rows", "feature_names")})
            continue
        trades, book = read_binance_pq_day(day)
        if trades["count"] < 100 or book["count"] < 100:
            print(f"Skipping sparse pq {d_str}: trades={trades['count']} book={book['count']}", flush=True)
            continue
        data = day_features_from_source(day, trades, book, names, "binance_futures_pq")
        if data["decisions"] >= 100:
            tmp = out.with_suffix(".joblib.tmp")
            joblib.dump(data, tmp, compress=3)
            tmp.replace(out)
            summary.append({k: v for k, v in data.items() if k not in ("X", "rows", "feature_names")})
            print(f"Features pq {d_str}: {data['decisions']:,} decisions, {data['queue_valid_seconds']/3600:.1f}h, {data['elapsed_seconds']:.1f}s", flush=True)

    # 2. OKX BTC-USD-SWAP 5000lv + trades (2 single-threaded worker processes -> strictly 2 CPU threads total)
    okx_todo = []
    for d in _date_range(OKX_START, OKX_END):
        d_str = d.isoformat()
        ob_path = MULTI_CACHE / "raw/okx_swap" / d_str / "L2orderbook-5000lv.tar.gz"
        tr_path = MULTI_CACHE / "raw/okx_swap" / d_str / "trades.zip"
        if not ob_path.exists() or not tr_path.exists():
            continue
        out = feat_dir / f"okx_{d_str}.joblib"
        if out.exists() and not force:
            cached = joblib.load(out)
            summary.append({k: v for k, v in cached.items() if k not in ("X", "rows", "feature_names")})
        else:
            okx_todo.append((d, str(out), names))

    if okx_todo:
        with ProcessPoolExecutor(max_workers=2) as pool:
            for idx, res in enumerate(pool.map(_okx_worker, okx_todo), 1):
                if res is not None:
                    summary.append(res)
                if idx % 10 == 0 or idx == len(okx_todo):
                    if res is not None:
                        print(f"Features okx ({idx}/{len(okx_todo)}) {res['date']}: {res['decisions']:,} decisions, {res['queue_valid_seconds']/3600:.1f}h, {res['elapsed_seconds']:.1f}s", flush=True)

    save_json(MULTI_CACHE / "feature_manifest.json", summary)
    total_dec = sum(s["decisions"] for s in summary)
    total_hrs = sum(s["queue_valid_seconds"] for s in summary) / 3600.0
    print(f"Total new multi-source feature days: {len(summary)}, decisions={total_dec:,}, queue_hours={total_hrs:.1f}", flush=True)
    return {"days": len(summary), "decisions": total_dec, "queue_hours": total_hrs}


def _load_okx_binance_deribit_context() -> tuple[list[tuple[int, float, float]], dict[int, tuple[float, float, float]]]:
    """Load strictly causal Deribit 1h funding & Binance 5m metrics keyed by available timestamp."""
    funding_path = MULTI_CACHE / "raw/deribit_funding.json"
    funding = []
    if funding_path.exists():
        for r in json.loads(funding_path.read_text(encoding="utf-8")):
            funding.append((int(r["timestamp"] // 1000), float(r["interest_1h"]), float(r["interest_8h"])))
        funding.sort()

    metrics_dir = MULTI_CACHE / "raw/binance_um/metrics"
    metrics = {}
    if metrics_dir.exists():
        for zp in sorted(metrics_dir.glob("BTCUSDT-metrics-*.zip")):
            with zipfile.ZipFile(zp) as zf:
                with zf.open(zf.namelist()[0]) as f:
                    hdr = f.readline().decode().strip().split(",")
                    idx_t = hdr.index("create_time")
                    idx_oi = hdr.index("sum_open_interest")
                    idx_ls = hdr.index("count_toptrader_long_short_ratio")
                    idx_tk = hdr.index("sum_taker_long_short_vol_ratio")
                    for line in f:
                        parts = line.decode().strip().split(",")
                        if len(parts) <= idx_tk:
                            continue
                        ts_s = int(datetime.fromisoformat(parts[idx_t].replace(" ", "T") + "+00:00").timestamp()) + 300
                        metrics[ts_s] = (float(parts[idx_oi]), float(parts[idx_ls]), float(parts[idx_tk]))
    return funding, dict(sorted(metrics.items()))


def build_kalshi_contract_dataset(external_pre_oct_model: dict, names: list[str], selected: list[int]) -> dict:
    """Align real Oct 5 - Nov 23 Kalshi candlesticks + OKX L2 features + Coinbase 1m + funding/OI."""
    from .terminal_chart import compute_contract_analytics

    kdb = sqlite3.connect((MULTI_CACHE / "kalshi_candlesticks.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    krows = kdb.execute(
        """
        SELECT ticker, end_ts, open_time, close_time, strike, actual_yes, yes_bid_close, yes_ask_close, volume, open_interest
        FROM candlesticks ORDER BY close_time, end_ts
        """
    ).fetchall()
    kdb.close()

    hcon = sqlite3.connect((ROOT / "data/history.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    cb_candles = {
        int(t): float(c)
        for t, c in hcon.execute(
            "SELECT time, close FROM candles WHERE time >= ? AND time <= ? ORDER BY time",
            (int(EXT_VAL_START) - 7200, int(datetime(2026, 11, 25, tzinfo=timezone.utc).timestamp())),
        )
    }
    hcon.close()

    # Load OKX Oct/Nov 30s decision features keyed by decision_at timestamp
    okx_feats = {}
    for p in sorted((MULTI_CACHE / "features").glob("okx_2026-*.joblib")):
        if p.stem[4:] < "2026-10-05":
            continue
        blob = joblib.load(p)
        for i, row in enumerate(blob["rows"]):
            okx_feats[int(row["decision_at"])] = blob["X"][i]

    funding, metrics = _load_okx_binance_deribit_context()
    f_times = [f[0] for f in funding]
    m_times = list(metrics.keys())

    # Organize candlesticks per ticker
    by_ticker: dict[str, dict] = {}
    for ticker, end_ts, op, cl, strike, ay, yb, ya, vol, oi in krows:
        if end_ts % 60 != 0 or end_ts <= op or end_ts > cl:
            continue
        d = by_ticker.setdefault(ticker, {"open_time": op, "close_time": cl, "strike": strike, "actual_yes": ay, "bars": {}})
        d["bars"][end_ts] = (yb, ya, vol, oi)

    val_cut = datetime(2026, 11, 6, tzinfo=timezone.utc).timestamp()
    test_cut = datetime(2026, 11, 13, tzinfo=timezone.utc).timestamp()
    idx_range_60 = names.index("price_5_range_60")

    X_list, meta_rows = [], []
    for ticker, info in sorted(by_ticker.items(), key=lambda kv: kv[1]["close_time"]):
        op, cl, strike, ay = info["open_time"], info["close_time"], info["strike"], info["actual_yes"]
        bars = info["bars"]
        for t in range(op + 60, cl - 179, 60):
            if t not in bars or (t + 120) not in bars or t not in okx_feats:
                continue
            yb, ya, vol, oi = bars[t]
            yb2, ya2, _, _ = bars[t + 120]
            if yb is None or ya is None or yb2 is None or ya2 is None:
                continue
            if not (0.001 <= yb < ya <= 0.999 and 0.001 <= yb2 < ya2 <= 0.999):
                continue
            vec = okx_feats[t]
            spot = cb_candles.get(t - 60)
            if spot is None or spot <= 0:
                continue

            nb = round(1.0 - ya, 4)
            na = round(1.0 - yb, 4)
            nb2 = round(1.0 - ya2, 4)
            prev_bar = bars.get(t - 60)
            chg_y60 = (yb - prev_bar[0]) if (prev_bar and prev_bar[0] is not None) else 0.0
            chg_n60 = (nb - round(1.0 - prev_bar[1], 4)) if (prev_bar and prev_bar[1] is not None) else 0.0

            recent_cb = [cb_candles[ts] for ts in range(t - 900, t, 60) if ts in cb_candles]
            rng60 = float(vec[idx_range_60])
            ana = compute_contract_analytics(
                spot=spot, spot_source="Coinbase 1m", strike=strike,
                remaining_s=float(cl - t), range_60s=rng60 if math.isfinite(rng60) and rng60 >= 0 else 0.0,
                recent_closes=recent_cb, tf_seconds=60, lean_side="",
                yes_ask=ya, no_ask=na, observed_integral=None,
            )
            fp = bisect_right(f_times, t) - 1
            f1h = funding[fp][1] if fp >= 0 else 0.0
            if not math.isfinite(f1h):
                f1h = 0.0
            mp = bisect_right(m_times, t) - 1
            mp_prev = bisect_right(m_times, t - 900) - 1
            oi_cur = metrics[m_times[mp]][0] if mp >= 0 else 0.0
            oi_pre = metrics[m_times[mp_prev]][0] if mp_prev >= 0 else 0.0
            oi_chg = math.log(oi_cur / oi_pre) if (oi_cur > 0 and oi_pre > 0 and math.isfinite(oi_cur) and math.isfinite(oi_pre)) else 0.0
            ls_rat = metrics[m_times[mp]][1] if mp >= 0 and math.isfinite(metrics[m_times[mp]][1]) else 1.0
            tk_rat = metrics[m_times[mp]][2] if mp >= 0 and math.isfinite(metrics[m_times[mp]][2]) else 1.0

            # Assign causal chronological partition (zero window splitting, 3h purge)
            label_end = t + 120
            if cl < val_cut and label_end < val_cut - EXT_PURGE_S:
                phase = "train"
            elif val_cut <= t and cl < test_cut and label_end < test_cut - EXT_PURGE_S:
                phase = "validation"
            elif t >= test_cut:
                phase = "external_test"
            else:
                continue

            if strike <= 0:
                continue
            spot_vec = vec[selected]
            extra = np.array([
                yb, ya, ya - yb, chg_y60,
                nb, na, na - nb, chg_n60,
                (cl - t) / 60.0,
                math.log(spot / strike) * 10000.0,
                float(ana.get("fair_yes_c", 50.0)),
                float(ana.get("yes_edge_c", 0.0)),
                float(ana.get("no_edge_c", 0.0)),
                math.log1p(max(0.0, vol)), math.log1p(max(0.0, oi)),
                f1h, oi_chg, ls_rat, tk_rat,
            ], dtype=float)
            X_list.append(np.concatenate([spot_vec, extra]))
            meta_rows.append({
                "decision_at": t,
                "close_time": cl,
                "ticker": ticker,
                "phase": phase,
                "quote": {"yes_bid": yb, "yes_ask": ya, "no_bid": nb, "no_ask": na},
                "exit_quote": {"yes_bid": yb2, "yes_ask": ya2, "no_bid": nb2},
                "contract_delta": [round(yb2 - yb, 4), round(nb2 - nb, 4)],
                "actual_yes": ay,
            })

    X_raw = np.asarray(X_list, dtype=float)
    ext_prob = class_probabilities(external_pre_oct_model["model"], X_raw[:, :len(selected)], 1.0)
    X_aug = np.column_stack([X_raw, ext_prob])
    extra_names = [
        "k_yes_bid", "k_yes_ask", "k_yes_spread", "k_yes_chg60",
        "k_no_bid", "k_no_ask", "k_no_spread", "k_no_chg60",
        "k_min_rem", "k_strike_dist_bps", "k_fair_yes_c", "k_yes_edge_c", "k_no_edge_c",
        "k_log_vol", "k_log_oi", "deribit_funding_1h", "bin_oi_chg_15m", "bin_top_ls", "bin_taker_ls",
        "external_p_down", "external_p_flat", "external_p_up",
    ]
    return {"X": X_aug, "rows": meta_rows, "feature_names": [names[i] for i in selected] + extra_names}


def simulate_kalshi_contracts(rows: list[dict], pred_delta: np.ndarray, *, slippage: float = 0.01, buffer: float = 0.02, budget: float = 10.0) -> dict:
    """Evaluate 120s Kalshi contract entries/exits using whole contracts, live fees, & spread caps."""
    opened, trades = set(), []
    for row, (dy, dn) in zip(rows, pred_delta):
        tkr = row["ticker"]
        if tkr in opened:
            continue
        q, ex = row["quote"], row["exit_quote"]
        candidates = []
        for side, pred in (("yes", dy), ("no", dn)):
            bid, ask = q[f"{side}_bid"], q[f"{side}_ask"]
            spread = ask - bid
            if spread > 0.05 or ask >= 0.90:
                continue
            qty = int(budget // ask)
            if qty < 1:
                continue
            p_dec = Decimal(str(round(ask, 4)))
            eff_cost = qty * ask + float(entry_fee(p_dec, qty, "kalshi_direct")) + qty * slippage
            # Conservative expected exit proceeds after exit fee + slippage
            est_exit_px = max(0.0, bid + pred)
            est_exit_dec = Decimal(str(round(min(0.999, max(0.001, est_exit_px)), 4)))
            est_net_unit = (est_exit_px - slippage - float(entry_fee(est_exit_dec, qty, "kalshi_direct")) / qty) - (eff_cost / qty)
            if est_net_unit >= buffer:
                candidates.append((est_net_unit, side, qty, ask, eff_cost))
        if not candidates:
            continue
        _, side, qty, ask, entry_cost = max(candidates)
        opened.add(tkr)
        exit_bid = ex[f"{side}_bid"]
        uneconomical = exit_bid - slippage <= 0.0
        if uneconomical:
            sell_proceeds = 0.0
        else:
            exit_dec = Decimal(str(round(exit_bid, 4)))
            sell_proceeds = max(0.0, qty * (exit_bid - slippage) - float(entry_fee(exit_dec, qty, "kalshi_direct")))
        settle_payout = qty * (1.0 if ((side == "yes" and row["actual_yes"] == 1) or (side == "no" and row["actual_yes"] == 0)) else 0.0)
        trades.append({
            "ticker": tkr,
            "side": side,
            "qty": qty,
            "entry_ask": ask,
            "exit_bid": exit_bid,
            "entry_cost": round(entry_cost, 4),
            "uneconomical": uneconomical,
            "early_exit_net": round(sell_proceeds - entry_cost, 4),
            "hold_to_settle_net": round(settle_payout - entry_cost, 4),
        })
    eco = [t for t in trades if not t["uneconomical"]]
    return {
        "entries": len(trades),
        "economical_sales": len(eco),
        "economical_net": round(sum(t["early_exit_net"] for t in eco), 2),
        "uneconomical_exits": len(trades) - len(eco),
        "early_exit_total_net": round(sum(t["early_exit_net"] for t in trades), 2),
        "early_exit_win_rate": round(sum(t["early_exit_net"] > 0 for t in trades) / len(trades), 4) if trades else None,
        "hold_settle_total_net": round(sum(t["hold_to_settle_net"] for t in trades), 2),
        "hold_settle_win_rate": round(sum(t["hold_to_settle_net"] > 0 for t in trades) / len(trades), 4) if trades else None,
    }


def train_models(run_dir: Path | None = None) -> dict:
    """Train & evaluate multi-source spot & contract models with strict chronological splits."""
    from threadpoolctl import threadpool_limits
    from scipy.optimize import minimize_scalar
    from scipy.special import softmax
    from sklearn.metrics import log_loss

    target_run = Path(run_dir or DEFAULT_RUN)
    if (target_run / "report.json").exists():
        raise RuntimeError(f"Output directory already scored: {target_run}")
    target_run.mkdir(parents=True, exist_ok=True)
    before = hashes(ROOT)

    local = joblib.load(BASELINE / "dataset.joblib")
    names, local_x, local_rows = local["feature_names"], local["X"], local["rows"]
    selected = shared_indices(names)

    # Load ALL external cached datasets (Tardis Coinbase + Binance PQ + OKX SWAP) sliced to shared 205 float32 cols
    def _load_shared(path: Path, default_src: str) -> dict:
        b = joblib.load(path)
        return {
            "date": b["date"],
            "source": b.get("source", default_src),
            "X_shared": b["X"][:, selected].astype(np.float32),
            "rows": b["rows"],
        }

    tardis_feats = [_load_shared(p, "tardis_coinbase") for p in sorted((TARDIS_CACHE / "features").glob("20*.joblib"))]
    multi_feats = [_load_shared(p, "external_multi") for p in sorted((MULTI_CACHE / "features").glob("*.joblib"))]

    pre_oct_blobs = []
    oct_val_blobs = []
    nov_test_blobs = []
    for b in tardis_feats + multi_feats:
        d = b["date"]
        if d < "2026-10-01":
            pre_oct_blobs.append(b)
        elif "2026-10-01" <= d <= "2026-10-30":
            oct_val_blobs.append(b)
        elif "2026-11-01" <= d <= "2026-11-23":
            nov_test_blobs.append(b)

    pre_oct_x = np.concatenate([b["X_shared"] for b in pre_oct_blobs])
    pre_oct_rows = [r for b in pre_oct_blobs for r in b["rows"]]
    assert max(r["spot_label_at"] for r in pre_oct_rows) < LOCAL_PRE_OCT_CUTOFF

    oct_val_x = np.concatenate([b["X_shared"] for b in oct_val_blobs])
    oct_val_rows = [r for b in oct_val_blobs for r in b["rows"]]
    assert max(r["spot_label_at"] for r in oct_val_rows) < EXT_TEST_START - EXT_PURGE_S

    nov_test_x = np.concatenate([b["X_shared"] for b in nov_test_blobs])
    nov_test_rows = [r for b in nov_test_blobs for r in b["rows"]]
    assert min(r["decision_at"] for r in nov_test_rows) >= EXT_TEST_START

    # All pre-local external data (strictly < 2026-11-24, leaving >=24h gap before local collection)
    all_ext_blobs = [b for b in (tardis_feats + multi_feats) if b["date"] <= "2026-11-23"]
    all_ext_x = np.concatenate([b["X_shared"] for b in all_ext_blobs])
    all_ext_rows = [r for b in all_ext_blobs for r in b["rows"]]

    ids = {ph: np.array([i for i, r in enumerate(local_rows) if r["phase"] == ph and r["spot_class"] is not None])
           for ph in ("train", "validation", "historical_test")}
    rows = {ph: [local_rows[i] for i in idx] for ph, idx in ids.items()}
    local_shared_x = {ph: local_x[ids[ph]][:, selected].astype(np.float32) for ph in ("train", "validation", "historical_test")}

    def _fit_spot(tr_x, tr_rows, va_x, va_rows, custom_weights=None):
        y = np.array([r["spot_class"] for r in tr_rows])
        vy = np.array([r["spot_class"] for r in va_rows])
        w = group_weights(tr_rows) if custom_weights is None else custom_weights
        model = fit_estimator(classifier("shallow_boosting"), tr_x, y, w)
        raw = class_probabilities(model, va_x)
        obj = lambda t: log_loss(vy, softmax(np.log(np.maximum(raw, 1e-12)) / t, axis=1), labels=[0, 1, 2], sample_weight=group_weights(va_rows))
        temp = float(minimize_scalar(obj, bounds=(1, 5), method="bounded").x)
        return dict(model=model, temperature=temp, indices=selected, train_rows=len(tr_rows), train_windows=len({r["close_time"] for r in tr_rows}))

    fitted = {}
    with threadpool_limits(limits=2):
        # 1. Local shared-feature control (local train -> local val)
        fitted["local_shared"] = _fit_spot(local_shared_x["train"], rows["train"], local_shared_x["validation"], rows["validation"])
        # 2. Pure Pre-October External (Tardis + PQ Binance + OKX June-Sep -> Oct 1-30 val) -> clean chronological test on Nov 1-23 + Dec 2-4
        fitted["external_pre_oct"] = _fit_spot(pre_oct_x, pre_oct_rows, oct_val_x, oct_val_rows)
        # 3. Pre-Local External (all archives <= Nov 23 -> local val Dec 1, zero local training)
        fitted["external_pre_local"] = _fit_spot(all_ext_x, all_ext_rows, local_shared_x["validation"], rows["validation"])
        # 4. Pooled Multi-Source (all external <= Nov 23 + local train, equal weight per 15m window -> local val)
        pooled_x = np.concatenate([all_ext_x, local_shared_x["train"]])
        pooled_rows = all_ext_rows + rows["train"]
        fitted["pooled_multisource"] = _fit_spot(pooled_x, pooled_rows, local_shared_x["validation"], rows["validation"])
        # 5. Pooled Domain-Balanced (50% weight external windows, 50% weight local Coinbase windows -> local val)
        w_ext = group_weights(all_ext_rows)
        w_ext = w_ext * (0.5 * len(pooled_rows) / w_ext.sum())
        w_loc = group_weights(rows["train"])
        w_loc = w_loc * (0.5 * len(pooled_rows) / w_loc.sum())
        fitted["pooled_balanced"] = _fit_spot(pooled_x, pooled_rows, local_shared_x["validation"], rows["validation"], custom_weights=np.concatenate([w_ext, w_loc]))

        report = {
            "run_dir": str(target_run),
            "created_at": time.time(),
            "data_summary": {
                "tardis_coinbase_rows": sum(len(b["rows"]) for b in tardis_feats),
                "binance_pq_rows": sum(len(b["rows"]) for b in multi_feats if b["source"] == "binance_futures_pq"),
                "okx_swap_rows": sum(len(b["rows"]) for b in multi_feats if b["source"] == "okx_btc_usd_swap"),
                "pre_oct_train_rows": len(pre_oct_rows),
                "oct_val_rows": len(oct_val_rows),
                "nov_untouched_test_rows": len(nov_test_rows),
                "all_ext_pre_local_rows": len(all_ext_rows),
                "local_train_rows": len(rows["train"]),
                "local_test_rows": len(rows["historical_test"]),
            },
            "spot_local_historical_test": {},
            "spot_nov_untouched_external_test": {},
            "local_comparisons": {},
            "robinhood_contract_local_test": {},
            "kalshi_contract_experiment": {},
        }

        # Evaluate local historical test (Dec 2-4) apples-to-apples
        local_preds = {}
        for name in ("local_shared", "external_pre_oct", "external_pre_local", "pooled_multisource", "pooled_balanced"):
            spec = fitted[name]
            p = class_probabilities(spec["model"], local_shared_x["historical_test"], spec["temperature"])
            local_preds[name] = p
            m = class_metrics(rows["historical_test"], p)
            m["early_alarms"] = {k: v for k, v in early_alarms(rows["historical_test"], p).items() if k != "rows"}
            m["train_rows"] = spec["train_rows"]
            m["temperature"] = spec["temperature"]
            report["spot_local_historical_test"][name] = m
            if name != "local_shared":
                report["local_comparisons"][f"{name}_vs_local_shared"] = paired_day_interval(
                    rows["historical_test"], local_preds["local_shared"], p
                )

        # Evaluate untouched Nov 1-23 external test using strictly pre-Oct model!
        spec_pre = fitted["external_pre_oct"]
        nov_p = class_probabilities(spec_pre["model"], nov_test_x, spec_pre["temperature"])
        m_nov = class_metrics(nov_test_rows, nov_p)
        m_nov["early_alarms"] = {k: v for k, v in early_alarms(nov_test_rows, nov_p).items() if k != "rows"}
        report["spot_nov_untouched_external_test"]["external_pre_oct"] = m_nov
        y_tr = np.array([r["spot_class"] for r in pre_oct_rows])
        maj = int(np.argmax(np.bincount(y_tr, minlength=3)))
        y_nov = np.array([r["spot_class"] for r in nov_test_rows])
        report["spot_nov_untouched_external_test"]["majority_class"] = CLASSES[maj]
        report["spot_nov_untouched_external_test"]["majority_accuracy"] = float(np.average(y_nov == maj, weights=group_weights(nov_test_rows)))

        # Release large spot matrices before building & fitting Kalshi contract experiment
        del pre_oct_x, oct_val_x, all_ext_x, pooled_x, nov_test_x, tardis_feats, multi_feats

        # Original Robinhood contract bot augmented with uncalibrated (temp=1.0) multi-source external_pre_oct probs
        ext_prob_local = class_probabilities(spec_pre["model"], local_x[:, selected].astype(np.float32), 1.0)
        aug_local_x = np.column_stack([local_x, ext_prob_local])
        cids = {ph: np.array([i for i, r in enumerate(local_rows) if r["phase"] == ph and r["contract_delta"] is not None])
                for ph in ("train", "validation", "historical_test")}
        reg_tr_rows = [local_rows[i] for i in cids["train"]]
        truth = np.array([r["contract_delta"] for r in reg_tr_rows])
        rh_models = [fit_estimator(regressor("shallow_boosting"), aug_local_x[cids["train"]], truth[:, s], group_weights(reg_tr_rows)) for s in (0, 1)]
        for ph in ("validation", "historical_test"):
            kr = [local_rows[i] for i in cids[ph]]
            delta = np.column_stack([m.predict(aug_local_x[cids[ph]]) for m in rh_models])
            rm = regression_metrics(kr, delta)
            el_ids = np.array([i for i, r in enumerate(local_rows) if r["phase"] == ph and r["contract_eligible"]])
            el_rows = [local_rows[i] for i in el_ids]
            all_d = np.column_stack([m.predict(aug_local_x[el_ids]) for m in rh_models])
            for delay in (5, 15):
                sim = trade_simulation(el_rows, all_d, delay)
                trades = sim.pop("trades")
                eco = [t for t in trades if t["state"] == "closed"]
                une = [t for t in trades if t["state"] == "uneconomical_exit_zero_recovery"]
                sim.update(economical_sales=len(eco), economical_net=round(sum(t["net"] for t in eco), 4),
                           uneconomical_exits=len(une), zero_recovery_assumed_loss=round(sum(t["lower_net"] for t in une), 4))
                rm[f"simulation_delay_{delay}"] = sim
            report["robinhood_contract_local_test"][ph] = rm

        # New Track 2: Real Kalshi Oct 5 - Nov 23 Contract Experiment (~4,700 contracts)
        kds = build_kalshi_contract_dataset(spec_pre, names, selected)
        joblib.dump(kds, MULTI_CACHE / "kalshi_contract_dataset.joblib", compress=3)
        kx, krows = kds["X"], kds["rows"]
        kids = {ph: np.array([i for i, r in enumerate(krows) if r["phase"] == ph]) for ph in ("train", "validation", "external_test")}
        k_tr_rows = [krows[i] for i in kids["train"]]
        k_truth = np.array([r["contract_delta"] for r in k_tr_rows])
        k_models = [fit_estimator(regressor("shallow_boosting"), kx[kids["train"]], k_truth[:, s], group_weights(k_tr_rows)) for s in (0, 1)]
        for ph in ("validation", "external_test"):
            pr = [krows[i] for i in kids[ph]]
            pd = np.column_stack([m.predict(kx[kids[ph]]) for m in k_models])
            km = regression_metrics(pr, pd)
            km["simulation"] = simulate_kalshi_contracts(pr, pd)
            report["kalshi_contract_experiment"][ph] = km

        # Save model bundle & check serialization reload + protected hashes
        bundle = {
            "schema": "btc15-multisource-v1",
            "spot_models": fitted,
            "rh_contract_models": rh_models,
            "kalshi_contract_models": k_models,
            "kalshi_feature_names": kds["feature_names"],
        }
        joblib.dump(bundle, target_run / "models.joblib", compress=3)
        reloaded = joblib.load(target_run / "models.joblib")
        check = class_probabilities(reloaded["spot_models"]["pooled_multisource"]["model"], local_shared_x["historical_test"][:10], reloaded["spot_models"]["pooled_multisource"]["temperature"])
        np.testing.assert_allclose(check, local_preds["pooled_multisource"][:10], rtol=0, atol=1e-12)

    report["protected_files_unchanged"] = hashes(ROOT) == before
    if not report["protected_files_unchanged"]:
        raise RuntimeError("Protected files changed!")
    report["model_reload_verified"] = True
    write_json(target_run / "report.json", report)
    print(json.dumps({
        "data_summary": report["data_summary"],
        "spot_local_historical_test": {k: {kk: v[kk] for kk in ("accuracy", "log_loss", "brier", "direction_accuracy_on_nonflat", "train_rows")} for k, v in report["spot_local_historical_test"].items()},
        "spot_nov_untouched_external_test": report["spot_nov_untouched_external_test"],
        "robinhood_contract_local_test": report["robinhood_contract_local_test"]["historical_test"],
        "kalshi_contract_experiment": report["kalshi_contract_experiment"],
    }, indent=2), flush=True)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("download", "features", "train", "all"))
    parser.add_argument("--run", default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.stage in ("download", "all"):
        download_all()
    if args.stage in ("features", "all"):
        build_features(force=args.force)
    if args.stage in ("train", "all"):
        train_models(run_dir=Path(args.run) if args.run else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
