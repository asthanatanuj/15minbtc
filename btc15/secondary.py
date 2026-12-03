"""Independent, public Bitstamp BTC/USD candles; never a settlement substitute."""

from __future__ import annotations

import time
from pathlib import Path

from .data import BITSTAMP_BASE, BITFINEX_BASE, Candle, History, PublicClient, timestamp
from .multiscale import LOOKBACK_SECONDS


class BitstampClient(PublicClient):
    def candles(self, start: int, end: int) -> list[Candle]:
        if start % 60 or end % 60 or not 0 < end - start <= 1000 * 60:
            raise ValueError("Request 1–1000 aligned Bitstamp minutes")
        payload = self.get(BITSTAMP_BASE, "/api/v2/ohlc/btcusd/", {
            "step": 60, "limit": (end - start) // 60, "start": start,
            "end": end - 1, "exclude_current_candle": "true"}).payload
        rows = payload.get("data", {}).get("ohlc")
        if not isinstance(rows, list):
            raise ValueError("Unrecognized Bitstamp OHLC schema")
        result = {}
        now = time.time()
        for row in rows:
            candle = Candle(int(row["timestamp"]), *(float(row[k]) for k in ("open", "high", "low", "close", "volume")))
            candle.validate()
            if start <= candle.time < end and candle.time + 60 <= now:
                result[candle.time] = candle
        return sorted(result.values(), key=lambda c: c.time)


class BitfinexClient(PublicClient):
    def candles(self, start: int, end: int) -> list[Candle]:
        if start % 60 or end % 60 or not 0 < end - start <= 10000 * 60:
            raise ValueError("Request 1–10000 aligned Bitfinex minutes")
        rows = self.get(BITFINEX_BASE, "/v2/candles/trade:1m:tBTCUSD/hist", {
            "start": start * 1000, "end": end * 1000 - 1, "limit": 10000, "sort": 1}).payload
        if not isinstance(rows, list) or (rows and not isinstance(rows[0], list)):
            raise ValueError("Unrecognized Bitfinex OHLC schema")
        result = {}
        for row in rows:
            candle = Candle(int(row[0]) // 1000, float(row[1]), float(row[3]), float(row[4]), float(row[2]), float(row[5]))
            candle.validate()
            if start <= candle.time < end and candle.time + 60 <= time.time():
                result[candle.time] = candle
        return sorted(result.values(), key=lambda c: c.time)


def sync_bitfinex(path: Path, markets: list[dict], progress=print):
    if not markets:
        raise ValueError("Fetch verified outcomes first")
    first = min(timestamp(m["close_time"]) for m in markets) - 900 - LOOKBACK_SECONDS
    last = max(timestamp(m["close_time"]) for m in markets) - 60
    history, client = History(path), BitfinexClient(timeout=15)
    history.db.execute("CREATE TABLE IF NOT EXISTS downloaded_ranges (start INTEGER, end INTEGER, PRIMARY KEY(start,end))")
    try:
        blocks = list(range(first, last, 10000 * 60))
        for i, start in enumerate(blocks):
            end = min(start + 10000 * 60, last)
            if not history.db.execute("SELECT 1 FROM downloaded_ranges WHERE start=? AND end=?", (start, end)).fetchone():
                history.put_candles(client.candles(start, end))
                with history.db:
                    history.db.execute("INSERT OR IGNORE INTO downloaded_ranges VALUES (?,?)", (start, end))
                time.sleep(2.1)  # Published rate limit: 30 requests/minute.
            if i % 5 == 0 or i + 1 == len(blocks):
                progress(f"Bitfinex independent history: {i + 1}/{len(blocks)} blocks")
        return {"source": "Bitfinex BTC/USD public OHLC", "cached_minute_bars": history.db.execute("SELECT COUNT(*) FROM candles").fetchone()[0]}
    finally:
        history.db.close()
        client.session.close()


def sync_bitstamp(path: Path, markets: list[dict], progress=print):
    if not markets:
        raise ValueError("Fetch official outcomes before downloading secondary prices")
    first = min(timestamp(m["close_time"]) for m in markets) - 900 - LOOKBACK_SECONDS
    last = max(timestamp(m["close_time"]) for m in markets) - 60
    history = History(path)
    client = BitstampClient(timeout=10)
    try:
        blocks = list(range(first, last, 900 * 60))
        for i, start in enumerate(blocks):
            end = min(start + 900 * 60, last)
            if len(history.candles(start, end)) != (end - start) // 60:
                history.put_candles(client.candles(start, end))
                time.sleep(.12)
            if i % 20 == 0 or i + 1 == len(blocks):
                progress(f"Bitstamp independent minute history: {i + 1}/{len(blocks)} blocks")
        count = history.db.execute("SELECT COUNT(*) FROM candles").fetchone()[0]
        return {"source": "Bitstamp BTC/USD public OHLC", "cached_minute_bars": count}
    finally:
        history.db.close()
        client.session.close()
