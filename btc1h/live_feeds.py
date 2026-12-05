"""Standalone live derivatives, options IV/skew, and equity/ETF context collector.

Writes ONLY to data/btc1h/live_context.sqlite3. Reads data/research.sqlite3 read-only.
Never touches active 15m config, models, or running collectors.
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
import urllib.parse

import requests

from . import DATA_DIR, ROOT

LIVE_DB_PATH = DATA_DIR / "live_context.sqlite3"
YAHOO_SYMBOLS = ("IBIT", "QQQ", "SPY", "MSTR", "COIN", "TLT", "DX-Y.NYB")
RETENTION_SECONDS = 14 * 86400


class LiveContextStore:
    def __init__(self, path: Path = LIVE_DB_PATH, *, readonly: bool = False):
        self.path = path
        if readonly:
            self.db = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=10.0)
            self.db.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15.0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS live_samples (
                source TEXT NOT NULL,
                sample_id TEXT NOT NULL,
                event_at REAL NOT NULL,
                available_at REAL NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (source, sample_id)
            );
            CREATE INDEX IF NOT EXISTS idx_ls_lookup ON live_samples(source, available_at, event_at);

            CREATE TABLE IF NOT EXISTS live_status (
                source TEXT PRIMARY KEY,
                checked_at REAL NOT NULL,
                state TEXT NOT NULL,
                detail TEXT
            );
            """
        )

    def put(self, source: str, sample_id: str | int, event_at: float, available_at: float, payload: dict) -> None:
        if not (math.isfinite(event_at) and math.isfinite(available_at)):
            raise ValueError("Non-finite timestamp")
        self.db.execute(
            "INSERT OR IGNORE INTO live_samples (source, sample_id, event_at, available_at, payload) VALUES (?, ?, ?, ?, ?)",
            (source, str(sample_id), event_at, available_at, json.dumps(payload, allow_nan=False)),
        )

    def set_status(self, source: str, state: str, detail: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO live_status VALUES (?, ?, ?, ?) ON CONFLICT(source) DO UPDATE SET checked_at=excluded.checked_at, state=excluded.state, detail=excluded.detail",
                (source, time.time(), state, detail[:300]),
            )

    def latest(self, source: str, as_of: float, max_age: float) -> dict | None:
        row = self.db.execute(
            "SELECT event_at, available_at, payload FROM live_samples WHERE source=? AND available_at<=? AND event_at<=? ORDER BY event_at DESC, available_at DESC LIMIT 1",
            (source, as_of, as_of),
        ).fetchone()
        if row is None or as_of - float(row["event_at"]) > max_age:
            return None
        return {"event_at": float(row["event_at"]), "available_at": float(row["available_at"]), "payload": json.loads(row["payload"])}

    def prune(self, now: float) -> None:
        cutoff = now - RETENTION_SECONDS
        with self.db:
            self.db.execute("DELETE FROM live_samples WHERE available_at < ?", (cutoff,))

    def close(self) -> None:
        self.db.close()


def parse_deribit_options_surface(summaries: list[dict], spot: float, now: float) -> dict | None:
    """Summarize ATM IV, 25-delta call/put skew, and put/call OI ratio from Deribit option book summaries."""
    if not summaries or spot <= 0 or not math.isfinite(spot):
        return None
    calls, puts = [], []
    put_oi = call_oi = 0.0
    for s in summaries:
        name = str(s.get("instrument_name") or "")
        parts = name.split("-")
        if len(parts) != 4:
            continue
        opt_type = parts[3]
        try:
            strike = float(parts[2])
        except ValueError:
            continue
        iv = s.get("mark_iv")
        oi = float(s.get("open_interest") or 0.0)
        if opt_type == "P":
            put_oi += max(oi, 0.0)
        elif opt_type == "C":
            call_oi += max(oi, 0.0)
        if iv is None or not math.isfinite(float(iv)) or float(iv) <= 0:
            continue
        rec = (abs(math.log(strike / spot)), strike / spot, float(iv), oi)
        if opt_type == "C":
            calls.append(rec)
        elif opt_type == "P":
            puts.append(rec)
    if not calls or not puts:
        return None
    calls.sort(key=lambda r: r[0])
    puts.sort(key=lambda r: r[0])
    atm_iv = 0.5 * (calls[0][2] + puts[0][2])
    # Proxy ~25d wings (~5% to ~12% OTM calls & puts)
    otm_calls = [c[2] for c in calls if 1.04 <= c[1] <= 1.15]
    otm_puts = [p[2] for p in puts if 0.85 <= p[1] <= 0.96]
    call_25d = float(sum(otm_calls[:4]) / min(len(otm_calls), 4)) if otm_calls else atm_iv
    put_25d = float(sum(otm_puts[:4]) / min(len(otm_puts), 4)) if otm_puts else atm_iv
    return {
        "as_of": now,
        "spot": spot,
        "atm_iv": atm_iv,
        "put_25d_iv": put_25d,
        "call_25d_iv": call_25d,
        "skew_25d": put_25d - call_25d,
        "put_call_oi_ratio": (put_oi / call_oi) if call_oi > 1e-6 else 1.0,
        "total_opt_oi_btc": put_oi + call_oi,
    }


class OkxWsStream(threading.Thread):
    """Low-latency OKX BTC-USDT-SWAP public WebSocket stream maintaining rolling 10/30/60s flow + L2 book."""

    def __init__(self, store_path: Path, stop: threading.Event):
        super().__init__(daemon=True, name="btc1h-okx-ws")
        self.store_path = store_path
        self.stop = stop
        self.trades: deque[tuple[float, float, int]] = deque(maxlen=4000)  # (ts, usd, side:+1/-1)
        self.lock = threading.Lock()
        self.latest_book: dict | None = None

    def snapshot_flow(self, now: float) -> dict:
        with self.lock:
            tr = list(self.trades)
            bk = dict(self.latest_book) if self.latest_book else {}
        out: dict[str, float] = dict(bk)
        for n in (10, 30, 60):
            cut = now - n
            buy = sell = cnt = 0.0
            for ts, usd, s in tr:
                if ts >= cut:
                    cnt += 1.0
                    if s > 0:
                        buy += usd
                    else:
                        sell += usd
            tot = buy + sell
            out[f"okx_flow_{n}s"] = (buy - sell) / tot if tot > 0 else 0.0
            out[f"okx_vol_usd_{n}s"] = tot
            out[f"okx_trades_{n}s"] = cnt
        return out

    def run(self) -> None:
        try:
            import websocket  # websocket-client if installed
        except Exception:
            return
        while not self.stop.is_set():
            try:
                ws = websocket.create_connection("wss://ws.okx.com:8443/ws/v5/public", timeout=10)
                sub = {
                    "op": "subscribe",
                    "args": [
                        {"channel": "trades", "instId": "BTC-USDT-SWAP"},
                        {"channel": "books5", "instId": "BTC-USDT-SWAP"},
                    ],
                }
                ws.send(json.dumps(sub))
                ws.settimeout(5.0)
                while not self.stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        ws.send("ping")
                        continue
                    if not raw or raw == "pong":
                        continue
                    msg = json.loads(raw)
                    ch = (msg.get("arg") or {}).get("channel")
                    data = msg.get("data") or []
                    now = time.time()
                    if ch == "trades":
                        with self.lock:
                            for d in data:
                                px = float(d["px"])
                                sz = float(d["sz"])
                                # OKX BTC-USDT-SWAP contract = 0.01 BTC
                                usd = px * sz * 0.01
                                side = 1 if d.get("side") == "buy" else -1
                                ts = float(d["ts"]) / 1000.0
                                self.trades.append((min(ts, now), usd, side))
                    elif ch == "books5" and data:
                        b = data[0]
                        bids = [(float(x[0]), float(x[1])) for x in b.get("bids", [])[:5]]
                        asks = [(float(x[0]), float(x[1])) for x in b.get("asks", [])[:5]]
                        if bids and asks and bids[0][0] < asks[0][0]:
                            mid = 0.5 * (bids[0][0] + asks[0][0])
                            bid_d = sum(px * sz * 0.01 for px, sz in bids)
                            ask_d = sum(px * sz * 0.01 for px, sz in asks)
                            imb = (bid_d - ask_d) / max(bid_d + ask_d, 1e-9)
                            with self.lock:
                                self.latest_book = {
                                    "okx_ws_mid": mid,
                                    "okx_ws_spread_bps": (asks[0][0] - bids[0][0]) / mid * 10000.0,
                                    "okx_ws_book_imb5": imb,
                                    "okx_ws_event_at": float(b.get("ts", now * 1000)) / 1000.0,
                                }
                ws.close()
            except Exception:
                self.stop.wait(2.0)


def collect_once(store: LiveContextStore, session: requests.Session, ws_stream: OkxWsStream | None = None) -> dict:
    """Perform one synchronous pass collecting OKX, Deribit, and Equity snapshots."""
    now = time.time()
    summary = {}

    # 1. OKX BTC-USDT-SWAP ticker + L2 depth + OI + funding + WS rolling flow
    try:
        tk = session.get("https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP", timeout=6).json()["data"][0]
        bid, ask = float(tk["bidPx"]), float(tk["askPx"])
        mid = 0.5 * (bid + ask)
        ts = float(tk["ts"]) / 1000.0
        payload = {
            "mid": mid,
            "spread_bps": (ask - bid) / mid * 10000.0,
            "last": float(tk["last"]),
            "vol_24h_ccy": float(tk["volCcy24h"]),
        }
        try:
            bk = session.get("https://www.okx.com/api/v5/market/books?instId=BTC-USDT-SWAP&sz=10", timeout=6).json()["data"][0]
            b_usd = sum(float(x[0]) * float(x[1]) * 0.01 for x in bk["bids"])
            a_usd = sum(float(x[0]) * float(x[1]) * 0.01 for x in bk["asks"])
            payload["book_imbalance_10"] = (b_usd - a_usd) / max(b_usd + a_usd, 1e-9)
        except Exception:
            pass
        try:
            oi = session.get("https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP", timeout=6).json()["data"][0]
            payload["oi_ccy"] = float(oi["oiCcy"])
            payload["oi_usd"] = float(oi["oiUsd"])
        except Exception:
            pass
        try:
            fr = session.get("https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP", timeout=6).json()["data"][0]
            payload["funding_rate"] = float(fr["fundingRate"])
            payload["next_funding_rate"] = float(fr.get("nextFundingRate") or fr["fundingRate"])
        except Exception:
            pass
        if ws_stream is not None:
            payload.update(ws_stream.snapshot_flow(now))
        with store.db:
            store.put("okx_perp", int(now * 10), min(ts, now), now, payload)
        store.set_status("okx_perp", "collecting", f"OKX SWAP mid={mid:.1f}")
        summary["okx_perp"] = round(mid, 2)
    except Exception as exc:
        store.set_status("okx_perp", "error", f"{type(exc).__name__}: {str(exc)[:180]}")

    # 2. Deribit BTC-PERPETUAL + DVOL + Options 25-delta skew
    try:
        dtk = session.get("https://www.deribit.com/api/v2/public/ticker?instrument_name=BTC-PERPETUAL", timeout=6).json()["result"]
        index_px = float(dtk["index_price"])
        mark_px = float(dtk["mark_price"])
        ts_d = float(dtk["timestamp"]) / 1000.0
        dv_resp = session.get(
            "https://www.deribit.com/api/v2/public/get_volatility_index_data",
            params={"currency": "BTC", "resolution": "3600", "start_timestamp": int((now - 7200) * 1000), "end_timestamp": int(now * 1000)},
            timeout=6,
        ).json()["result"]["data"]
        dvol_now = float(dv_resp[-1][4]) if dv_resp else None
        opts = session.get("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=BTC&kind=option", timeout=8).json()["result"]
        surf = parse_deribit_options_surface(opts, index_px, now) or {}
        d_payload = {
            "index_price": index_px,
            "mark_price": mark_px,
            "funding_1h": float(dtk.get("funding_8h") or 0.0) / 8.0,
            "open_interest_usd": float(dtk.get("open_interest") or 0.0),
            "dvol": dvol_now,
            **surf,
        }
        with store.db:
            store.put("deribit_live", int(now), min(ts_d, now), now, d_payload)
        store.set_status("deribit_live", "collecting", f"DVOL={dvol_now} skew25d={surf.get('skew_25d', 0):.2f}")
        summary["deribit_dvol"] = dvol_now
        summary["deribit_skew_25d"] = round(float(surf.get("skew_25d", 0.0)), 3)
    except Exception as exc:
        store.set_status("deribit_live", "error", f"{type(exc).__name__}: {str(exc)[:180]}")

    # 3. Equities / ETFs / Dollar via Yahoo Finance 5m & 1h recent bars
    eq_ok = 0
    for sym in YAHOO_SYMBOLS:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
            res = session.get(url, params={"interval": "5m", "range": "2d"}, timeout=8).json()["chart"]["result"][0]
            ts_list = res.get("timestamp", [])
            closes = res.get("indicators", {}).get("quote", [{}])[0].get("close", [])
            valid = [(int(t), float(c)) for t, c in zip(ts_list, closes) if t is not None and c is not None and int(t) + 300 <= now]
            if valid:
                last_t, last_c = valid[-1]
                prev_15 = next((c for t, c in reversed(valid) if t <= last_t - 900), valid[0][1])
                prev_60 = next((c for t, c in reversed(valid) if t <= last_t - 3600), valid[0][1])
                ret_15 = math.log(last_c / prev_15) * 10000.0 if prev_15 > 0 else 0.0
                ret_60 = math.log(last_c / prev_60) * 10000.0 if prev_60 > 0 else 0.0
                with store.db:
                    store.put(
                        f"equity_{sym}",
                        last_t,
                        float(last_t + 300),
                        now,
                        {"close": last_c, "ret_15m_bps": ret_15, "ret_60m_bps": ret_60, "bar_start": last_t},
                    )
                eq_ok += 1
        except Exception:
            continue
    store.set_status("equities_yahoo", "collecting" if eq_ok else "unavailable", f"Refreshed {eq_ok}/{len(YAHOO_SYMBOLS)} symbols")
    summary["equities_refreshed"] = eq_ok
    return summary


def run_loop(poll_seconds: float = 5.0, once: bool = False) -> None:
    store = LiveContextStore(LIVE_DB_PATH)
    session = requests.Session()
    session.headers.update({"User-Agent": "BTC1H-live-feed/1.0"})
    stop = threading.Event()
    ws = None if once else OkxWsStream(LIVE_DB_PATH, stop)
    if ws is not None:
        ws.start()
    next_prune = 0.0
    try:
        while not stop.is_set():
            began = time.time()
            res = collect_once(store, session, ws)
            if once:
                print(json.dumps(res, indent=2), flush=True)
                break
            if began >= next_prune:
                store.prune(began)
                next_prune = began + 3600.0
            stop.wait(max(0.5, poll_seconds - (time.time() - began)))
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        session.close()
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    args = parser.parse_args()
    run_loop(poll_seconds=args.poll_seconds, once=args.once)


if __name__ == "__main__":
    main()
