"""Public, GET-only data access and a resumable local SQLite cache."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import requests

KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
COINBASE_BASE = "https://api.exchange.coinbase.com"
BITSTAMP_BASE = "https://www.bitstamp.net"
BITFINEX_BASE = "https://api-pub.bitfinex.com"
SERIES = "KXBTC15M"


class CandleDataPending(ValueError):
    """An expected completed price bar has not arrived; never fill it artificially."""


def timestamp(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Expected a timestamp with an explicit timezone")
    return int(parsed.timestamp())


def iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Candle:
    time: int  # Opening timestamp; its close is only known at time + 60.
    open: float
    high: float
    low: float
    close: float
    volume: float

    def validate(self) -> None:
        prices = (self.open, self.high, self.low, self.close)
        if self.time % 60 or any(not math.isfinite(p) or p <= 0 for p in prices):
            raise ValueError("Invalid one-minute candle")
        if not math.isfinite(self.volume) or self.volume < 0:
            raise ValueError("Invalid candle volume")
        if self.low > min(prices) or self.high < max(prices):
            raise ValueError("Invalid candle price range")


def market_window(market: dict) -> tuple[int, int, float]:
    """Fail closed if the reference market's duration or settlement rule changes."""
    if market.get("provider") == "polymarket_us":
        from .polymarket_us import PREFIX, validated_window
        raw = market["raw_market"]
        if market.get("ticker") != PREFIX+raw["slug"]:
            raise ValueError("Polymarket contract identity mismatch")
        return validated_window(raw)
    if not str(market.get("ticker", "")).startswith(SERIES + "-"):
        raise ValueError("Not a KXBTC15M reference contract")
    end = timestamp(market["close_time"])
    start = timestamp(market["open_time"])
    rules = str(market.get("rules_primary", ""))
    if end - start != 900 or end % 60:
        raise ValueError("Reference contract does not have a 15-minute trading window")
    if "CF Benchmarks" not in rules or "BRTI" not in rules or "sixty seconds" not in rules:
        raise ValueError("Unrecognized settlement rules; inspect the contract before continuing")
    if market.get("strike_type") != "greater_or_equal":
        raise ValueError("Expected an at-or-above contract (ties resolve Yes)")
    strike = float(market["floor_strike"])
    if not math.isfinite(strike) or strike <= 0:
        raise ValueError("Target price has not been published")
    return start, end, strike


@dataclass(frozen=True)
class PublicReply:
    payload: dict | list
    received_at: float
    server_time: float | None


class PublicClient:
    """Only public market-data GETs. This class has no account or order methods."""

    def __init__(self, retries: int = 3, timeout: float = 15, history_path: Path | None = None, provider_schedule_path=None):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "btc15-local-research/0.1"})
        self.retries = retries
        self.timeout = timeout
        self.history_path = history_path
        self.provider_schedule_path = provider_schedule_path
        self._polymarket_client = None
        self._context = None
        self._context_attempts = {}
        self._exchange_status_checked = -1e9
        self._exchange_status = None

    def exchange_status(self):
        """Public trading availability, checked at most every 30 seconds."""
        now = time.monotonic()
        if now - self._exchange_status_checked >= 30:
            self._exchange_status_checked = now
            self._exchange_status = None
            try:
                payload = self.get(KALSHI_BASE, "/exchange/status").payload
                if (isinstance(payload, dict) and isinstance(payload.get("trading_active"), bool)
                        and isinstance(payload.get("exchange_active"), bool)):
                    self._exchange_status = payload
            except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError):
                pass  # Unknown status cannot be presented as a confirmed pause.
        return self._exchange_status

    def get(self, base: str, path: str, params: dict | None = None) -> PublicReply:
        if base not in (KALSHI_BASE, COINBASE_BASE, BITSTAMP_BASE, BITFINEX_BASE):
            raise ValueError("Unrecognized public data host")
        error: Exception | None = None
        for attempt in range(self.retries):
            try:
                response = self.session.get(base + path, params=params, timeout=self.timeout)
                response.raise_for_status()
                payload = response.json()
                received_at = time.time()
                server_time = None
                if response.headers.get("Date"):
                    try:
                        date = parsedate_to_datetime(response.headers["Date"]).timestamp()
                        age = float(response.headers.get("Age", 0))
                        if not math.isfinite(age) or age < 0:
                            raise ValueError("Invalid cache age")
                        # Account for both origin Date and cache residence time;
                        # don't subtract Age twice from an old origin Date.
                        server_time = min(date, received_at - age)
                    except (ValueError, TypeError, OverflowError):
                        server_time = None
                return PublicReply(payload, received_at, server_time)
            except (requests.RequestException, ValueError) as exc:
                error = exc
                if isinstance(exc, requests.HTTPError):
                    status = exc.response.status_code if exc.response is not None else 0
                    if status < 500 and status != 429:
                        raise
                if attempt + 1 < self.retries:
                    time.sleep(min(2 ** attempt, 4))
        raise RuntimeError(f"Public data request failed: {error}") from error

    def settled_markets(self, since: int, until: int):
        cutoff = timestamp(self.get(KALSHI_BASE, "/historical/cutoff").payload["market_settled_ts"])
        routes = [("/markets", {"series_ticker": SERIES, "limit": 1000,
                               "min_close_ts": since, "max_close_ts": until})]
        if since < cutoff:
            # Archive time filters are not documented. Walk every series page,
            # filter locally, and never assume that pagination is date-sorted.
            routes.append(("/historical/markets", {"series_ticker": SERIES, "limit": 1000}))
        outcomes = {}
        for path, params in routes:
            cursors: set[str] = set()
            while True:
                payload = self.get(KALSHI_BASE, path, params).payload
                for market in payload["markets"]:
                    if (market.get("status") not in ("finalized", "settled")
                            or market.get("result") not in ("yes", "no")
                            or market.get("is_provisional", False)
                            or not since <= timestamp(market["close_time"]) <= until):
                        continue
                    ticker = market["ticker"]
                    if ticker in outcomes and outcomes[ticker]["result"] != market["result"]:
                        raise ValueError("Conflicting official outcomes across live and archive data")
                    outcomes.setdefault(ticker, market)
                cursor = payload.get("cursor", "")
                if not cursor:
                    break
                if cursor in cursors:
                    raise RuntimeError("Market pagination repeated a cursor; retry the fetch")
                cursors.add(cursor)
                params["cursor"] = cursor
        yield from sorted(outcomes.values(), key=lambda m: timestamp(m["close_time"]))

    def open_markets(self) -> list[dict]:
        from .polymarket_us import temporary_schedule
        temporary = temporary_schedule(self.provider_schedule_path, time.time())
        if temporary:
            markets = self.polymarket_client().open_markets(time.time())
            for market in markets:
                market["provider_entry_deadline"] = temporary["deadline"]
            return markets
        reply = self.get(KALSHI_BASE, "/markets", {
            "series_ticker": SERIES, "status": "open", "limit": 1000,
        })
        return reply.payload["markets"]

    def market(self, ticker: str) -> dict:
        if ticker.startswith("PMUS:"):
            return self.polymarket_client().market(ticker)
        path = "/markets/" + quote(ticker, safe="")
        try:
            return self.get(KALSHI_BASE, path).payload["market"]
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise
            return self.get(KALSHI_BASE, "/historical" + path).payload["market"]

    def book(self, ticker: str) -> PublicReply:
        if ticker.startswith("PMUS:"):
            from .polymarket_us import temporary_schedule
            temporary = temporary_schedule(self.provider_schedule_path, time.time())
            if not temporary:
                raise ValueError("Temporary Polymarket entry period has ended")
            reply = self.polymarket_client().book(ticker)
            reply.payload["quote_provenance"]["valid_until"] = temporary["deadline"]
            return reply
        return self.get(KALSHI_BASE, "/markets/" + quote(ticker, safe="") + "/orderbook",
                        {"depth": 5})

    def polymarket_client(self):
        if self._polymarket_client is None:
            from .polymarket_us import PolymarketUS
            self._polymarket_client = PolymarketUS()
        return self._polymarket_client

    def candles(self, start: int, end: int) -> list[Candle]:
        if start % 60 or end % 60 or not 0 < end - start <= 300 * 60:
            raise ValueError("Request 1-300 aligned minutes at a time")
        payload = self.get(COINBASE_BASE, "/products/BTC-USD/candles", {
            "granularity": 60, "start": iso(start), "end": iso(end),
        }).payload
        if not isinstance(payload, list):
            raise ValueError("Unexpected Coinbase candle response")
        result = {}
        now = time.time()
        for row in payload:
            candle = Candle(int(row[0]), float(row[3]), float(row[2]), float(row[1]),
                            float(row[4]), float(row[5]))
            candle.validate()
            if start <= candle.time < end and candle.time + 60 <= now:
                result[candle.time] = candle
        return sorted(result.values(), key=lambda c: c.time)

    def context_candles(self, start: int, end: int) -> list[Candle]:
        """Warm a rolling live buffer before decision time; fetch only gaps.

        History seeds the buffer locally. Completed bars are fetched in bounded
        public API requests, and a missing bar remains missing rather than filled.
        """
        if start % 60 or end % 60 or not 0 < end - start <= 28 * 3600:
            raise ValueError("Invalid live context range")
        if self._context is None:
            self._context = {}
            if self.history_path is not None and self.history_path.exists():
                history = History(self.history_path)
                try:
                    self._context.update(history.candles(start, end))
                finally:
                    history.db.close()
        self._context = {t: c for t, c in self._context.items() if start - 3 * 3600 <= t < end}
        missing = [t for t in range(start, end, 60) if t not in self._context]
        chunks = []
        for t in missing:
            if chunks and t == chunks[-1][1] and t - chunks[-1][0] < 250 * 60:
                chunks[-1][1] += 60
            else:
                chunks.append([t, t + 60])
        now = time.monotonic()
        self._context_attempts = {key: at for key, at in self._context_attempts.items() if now - at < 30}
        for begin, finish in chunks:
            key = (begin, finish)
            # Retry a newly completed, delayed bar after 5 seconds. Old missing
            # history is retried less frequently to avoid hammering public data.
            retry = 5 if finish >= end - 120 else 30
            if now - self._context_attempts.get(key, -1e9) < retry:
                continue
            self._context_attempts[key] = now
            for candle in self.candles(begin, finish):
                if begin <= candle.time < finish:
                    self._context[candle.time] = candle
        return [self._context[t] for t in range(start, end, 60) if t in self._context]


class History:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS candles (
                time INTEGER PRIMARY KEY, open REAL, high REAL, low REAL,
                close REAL, volume REAL
            );
            CREATE TABLE IF NOT EXISTS markets (
                ticker TEXT PRIMARY KEY, close_time INTEGER NOT NULL, raw TEXT NOT NULL
            );
        """)

    def put_candles(self, candles: list[Candle]) -> None:
        for candle in candles:
            candle.validate()
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?)", [
                (c.time, c.open, c.high, c.low, c.close, c.volume) for c in candles
            ])

    def candles(self, start: int, end: int) -> dict[int, Candle]:
        return {r[0]: Candle(*r) for r in self.db.execute(
            "SELECT * FROM candles WHERE time >= ? AND time < ? ORDER BY time", (start, end))}

    def put_markets(self, markets: list[dict]) -> None:
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO markets VALUES (?,?,?)", [
                (m["ticker"], timestamp(m["close_time"]), json.dumps(m)) for m in markets
            ])

    def markets(self, start: int, end: int) -> list[dict]:
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT raw FROM markets WHERE close_time >= ? AND close_time <= ? ORDER BY close_time",
            (start, end))]


def sync_history(history: History, client: PublicClient, days: int,
                 progress: Callable[[str], None] = print) -> dict:
    if not 1 <= days <= 730:
        raise ValueError("Fetch 1-730 days of verified live/archive outcomes")
    end = int(time.time()) // 60 * 60
    start = end - days * 86400
    progress(f"Fetching official {SERIES} outcomes for the last {days} days...")
    markets = list(client.settled_markets(start, end))
    history.put_markets(markets)
    if not markets:
        raise ValueError("No official outcomes returned; no proxy labels will be invented")
    from .timing import SUPPORTED_SECONDS
    # Reserve a full day plus alignment slack for completed 3-hour candles.
    first = min(timestamp(m["close_time"]) for m in markets) - max(SUPPORTED_SECONDS) - 27 * 3600
    last = max(timestamp(m["close_time"]) for m in markets) - min(SUPPORTED_SECONDS)
    first = first // 60 * 60
    chunks = list(range(first, last, 250 * 60))
    for i, cursor in enumerate(chunks):
        chunk_end = min(cursor + 250 * 60, last)
        have = history.candles(cursor, chunk_end)
        if len(have) != (chunk_end - cursor) // 60:
            history.put_candles(client.candles(cursor, chunk_end))
            time.sleep(0.12)  # Stay below Coinbase's public request limit.
        if i % 10 == 0 or i + 1 == len(chunks):
            progress(f"Coinbase minute history: {i + 1}/{len(chunks)} blocks (cached on disk)")
    return {"official_markets": len(markets), "since": iso(start), "until": iso(end),
            "first_available_close": min(m["close_time"] for m in markets),
            "last_available_close": max(m["close_time"] for m in markets)}
