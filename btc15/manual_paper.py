"""Sub-second Kalshi live feed + isolated manual paper trading desk (/paper).

Strictly isolated from `data/paper.sqlite3`, `data/research.sqlite3`, `data/lead.sqlite3`,
`config.json`, and all automated collectors/executors. Stores manual paper desk state in
its own `data/manual_paper.sqlite3` database with a $300.00 starting budget and optional
cash deposits.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Callable, Optional

import websocket

from .brti import BrtiClient, WS as KALSHI_WS_URL
from .terminal_backtest import entry_fee
from .data import PublicClient, market_window, timestamp as parse_iso_ts
from .paper import Book, parse_book

UNITS = 10_000  # $1.00 = 10,000 units ($0.0001 resolution for sub-cent Kalshi ticks)
CENT_UNITS = 100
DEFAULT_START_DOLLARS = Decimal("300.00")
MAX_QUOTE_AGE_SECONDS = 2.5
DEFAULT_FEE_VENUE = "kalshi_direct"
WS_IDLE_REST_POLL_SECONDS = 0.40
METADATA_REFRESH_SECONDS = 2.0


def utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _to_units(val: Decimal | float | str) -> int:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return int((d * Decimal(UNITS)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _units_to_decimal(units: int) -> Decimal:
    return Decimal(units) / Decimal(UNITS)


def _units_to_dollars(units: int) -> float:
    return float(_units_to_decimal(units))


def _round_price(price: float) -> float:
    return round(float(price), 4)


class KalshiBookTracker:
    """Maintains L2 Kalshi WS orderbook state + ticker/REST top-of-book per active contract."""

    def __init__(self, ticker: str = ""):
        self.ticker = ticker
        self.yes_bids: dict[float, float] = {}
        self.no_bids: dict[float, float] = {}
        self.ob_loaded = False
        self.ob_ts_ms = 0
        self.ob_updated_at = 0.0
        self.last_seq: Optional[int] = None

        self.ticker_ts_ms = 0
        self.ticker_updated_at = 0.0
        self.last_price: Optional[float] = None
        self.volume: Optional[float] = None
        self.open_interest: Optional[float] = None
        self.ticker_quote: Optional[dict] = None

        self.rest_quote: Optional[dict] = None
        self.rest_updated_at = 0.0

        self.update_times: deque[float] = deque(maxlen=400)

    def reset(self, ticker: str) -> None:
        self.__init__(ticker=ticker)

    def _record_tick(self, now_ts: float) -> None:
        self.update_times.append(now_ts)

    @staticmethod
    def _parse_levels(raw_levels, *, divisor: float = 1.0) -> dict[float, float]:
        out: dict[float, float] = {}
        if not raw_levels:
            return out
        for row in raw_levels:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            price = _round_price(float(row[0]) / divisor)
            qty = float(row[1])
            if 0.0 < price < 1.0 and qty > 1e-9:
                out[price] = qty
        return out

    def apply_orderbook_snapshot(
        self,
        msg: dict,
        *,
        seq: Optional[int] = None,
        now_ts: float | None = None,
    ) -> dict:
        now = time.time() if now_ts is None else float(now_ts)
        mt = str(msg.get("market_ticker") or self.ticker)
        if self.ticker and mt != self.ticker:
            return {"ignored": True, "seq_gap": False}

        if "yes_dollars_fp" in msg or "no_dollars_fp" in msg:
            yes = self._parse_levels(msg.get("yes_dollars_fp"))
            no = self._parse_levels(msg.get("no_dollars_fp"))
        elif "yes_dollars" in msg or "no_dollars" in msg:
            yes = self._parse_levels(msg.get("yes_dollars"))
            no = self._parse_levels(msg.get("no_dollars"))
        else:
            yes = self._parse_levels(msg.get("yes"), divisor=100.0)
            no = self._parse_levels(msg.get("no"), divisor=100.0)

        self.yes_bids = yes
        self.no_bids = no
        self.ob_loaded = True
        self.ob_updated_at = now
        self.ob_ts_ms = int(msg.get("ts_ms") or round(now * 1000))
        self.last_seq = seq
        self._record_tick(now)
        return {"ignored": False, "seq_gap": False}

    def apply_orderbook_delta(
        self,
        msg: dict,
        *,
        seq: Optional[int] = None,
        now_ts: float | None = None,
    ) -> dict:
        now = time.time() if now_ts is None else float(now_ts)
        mt = str(msg.get("market_ticker") or self.ticker)
        if self.ticker and mt != self.ticker:
            return {"ignored": True, "seq_gap": False}

        seq_gap = (
            seq is not None
            and self.last_seq is not None
            and seq != self.last_seq + 1
        )
        if seq is not None:
            self.last_seq = seq

        if not self.ob_loaded:
            return {"ignored": True, "seq_gap": seq_gap}

        side = str(msg.get("side") or "").lower()
        if "price_dollars" in msg and msg["price_dollars"] is not None:
            price = _round_price(float(msg["price_dollars"]))
        elif "price" in msg and msg["price"] is not None:
            price = _round_price(float(msg["price"]) / 100.0)
        else:
            return {"ignored": True, "seq_gap": seq_gap}

        delta = float(msg.get("delta_fp") if msg.get("delta_fp") is not None else msg.get("delta", 0.0))
        book = self.yes_bids if side == "yes" else (self.no_bids if side == "no" else None)
        if book is None or not (0.0 < price < 1.0):
            return {"ignored": True, "seq_gap": seq_gap}

        new_qty = book.get(price, 0.0) + delta
        if new_qty <= 1e-9:
            book.pop(price, None)
        else:
            book[price] = round(new_qty, 4)

        self.ob_updated_at = now
        self.ob_ts_ms = int(msg.get("ts_ms") or round(now * 1000))
        self._record_tick(now)
        return {"ignored": False, "seq_gap": seq_gap}

    def apply_ticker(self, msg: dict, *, now_ts: float | None = None) -> dict:
        now = time.time() if now_ts is None else float(now_ts)
        mt = str(msg.get("market_ticker") or self.ticker)
        if self.ticker and mt != self.ticker:
            return {"ignored": True}

        if msg.get("price_dollars") is not None:
            self.last_price = _round_price(float(msg["price_dollars"]))
        if msg.get("volume_fp") is not None:
            self.volume = float(msg["volume_fp"])
        if msg.get("open_interest_fp") is not None:
            self.open_interest = float(msg["open_interest_fp"])

        yb_raw = msg.get("yes_bid_dollars")
        ya_raw = msg.get("yes_ask_dollars")
        yb = _round_price(float(yb_raw)) if yb_raw is not None else None
        ya = _round_price(float(ya_raw)) if ya_raw is not None else None
        yb_sz = float(msg["yes_bid_size_fp"]) if msg.get("yes_bid_size_fp") is not None else None
        ya_sz = float(msg["yes_ask_size_fp"]) if msg.get("yes_ask_size_fp") is not None else None

        self.ticker_ts_ms = int(msg.get("ts_ms") or round(now * 1000))
        self.ticker_updated_at = now
        if yb is not None and ya is not None:
            self.ticker_quote = {
                "yes_bid": yb,
                "yes_ask": ya,
                "no_bid": _round_price(1.0 - ya),
                "no_ask": _round_price(1.0 - yb),
                "yes_bid_size": yb_sz,
                "yes_ask_size": ya_sz,
                "no_bid_size": ya_sz,
                "no_ask_size": yb_sz,
            }
        self._record_tick(now)
        return {"ignored": False}

    def apply_rest_book(self, book: Book, *, fetched_at: float | None = None) -> None:
        now = time.time() if fetched_at is None else float(fetched_at)
        self.rest_updated_at = now
        self.rest_quote = {
            "yes_bid": _round_price(book.yes_bid) if book.yes_bid is not None else None,
            "yes_ask": _round_price(book.yes_ask) if book.yes_ask is not None else None,
            "no_bid": _round_price(book.no_bid) if book.no_bid is not None else None,
            "no_ask": _round_price(book.no_ask) if book.no_ask is not None else None,
            "yes_bid_size": book.no_ask_size,
            "yes_ask_size": book.yes_ask_size,
            "no_bid_size": book.yes_ask_size,
            "no_ask_size": book.no_ask_size,
        }
        self._record_tick(now)

    def _ob_top_quote(self) -> Optional[dict]:
        if not self.ob_loaded:
            return None
        yb = max(self.yes_bids) if self.yes_bids else None
        nb = max(self.no_bids) if self.no_bids else None
        yb_sz = self.yes_bids[yb] if yb is not None else None
        nb_sz = self.no_bids[nb] if nb is not None else None
        ya = _round_price(1.0 - nb) if nb is not None else None
        na = _round_price(1.0 - yb) if yb is not None else None
        return {
            "yes_bid": yb,
            "yes_ask": ya,
            "no_bid": nb,
            "no_ask": na,
            "yes_bid_size": yb_sz,
            "yes_ask_size": nb_sz,
            "no_bid_size": nb_sz,
            "no_ask_size": yb_sz,
        }

    def snapshot(self, *, now_ts: float | None = None) -> dict:
        now = time.time() if now_ts is None else float(now_ts)
        ob_q = self._ob_top_quote()
        ws_updated = max(self.ob_updated_at, self.ticker_updated_at)

        chosen = None
        source = "none"
        updated_at = 0.0

        # Pick freshest valid quote across L2 WS book, WS ticker, and REST snapshot.
        ws_q = None
        if ob_q is not None and self.ticker_quote is not None:
            ws_q = self.ticker_quote if self.ticker_ts_ms > self.ob_ts_ms + 25 else ob_q
        elif ob_q is not None:
            ws_q = ob_q
        elif self.ticker_quote is not None:
            ws_q = self.ticker_quote

        if ws_q is not None and (self.rest_quote is None or ws_updated >= self.rest_updated_at - 0.15):
            chosen = ws_q
            source = "kalshi_ws"
            updated_at = ws_updated
        elif self.rest_quote is not None:
            chosen = self.rest_quote
            source = "kalshi_rest"
            updated_at = self.rest_updated_at

        while self.update_times and now - self.update_times[0] > 5.0:
            self.update_times.popleft()
        updates_per_sec = round(len(self.update_times) / 5.0, 2)

        age_ms = round(max(0.0, (now - updated_at) * 1000.0), 1) if updated_at > 0 else None
        stale = age_ms is None or (age_ms / 1000.0) > MAX_QUOTE_AGE_SECONDS

        out = {
            "ticker": self.ticker,
            "source": source,
            "updated_at": updated_at if updated_at > 0 else None,
            "age_ms": age_ms,
            "stale": stale,
            "updates_per_sec": updates_per_sec,
            "last_price": self.last_price,
            "volume": self.volume,
            "open_interest": self.open_interest,
            "yes_bid": None,
            "yes_ask": None,
            "no_bid": None,
            "no_ask": None,
            "yes_bid_size": None,
            "yes_ask_size": None,
            "no_bid_size": None,
            "no_ask_size": None,
        }
        if chosen is not None:
            out.update(chosen)
        return out


@dataclass(frozen=True)
class ContractMeta:
    ticker: str
    open_time: int
    close_time: int
    strike: float
    title: str


def select_active_contract(markets: list[dict], *, now_ts: float | None = None) -> Optional[ContractMeta]:
    """Select active 15m KXBTC15M contract using verified rules (`market_window`)."""
    now = time.time() if now_ts is None else float(now_ts)
    valid: list[ContractMeta] = []
    for m in markets:
        try:
            open_time, close_time, strike = market_window(m)
        except Exception:
            continue
        if close_time <= now:
            continue
        valid.append(
            ContractMeta(
                ticker=str(m["ticker"]),
                open_time=open_time,
                close_time=close_time,
                strike=float(strike),
                title=str(m.get("title") or m["ticker"]),
            )
        )
    if not valid:
        return None
    live = [c for c in valid if c.open_time <= now < c.close_time]
    if live:
        return min(live, key=lambda c: c.close_time)
    return min(valid, key=lambda c: c.close_time)


class ManualPaperLedger:
    """Isolated SQLite ledger for manual paper trades starting with a $300.00 budget."""

    def __init__(
        self,
        db_path: Path,
        *,
        initial_cash: Decimal = DEFAULT_START_DOLLARS,
        fee_venue: str = DEFAULT_FEE_VENUE,
    ):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initial_units = _to_units(initial_cash)
        self.fee_venue = fee_venue
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _init_schema(self) -> None:
        now = utc_iso()
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cash_units INTEGER NOT NULL,
                    total_deposited_units INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manual_positions (
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    cost_units INTEGER NOT NULL,
                    entry_fees_units INTEGER NOT NULL,
                    strike REAL,
                    close_time INTEGER,
                    opened_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ticker, side)
                );
                CREATE TABLE IF NOT EXISTS manual_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    price_units INTEGER NOT NULL,
                    gross_units INTEGER NOT NULL,
                    fee_units INTEGER NOT NULL,
                    realized_pnl_units INTEGER,
                    quote_source TEXT,
                    quote_age_ms REAL,
                    strike REAL,
                    close_time INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cash_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    amount_units INTEGER NOT NULL,
                    note TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            row = self._db.execute("SELECT id FROM account WHERE id = 1").fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO account (id, cash_units, total_deposited_units, created_at, updated_at) VALUES (1,?,?,?,?)",
                    (self.initial_units, self.initial_units, now, now),
                )
                self._db.execute(
                    "INSERT INTO cash_events (event_type, amount_units, note, created_at) VALUES (?,?,?,?)",
                    ("INITIAL_BUDGET", self.initial_units, "Starting paper trading budget", now),
                )

    def _fee_units(self, price_decimal: Decimal, qty: int) -> int:
        fee = entry_fee(price_decimal, qty, self.fee_venue)
        return _to_units(fee)

    def deposit(self, amount_dollars: float | Decimal | str, *, note: str = "Manual cash top-up") -> dict:
        dec = Decimal(str(amount_dollars)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if dec < Decimal("1.00"):
            raise ValueError("Deposit must be at least $1.00")
        if dec > Decimal("1000000.00"):
            raise ValueError("Deposit cannot exceed $1,000,000.00 in a single top-up")
        units = _to_units(dec)
        now = utc_iso()
        with self._lock, self._db:
            self._db.execute(
                "UPDATE account SET cash_units = cash_units + ?, total_deposited_units = total_deposited_units + ?, updated_at = ? WHERE id = 1",
                (units, units, now),
            )
            self._db.execute(
                "INSERT INTO cash_events (event_type, amount_units, note, created_at) VALUES (?,?,?,?)",
                ("DEPOSIT", units, note, now),
            )
            acc = self._db.execute("SELECT cash_units, total_deposited_units FROM account WHERE id = 1").fetchone()
        return {
            "ok": True,
            "deposited": _units_to_dollars(units),
            "cash": _units_to_dollars(acc["cash_units"]),
            "total_deposited": _units_to_dollars(acc["total_deposited_units"]),
        }

    def reset_account(self) -> dict:
        now = utc_iso()
        with self._lock, self._db:
            self._db.execute("DELETE FROM manual_positions")
            self._db.execute("DELETE FROM manual_orders")
            self._db.execute("DELETE FROM cash_events")
            self._db.execute(
                "UPDATE account SET cash_units = ?, total_deposited_units = ?, updated_at = ? WHERE id = 1",
                (self.initial_units, self.initial_units, now),
            )
            self._db.execute(
                "INSERT INTO cash_events (event_type, amount_units, note, created_at) VALUES (?,?,?,?)",
                ("RESET", self.initial_units, "Account reset to initial $300.00 budget", now),
            )
        return {"ok": True, "cash": _units_to_dollars(self.initial_units)}

    def _validate_quote_for_action(self, quote: dict, ticker: str, side: str, *, is_buy: bool) -> tuple[Decimal, float]:
        if side not in ("yes", "no"):
            raise ValueError("Side must be 'yes' or 'no'")
        if not quote or quote.get("ticker") != ticker:
            raise ValueError(f"Live quote does not match active contract {ticker}")
        if quote.get("stale"):
            raise ValueError("Kalshi quote is stale (>2.5s); waiting for fresh tick")
        if is_buy:
            price = quote.get("yes_ask") if side == "yes" else quote.get("no_ask")
            depth = quote.get("yes_ask_size") if side == "yes" else quote.get("no_ask_size")
            label = "ask"
        else:
            price = quote.get("yes_bid") if side == "yes" else quote.get("no_bid")
            depth = quote.get("yes_bid_size") if side == "yes" else quote.get("no_bid_size")
            label = "bid"
        if price is None or not (0.0 < float(price) < 1.0):
            raise ValueError(f"No live {side.upper()} {label} available right now")
        if depth is None or float(depth) < 1.0:
            raise ValueError(f"Insufficient live book depth at {side.upper()} {label}")
        return Decimal(str(round(float(price), 4))), float(depth)

    def _max_qty_for_budget(self, price_dec: Decimal, budget_units: int, max_depth: int) -> int:
        if budget_units <= 0 or max_depth <= 0:
            return 0
        price_units = _to_units(price_dec)
        if price_units <= 0:
            return 0
        lo, hi = 1, min(max_depth, budget_units // price_units + 1)
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            total = mid * price_units + self._fee_units(price_dec, mid)
            if total <= budget_units:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    def buy(
        self,
        *,
        ticker: str,
        side: str,
        quote: dict,
        qty: Optional[int] = None,
        spend_dollars: Optional[float] = None,
        strike: Optional[float] = None,
        close_time: Optional[int] = None,
    ) -> dict:
        side = str(side).lower().strip()
        price_dec, depth = self._validate_quote_for_action(quote, ticker, side, is_buy=True)
        price_units = _to_units(price_dec)
        max_depth_int = int(math.floor(depth))
        now = utc_iso()

        with self._lock, self._db:
            acc = self._db.execute("SELECT cash_units FROM account WHERE id = 1").fetchone()
            cash_units = int(acc["cash_units"])

            if qty is not None:
                order_qty = int(qty)
                if order_qty < 1:
                    raise ValueError("Quantity must be at least 1 contract")
            elif spend_dollars is not None:
                spend_dec = Decimal(str(spend_dollars))
                if spend_dec <= 0:
                    raise ValueError("Spend amount must be positive")
                budget_units = min(cash_units, _to_units(spend_dec))
                order_qty = self._max_qty_for_budget(price_dec, budget_units, max_depth_int)
                if order_qty < 1:
                    raise ValueError("Insufficient cash or spend amount to buy 1 contract at live ask")
            else:
                raise ValueError("Provide either qty or spend_dollars")

            if order_qty > max_depth_int:
                raise ValueError(f"Requested {order_qty} exceeds live top-of-book ask depth ({max_depth_int})")

            gross_units = order_qty * price_units
            fee_units = self._fee_units(price_dec, order_qty)
            total_debit = gross_units + fee_units
            if total_debit > cash_units:
                raise ValueError(
                    f"Insufficient cash: need ${_units_to_dollars(total_debit):.2f}, have ${_units_to_dollars(cash_units):.2f}"
                )

            self._db.execute(
                "UPDATE account SET cash_units = cash_units - ?, updated_at = ? WHERE id = 1",
                (total_debit, now),
            )
            pos = self._db.execute(
                "SELECT qty, cost_units, entry_fees_units FROM manual_positions WHERE ticker = ? AND side = ?",
                (ticker, side),
            ).fetchone()
            if pos is None:
                self._db.execute(
                    """
                    INSERT INTO manual_positions (ticker, side, qty, cost_units, entry_fees_units, strike, close_time, opened_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (ticker, side, order_qty, gross_units, fee_units, strike, close_time, now, now),
                )
            else:
                self._db.execute(
                    """
                    UPDATE manual_positions
                    SET qty = qty + ?, cost_units = cost_units + ?, entry_fees_units = entry_fees_units + ?,
                        strike = COALESCE(strike, ?), close_time = COALESCE(close_time, ?), updated_at = ?
                    WHERE ticker = ? AND side = ?
                    """,
                    (order_qty, gross_units, fee_units, strike, close_time, now, ticker, side),
                )
            self._db.execute(
                """
                INSERT INTO manual_orders
                (action, ticker, side, qty, price_units, gross_units, fee_units, realized_pnl_units, quote_source, quote_age_ms, strike, close_time, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "BUY",
                    ticker,
                    side,
                    order_qty,
                    price_units,
                    gross_units,
                    fee_units,
                    None,
                    quote.get("source"),
                    quote.get("age_ms"),
                    strike,
                    close_time,
                    now,
                ),
            )
            new_cash = cash_units - total_debit

        return {
            "ok": True,
            "action": "BUY",
            "ticker": ticker,
            "side": side,
            "qty": order_qty,
            "price": float(price_dec),
            "gross": _units_to_dollars(gross_units),
            "fee": _units_to_dollars(fee_units),
            "total": _units_to_dollars(total_debit),
            "cash": _units_to_dollars(new_cash),
        }

    def sell(
        self,
        *,
        ticker: str,
        side: str,
        quote: dict,
        qty: Optional[int] = None,
    ) -> dict:
        side = str(side).lower().strip()
        price_dec, depth = self._validate_quote_for_action(quote, ticker, side, is_buy=False)
        price_units = _to_units(price_dec)
        max_depth_int = int(math.floor(depth))
        now = utc_iso()

        with self._lock, self._db:
            pos = self._db.execute(
                "SELECT qty, cost_units, entry_fees_units, strike, close_time FROM manual_positions WHERE ticker = ? AND side = ?",
                (ticker, side),
            ).fetchone()
            if pos is None or int(pos["qty"]) <= 0:
                raise ValueError(f"No open {side.upper()} position for {ticker}")

            held_qty = int(pos["qty"])
            sell_qty = held_qty if qty is None else int(qty)
            if sell_qty < 1 or sell_qty > held_qty:
                raise ValueError(f"Sell quantity must be between 1 and {held_qty}")
            if sell_qty > max_depth_int:
                raise ValueError(f"Sell qty {sell_qty} exceeds live top-of-book bid depth ({max_depth_int})")

            held_cost = int(pos["cost_units"])
            held_fees = int(pos["entry_fees_units"])
            alloc_cost = held_cost if sell_qty == held_qty else (held_cost * sell_qty) // held_qty
            alloc_entry_fee = held_fees if sell_qty == held_qty else (held_fees * sell_qty) // held_qty

            gross_proceeds = sell_qty * price_units
            exit_fee_units = self._fee_units(price_dec, sell_qty)
            net_credit = gross_proceeds - exit_fee_units
            realized_pnl_units = net_credit - alloc_cost - alloc_entry_fee

            self._db.execute(
                "UPDATE account SET cash_units = cash_units + ?, updated_at = ? WHERE id = 1",
                (net_credit, now),
            )
            if sell_qty == held_qty:
                self._db.execute(
                    "DELETE FROM manual_positions WHERE ticker = ? AND side = ?",
                    (ticker, side),
                )
            else:
                self._db.execute(
                    """
                    UPDATE manual_positions
                    SET qty = qty - ?, cost_units = cost_units - ?, entry_fees_units = entry_fees_units - ?, updated_at = ?
                    WHERE ticker = ? AND side = ?
                    """,
                    (sell_qty, alloc_cost, alloc_entry_fee, now, ticker, side),
                )

            self._db.execute(
                """
                INSERT INTO manual_orders
                (action, ticker, side, qty, price_units, gross_units, fee_units, realized_pnl_units, quote_source, quote_age_ms, strike, close_time, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "SELL",
                    ticker,
                    side,
                    sell_qty,
                    price_units,
                    gross_proceeds,
                    exit_fee_units,
                    realized_pnl_units,
                    quote.get("source"),
                    quote.get("age_ms"),
                    pos["strike"],
                    pos["close_time"],
                    now,
                ),
            )
            acc = self._db.execute("SELECT cash_units FROM account WHERE id = 1").fetchone()

        return {
            "ok": True,
            "action": "SELL",
            "ticker": ticker,
            "side": side,
            "qty": sell_qty,
            "price": float(price_dec),
            "gross": _units_to_dollars(gross_proceeds),
            "fee": _units_to_dollars(exit_fee_units),
            "realized_pnl": _units_to_dollars(realized_pnl_units),
            "cash": _units_to_dollars(int(acc["cash_units"])),
        }

    def settle_from_market(self, market: dict) -> list[dict]:
        """Settle any open positions for `ticker` strictly via official Kalshi outcome."""
        ticker = str(market.get("ticker") or "")
        status = str(market.get("status") or "").lower()
        result = str(market.get("result") or "").lower()
        if not ticker or status not in ("finalized", "settled"):
            return []
        if market.get("is_provisional") is True:
            return []
        if result not in ("yes", "no"):
            return []

        now = utc_iso()
        settled: list[dict] = []
        with self._lock, self._db:
            rows = self._db.execute(
                "SELECT ticker, side, qty, cost_units, entry_fees_units, strike, close_time FROM manual_positions WHERE ticker = ?",
                (ticker,),
            ).fetchall()
            if not rows:
                return []
            for row in rows:
                qty = int(row["qty"])
                side = str(row["side"])
                won = side == result
                payout_price_units = UNITS if won else 0
                payout_units = qty * payout_price_units
                realized_pnl_units = payout_units - int(row["cost_units"]) - int(row["entry_fees_units"])
                self._db.execute(
                    "UPDATE account SET cash_units = cash_units + ?, updated_at = ? WHERE id = 1",
                    (payout_units, now),
                )
                self._db.execute(
                    "DELETE FROM manual_positions WHERE ticker = ? AND side = ?",
                    (ticker, side),
                )
                self._db.execute(
                    """
                    INSERT INTO manual_orders
                    (action, ticker, side, qty, price_units, gross_units, fee_units, realized_pnl_units, quote_source, quote_age_ms, strike, close_time, created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        "SETTLE_WIN" if won else "SETTLE_LOSS",
                        ticker,
                        side,
                        qty,
                        payout_price_units,
                        payout_units,
                        0,
                        realized_pnl_units,
                        "kalshi_official",
                        0.0,
                        row["strike"],
                        row["close_time"],
                        now,
                    ),
                )
                settled.append(
                    {
                        "ticker": ticker,
                        "side": side,
                        "qty": qty,
                        "won": won,
                        "payout": _units_to_dollars(payout_units),
                        "realized_pnl": _units_to_dollars(realized_pnl_units),
                    }
                )
        return settled

    def open_position_tickers(self) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT ticker FROM manual_positions WHERE qty > 0").fetchall()
            return [str(r["ticker"]) for r in rows]

    def state_snapshot(self, *, live_quote: Optional[dict] = None, now_ts: float | None = None) -> dict:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            acc = self._db.execute(
                "SELECT cash_units, total_deposited_units, updated_at FROM account WHERE id = 1"
            ).fetchone()
            cash_units = int(acc["cash_units"])
            total_deposited_units = int(acc["total_deposited_units"])

            pos_rows = self._db.execute(
                "SELECT ticker, side, qty, cost_units, entry_fees_units, strike, close_time, opened_at FROM manual_positions WHERE qty > 0 ORDER BY opened_at DESC"
            ).fetchall()
            order_rows = self._db.execute(
                "SELECT id, action, ticker, side, qty, price_units, gross_units, fee_units, realized_pnl_units, quote_source, quote_age_ms, strike, close_time, created_at FROM manual_orders ORDER BY id DESC LIMIT 40"
            ).fetchall()
            cash_rows = self._db.execute(
                "SELECT id, event_type, amount_units, note, created_at FROM cash_events ORDER BY id DESC LIMIT 20"
            ).fetchall()
            agg = self._db.execute(
                """
                SELECT
                    COALESCE(SUM(realized_pnl_units), 0) AS realized_pnl_units,
                    SUM(CASE WHEN realized_pnl_units > 0 THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN realized_pnl_units <= 0 AND realized_pnl_units IS NOT NULL THEN 1 ELSE 0 END) AS losses
                FROM manual_orders
                WHERE realized_pnl_units IS NOT NULL
                """
            ).fetchone()

        open_positions = []
        open_market_value_units = 0
        unrealized_pnl_units = 0
        for row in pos_rows:
            qty = int(row["qty"])
            side = str(row["side"])
            cost_units = int(row["cost_units"])
            fee_units = int(row["entry_fees_units"])
            avg_price_units = round(cost_units / qty)

            live_bid = None
            live_bid_size = None
            can_sell = False
            if live_quote and live_quote.get("ticker") == row["ticker"]:
                live_bid = live_quote.get("yes_bid") if side == "yes" else live_quote.get("no_bid")
                live_bid_size = live_quote.get("yes_bid_size") if side == "yes" else live_quote.get("no_bid_size")
                can_sell = (
                    not live_quote.get("stale")
                    and live_bid is not None
                    and live_bid_size is not None
                    and float(live_bid_size) >= qty
                )

            if live_bid is not None:
                mark_value_units = qty * _to_units(Decimal(str(round(float(live_bid), 4))))
            else:
                mark_value_units = cost_units
            pos_unrl_units = mark_value_units - cost_units - fee_units
            open_market_value_units += mark_value_units
            unrealized_pnl_units += pos_unrl_units

            close_time = row["close_time"]
            rem_s = max(0.0, float(close_time) - now) if close_time else None
            open_positions.append(
                {
                    "ticker": row["ticker"],
                    "side": side,
                    "qty": qty,
                    "avg_price": _units_to_dollars(avg_price_units),
                    "cost": _units_to_dollars(cost_units),
                    "entry_fees": _units_to_dollars(fee_units),
                    "live_bid": live_bid,
                    "live_bid_size": live_bid_size,
                    "mark_value": _units_to_dollars(mark_value_units),
                    "unrealized_pnl": _units_to_dollars(pos_unrl_units),
                    "max_payout": float(qty),
                    "strike": row["strike"],
                    "close_time": close_time,
                    "remaining_s": round(rem_s, 1) if rem_s is not None else None,
                    "can_sell": can_sell,
                    "opened_at": row["opened_at"],
                }
            )

        realized_pnl_units = int(agg["realized_pnl_units"] or 0)
        equity_units = cash_units + open_market_value_units
        net_pnl_units = equity_units - total_deposited_units
        wins = int(agg["wins"] or 0)
        losses = int(agg["losses"] or 0)

        recent_orders = [
            {
                "id": int(r["id"]),
                "action": r["action"],
                "ticker": r["ticker"],
                "side": r["side"],
                "qty": int(r["qty"]),
                "price": _units_to_dollars(int(r["price_units"])),
                "gross": _units_to_dollars(int(r["gross_units"])),
                "fee": _units_to_dollars(int(r["fee_units"])),
                "realized_pnl": _units_to_dollars(int(r["realized_pnl_units"]))
                if r["realized_pnl_units"] is not None
                else None,
                "quote_source": r["quote_source"],
                "quote_age_ms": r["quote_age_ms"],
                "strike": r["strike"],
                "close_time": r["close_time"],
                "created_at": r["created_at"],
            }
            for r in order_rows
        ]
        cash_events = [
            {
                "id": int(r["id"]),
                "event_type": r["event_type"],
                "amount": _units_to_dollars(int(r["amount_units"])),
                "note": r["note"],
                "created_at": r["created_at"],
            }
            for r in cash_rows
        ]

        return {
            "account": {
                "cash": round(_units_to_dollars(cash_units), 4),
                "initial_budget": float(DEFAULT_START_DOLLARS),
                "total_deposited": round(_units_to_dollars(total_deposited_units), 2),
                "open_market_value": round(_units_to_dollars(open_market_value_units), 4),
                "equity": round(_units_to_dollars(equity_units), 4),
                "realized_pnl": round(_units_to_dollars(realized_pnl_units), 4),
                "unrealized_pnl": round(_units_to_dollars(unrealized_pnl_units), 4),
                "net_pnl": round(_units_to_dollars(net_pnl_units), 4),
                "wins": wins,
                "losses": losses,
                "closed_count": wins + losses,
                "updated_at": acc["updated_at"],
            },
            "open_positions": open_positions,
            "recent_orders": recent_orders,
            "cash_events": cash_events,
        }


class KalshiFastBookFeed:
    """Sub-second live Kalshi orderbook stream (authenticated WS + keep-alive REST sync)."""

    def __init__(
        self,
        root: Path,
        ledger: ManualPaperLedger,
        *,
        public_client: PublicClient | None = None,
        brti_client: BrtiClient | None = None,
        start_thread: bool = True,
    ):
        self.root = Path(root)
        self.ledger = ledger
        self.pub = public_client or PublicClient(timeout=2.5, retries=1)
        self.auth = brti_client if brti_client is not None else BrtiClient.configured(self.root)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.contract: Optional[ContractMeta] = None
        self.tracker = KalshiBookTracker()
        self.last_error: Optional[str] = None
        self.ws_connected = False
        self._last_meta_refresh = 0.0
        self._ws_thread: Optional[threading.Thread] = None
        if start_thread:
            self._ws_thread = threading.Thread(
                target=self._run_loop, name="kalshi-fast-book", daemon=True
            )
            self._ws_thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _refresh_contract_and_settle(self, now: float) -> Optional[ContractMeta]:
        markets = self.pub.open_markets()
        chosen = select_active_contract(markets, now_ts=now)
        settled_tickers = self.ledger.open_position_tickers()
        current_ticker = chosen.ticker if chosen else None

        for t in settled_tickers:
            if t == current_ticker:
                continue
            try:
                mkt = self.pub.market(t)
                self.ledger.settle_from_market(mkt)
            except Exception:
                pass

        with self._lock:
            prev_ticker = self.contract.ticker if self.contract else None
            self.contract = chosen
            if chosen and chosen.ticker != prev_ticker:
                self.tracker.reset(chosen.ticker)
        self._last_meta_refresh = now
        return chosen

    def _poll_rest_book(self, ticker: str) -> None:
        book = parse_book(self.pub.book(ticker))
        now = time.time()
        with self._lock:
            if self.contract and self.contract.ticker == ticker:
                self.tracker.apply_rest_book(book, fetched_at=now)
                self.last_error = None

    def _run_ws_session(self, ticker: str) -> None:
        assert self.auth is not None
        headers = [f"{k}: {v}" for k, v in self.auth.headers("/trade-api/ws/v2").items()]
        ws = websocket.create_connection(KALSHI_WS_URL, header=headers, timeout=4.0)
        try:
            ws.send(
                json.dumps(
                    {
                        "id": 1,
                        "cmd": "subscribe",
                        "params": {
                            "channels": ["ticker", "orderbook_delta"],
                            "market_tickers": [ticker],
                        },
                    }
                )
            )
            with self._lock:
                self.ws_connected = True
                self.last_error = None
            while not self._stop.is_set():
                now = time.time()
                if now - self._last_meta_refresh >= METADATA_REFRESH_SECONDS or (
                    self.contract and now >= self.contract.close_time
                ):
                    new_contract = self._refresh_contract_and_settle(now)
                    if not new_contract or new_contract.ticker != ticker:
                        return

                # Guarantee sub-second freshness if WS has been quiet >= 0.40s.
                with self._lock:
                    snap = self.tracker.snapshot(now_ts=now)
                if snap["age_ms"] is None or (snap["age_ms"] / 1000.0) >= WS_IDLE_REST_POLL_SECONDS:
                    try:
                        self._poll_rest_book(ticker)
                    except Exception:
                        pass

                ws.settimeout(0.30)
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not raw:
                    continue
                frame = json.loads(raw)
                ftype = frame.get("type")
                msg = frame.get("msg") or {}
                seq = frame.get("seq")
                recv_now = time.time()
                with self._lock:
                    if ftype == "orderbook_snapshot":
                        self.tracker.apply_orderbook_snapshot(msg, seq=seq, now_ts=recv_now)
                    elif ftype == "orderbook_delta":
                        res = self.tracker.apply_orderbook_delta(msg, seq=seq, now_ts=recv_now)
                        if res.get("seq_gap"):
                            return
                    elif ftype == "ticker":
                        self.tracker.apply_ticker(msg, now_ts=recv_now)
        finally:
            with self._lock:
                self.ws_connected = False
            try:
                ws.close()
            except Exception:
                pass

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                now = time.time()
                chosen = self._refresh_contract_and_settle(now)
                if chosen is None:
                    self._stop.wait(1.0)
                    continue
                try:
                    self._poll_rest_book(chosen.ticker)
                except Exception:
                    pass
                if self.auth is not None:
                    self._run_ws_session(chosen.ticker)
                else:
                    # Fallback REST keep-alive loop (~350ms cadence) when WS keys absent.
                    while not self._stop.is_set():
                        t0 = time.time()
                        if t0 - self._last_meta_refresh >= METADATA_REFRESH_SECONDS or t0 >= chosen.close_time:
                            break
                        self._poll_rest_book(chosen.ticker)
                        self._stop.wait(0.30)
            except Exception as exc:
                with self._lock:
                    self.ws_connected = False
                    self.last_error = f"{type(exc).__name__}: {exc}"
                self._stop.wait(0.50)

    def current_quote(self) -> dict:
        now = time.time()
        with self._lock:
            quote = self.tracker.snapshot(now_ts=now)
            meta = self.contract
            quote["ws_connected"] = self.ws_connected
            quote["feed_error"] = self.last_error
            if meta is not None:
                quote["strike"] = meta.strike
                quote["open_time"] = meta.open_time
                quote["close_time"] = meta.close_time
                quote["remaining_s"] = round(max(0.0, meta.close_time - now), 2)
                quote["title"] = meta.title
            else:
                quote["strike"] = None
                quote["open_time"] = None
                quote["close_time"] = None
                quote["remaining_s"] = None
                quote["title"] = None
        return quote

    def paper_state(self, *, chart_state: Optional[dict] = None) -> dict:
        now = time.time()
        quote = self.current_quote()
        ledger_state = self.ledger.state_snapshot(live_quote=quote, now_ts=now)
        spot = None
        spot_source = None
        fair_yes_c = None
        fair_no_c = None
        if chart_state:
            analytics = chart_state.get("analytics") or {}
            spot = analytics.get("spot") or (chart_state.get("oracle") or {}).get("price")
            spot_source = analytics.get("spot_source")
            fair_yes_c = analytics.get("fair_yes_c")
            fair_no_c = analytics.get("fair_no_c")
        return {
            "server_ts": now,
            "quote": quote,
            "spot": spot,
            "spot_source": spot_source,
            "fair_yes_c": fair_yes_c,
            "fair_no_c": fair_no_c,
            "fee_rate_label": "kalshi_direct (0.07*p*(1-p) ceil 1c)",
            **ledger_state,
        }


PAPER_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Terminal BTC15 — Live Chart + Paper Desk</title>
<style>
  :root {
    --bg: #0b0e14;
    --panel: #111622;
    --panel2: #161c2c;
    --border: #232c42;
    --text: #e6ecf8;
    --muted: #8a96b2;
    --green: #1fd18b;
    --green-dim: rgba(31, 209, 139, 0.14);
    --red: #f25767;
    --red-dim: rgba(242, 87, 103, 0.14);
    --yellow: #f6c445;
    --blue: #4c9aff;
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    font-size: 13px;
  }
  a { color: var(--blue); text-decoration: none; }
  a:hover { text-decoration: underline; }
  .topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 14px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 700; letter-spacing: 0.2px; }
  .nav-pill {
    padding: 4px 10px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--panel2);
    font-size: 12px;
    color: var(--text);
  }
  .acct-strip { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .stat-pill {
    background: var(--panel2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 5px 10px;
    display: flex;
    flex-direction: column;
    min-width: 86px;
  }
  .stat-pill .lbl { font-size: 10px; text-transform: uppercase; color: var(--muted); }
  .stat-pill .val { font-size: 13px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .btn {
    border: 1px solid var(--border);
    background: var(--panel2);
    color: var(--text);
    border-radius: 7px;
    padding: 6px 11px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn:hover { border-color: #3a496c; }
  .btn-primary { background: #1e60d5; border-color: #2f75f5; color: #fff; }
  .btn-primary:hover { background: #266be6; }
  .btn-yes { background: #0f6f4c; border-color: var(--green); color: #fff; }
  .btn-yes:hover { background: #13875c; }
  .btn-no { background: #7b2030; border-color: var(--red); color: #fff; }
  .btn-no:hover { background: #96283b; }
  .btn-sm { padding: 4px 8px; font-size: 11px; }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .badge {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 600;
    border: 1px solid var(--border); background: var(--panel2);
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); display: inline-block; }
  .dot.amber { background: var(--yellow); }
  .dot.red { background: var(--red); }

  .workspace {
    display: grid;
    grid-template-columns: minmax(0, 1.55fr) minmax(360px, 1fr);
    gap: 10px;
    padding: 10px 14px;
    align-items: start;
  }
  @media (max-width: 1100px) {
    .workspace { grid-template-columns: 1fr; }
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
  }
  .card-hd {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    margin-bottom: 8px; flex-wrap: wrap;
  }
  .tf-group { display: flex; gap: 4px; align-items: center; }
  .tf-btn.active { background: #254074; border-color: var(--blue); color: #fff; }
  canvas {
    width: 100%;
    height: 500px;
    display: block;
    background: #090c12;
    border: 1px solid var(--border);
    border-radius: 8px;
  }
  .oracle-bar {
    margin-top: 8px;
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
  }
  .mini-box {
    background: var(--panel2);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 6px 9px;
  }
  .mini-box .k { font-size: 10px; color: var(--muted); text-transform: uppercase; }
  .mini-box .v { font-size: 12px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }

  .desk-stack { display: flex; flex-direction: column; gap: 10px; }
  .contract-meta {
    display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
  }
  .timer {
    font-size: 20px; font-weight: 800; font-variant-numeric: tabular-nums;
    color: var(--yellow);
  }
  .book-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px;
    margin-top: 8px;
  }
  .side-quote {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    background: var(--panel2);
    cursor: pointer;
    transition: border-color 0.12s;
  }
  .side-quote.yes.selected { border-color: var(--green); box-shadow: inset 0 0 0 1px var(--green); }
  .side-quote.no.selected { border-color: var(--red); box-shadow: inset 0 0 0 1px var(--red); }
  .side-quote .hdr { display: flex; justify-content: space-between; font-weight: 700; margin-bottom: 4px; }
  .side-quote .ask-big { font-size: 20px; font-weight: 800; font-variant-numeric: tabular-nums; }
  .side-quote .sub { font-size: 11px; color: var(--muted); font-variant-numeric: tabular-nums; }

  .ticket-row { display: flex; gap: 6px; align-items: center; margin-top: 8px; flex-wrap: wrap; }
  .input-box {
    flex: 1;
    min-width: 110px;
    background: #0b0f18;
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 7px;
    padding: 7px 10px;
    font-size: 14px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
  }
  .preview-line {
    margin-top: 8px;
    padding: 7px 9px;
    border-radius: 7px;
    background: var(--panel2);
    border: 1px solid var(--border);
    font-size: 12px;
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 6px;
    font-variant-numeric: tabular-nums;
  }
  .toast {
    margin-top: 7px;
    padding: 6px 9px;
    border-radius: 6px;
    font-size: 12px;
    display: none;
  }
  .toast.ok { display: block; background: var(--green-dim); border: 1px solid var(--green); color: var(--green); }
  .toast.err { display: block; background: var(--red-dim); border: 1px solid var(--red); color: var(--red); }

  table { width: 100%; border-collapse: collapse; font-size: 12px; font-variant-numeric: tabular-nums; }
  th, td { padding: 6px 5px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-size: 10px; text-transform: uppercase; font-weight: 600; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .muted { color: var(--muted); }
  .funds-box {
    display: none;
    align-items: center;
    gap: 6px;
    background: var(--panel2);
    border: 1px solid var(--border);
    padding: 5px 8px;
    border-radius: 8px;
    flex-wrap: wrap;
  }
  .funds-box.open { display: flex; }
  .scroll-box { max-height: 230px; overflow-y: auto; }
</style>
</head>
<body>
<div class="topbar">
  <div class="brand">
    <h1>Terminal BTC15 + Paper Desk</h1>
    <a class="nav-pill" href="/">Chart Terminal (/)</a>
    <span class="badge" id="sessionBadge">-- UTC</span>
    <span class="badge" id="feedBadge"><span class="dot amber" id="feedDot"></span><span id="feedText">Connecting Kalshi...</span></span>
  </div>

  <div class="acct-strip">
    <div class="stat-pill"><span class="lbl">Cash</span><span class="val" id="accCash">$300.00</span></div>
    <div class="stat-pill"><span class="lbl">Equity</span><span class="val" id="accEquity">$300.00</span></div>
    <div class="stat-pill"><span class="lbl">Net P&amp;L</span><span class="val" id="accNetPnl">$0.00</span></div>
    <div class="stat-pill"><span class="lbl">Realized / Unrl</span><span class="val" id="accSplit">$0.00 / $0.00</span></div>
    <div class="stat-pill"><span class="lbl">Record</span><span class="val" id="accRecord">0W - 0L</span></div>
    <button class="btn btn-primary" id="toggleFundsBtn">+ Add Funds</button>
    <div class="funds-box" id="fundsBox">
      <button class="btn btn-sm" onclick="doDeposit(50)">+$50</button>
      <button class="btn btn-sm" onclick="doDeposit(100)">+$100</button>
      <button class="btn btn-sm" onclick="doDeposit(300)">+$300</button>
      <input id="customDeposit" class="input-box" style="width:76px;flex:none;padding:4px 7px;font-size:12px;" type="number" min="1" step="1" placeholder="$ Amt" />
      <button class="btn btn-sm btn-primary" onclick="doDeposit(document.getElementById('customDeposit').value)">Add</button>
      <button class="btn btn-sm" style="color:var(--red);" onclick="doReset()">Reset $300</button>
    </div>
  </div>
</div>

<div class="workspace">
  <!-- Left: Interactive Terminal Chart -->
  <div class="card">
    <div class="card-hd">
      <div class="tf-group">
        <button class="btn btn-sm tf-btn" data-tf="5" onclick="setTf(5)">5s</button>
        <button class="btn btn-sm tf-btn active" data-tf="10" onclick="setTf(10)">10s</button>
        <button class="btn btn-sm tf-btn" data-tf="15" onclick="setTf(15)">15s</button>
        <label style="margin-left:8px;font-size:12px;color:var(--muted);display:inline-flex;align-items:center;gap:4px;">
          <input type="checkbox" id="chkBias" onchange="pollChart()" /> Bias Filter
        </label>
        <label style="margin-left:6px;font-size:12px;color:var(--muted);display:inline-flex;align-items:center;gap:4px;">
          <input type="checkbox" id="chkC" checked onchange="pollChart()" /> Show C
        </label>
      </div>
      <div id="hoverHud" class="muted" style="font-variant-numeric:tabular-nums;">Hover chart for bar OHLC &amp; flow</div>
    </div>
    <canvas id="chartCanvas"></canvas>
    <div class="oracle-bar">
      <div class="mini-box"><div class="k">Spot / BRTI</div><div class="v" id="oSpot">--</div></div>
      <div class="mini-box"><div class="k">MTF Lean</div><div class="v" id="oLean">--</div></div>
      <div class="mini-box"><div class="k">30s Flow (B / S)</div><div class="v" id="oFlow">--</div></div>
      <div class="mini-box"><div class="k">60s Range / Gap</div><div class="v" id="oRange">--</div></div>
    </div>
  </div>

  <!-- Right: Manual Paper Trading Desk -->
  <div class="desk-stack">
    <div class="card">
      <div class="contract-meta">
        <div>
          <div style="font-weight:700;font-size:14px;" id="mktTicker">Waiting for KXBTC15M...</div>
          <div class="muted" style="font-size:11px;" id="mktStrikeLine">Strike: -- | Gap: -- | Fair: --</div>
        </div>
        <div style="text-align:right;">
          <div class="timer" id="mktTimer">--:--</div>
          <div class="muted" style="font-size:10px;">TIME LEFT</div>
        </div>
      </div>

      <div class="book-grid">
        <div class="side-quote yes selected" id="cardYes" onclick="selectSide('yes')">
          <div class="hdr"><span class="pos">YES (Up / &ge; Strike)</span><span class="muted" id="yesBidInfo">Bid --</span></div>
          <div class="ask-big pos" id="yesAskBig">--</div>
          <div class="sub" id="yesDepthInfo">Ask size: --</div>
        </div>
        <div class="side-quote no" id="cardNo" onclick="selectSide('no')">
          <div class="hdr"><span class="neg">NO (Down / &lt; Strike)</span><span class="muted" id="noBidInfo">Bid --</span></div>
          <div class="ask-big neg" id="noAskBig">--</div>
          <div class="sub" id="noDepthInfo">Ask size: --</div>
        </div>
      </div>

      <div class="ticket-row" style="margin-top:10px;">
        <button class="btn btn-sm tf-btn active" id="modeUsdBtn" onclick="setSizeMode('usd')">$ Amount</button>
        <button class="btn btn-sm tf-btn" id="modeQtyBtn" onclick="setSizeMode('qty')">Contracts</button>
        <span class="muted" style="font-size:11px;margin-left:auto;" id="lastPrintInfo">Last: --</span>
      </div>

      <div class="ticket-row" id="presetUsdRow">
        <button class="btn btn-sm" onclick="setAmt(5)">$5</button>
        <button class="btn btn-sm" onclick="setAmt(10)">$10</button>
        <button class="btn btn-sm" onclick="setAmt(25)">$25</button>
        <button class="btn btn-sm" onclick="setAmt(50)">$50</button>
        <button class="btn btn-sm" onclick="setPct(0.25)">25%</button>
        <button class="btn btn-sm" onclick="setPct(1.0)">Max</button>
      </div>
      <div class="ticket-row" id="presetQtyRow" style="display:none;">
        <button class="btn btn-sm" onclick="setAmt(5)">5</button>
        <button class="btn btn-sm" onclick="setAmt(10)">10</button>
        <button class="btn btn-sm" onclick="setAmt(25)">25</button>
        <button class="btn btn-sm" onclick="setAmt(50)">50</button>
        <button class="btn btn-sm" onclick="setAmt(100)">100</button>
      </div>

      <div class="ticket-row">
        <input id="orderInput" class="input-box" type="number" min="1" step="1" value="15" oninput="renderOrderPreview()" />
        <button id="submitBuyBtn" class="btn btn-yes" style="flex:1.4;padding:9px 12px;font-size:13px;" onclick="submitBuy()">BUY YES</button>
      </div>

      <div class="preview-line" id="orderPreview">
        <span>Est. Qty: --</span>
        <span>Fee: --</span>
        <span>Total: --</span>
      </div>
      <div class="toast" id="orderToast"></div>
    </div>

    <div class="card">
      <div class="card-hd">
        <strong style="font-size:13px;">Open Positions</strong>
        <span class="muted" style="font-size:11px;">Sell early @ live Kalshi bid or hold to expiry</span>
      </div>
      <div class="scroll-box">
        <table>
          <thead>
            <tr><th>Side / Mkt</th><th>Qty</th><th>Avg / Bid</th><th>Unrl P&amp;L</th><th>Action</th></tr>
          </thead>
          <tbody id="openPosBody">
            <tr><td colspan="5" class="muted">No open paper positions</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-hd">
        <div class="tf-group">
          <button class="btn btn-sm tf-btn active" id="tabOrdersBtn" onclick="setHistoryTab('orders')">Orders &amp; Settlements</button>
          <button class="btn btn-sm tf-btn" id="tabCashBtn" onclick="setHistoryTab('cash')">Cash Ledger</button>
        </div>
        <span class="muted" style="font-size:11px;">Total deposited: <span id="totalDepLbl">$300.00</span></span>
      </div>
      <div class="scroll-box">
        <table id="ordersTable">
          <thead>
            <tr><th>Time</th><th>Action</th><th>Side</th><th>Qty @ Px</th><th>Fee</th><th>P&amp;L</th></tr>
          </thead>
          <tbody id="ordersBody">
            <tr><td colspan="6" class="muted">No orders yet</td></tr>
          </tbody>
        </table>
        <table id="cashTable" style="display:none;">
          <thead>
            <tr><th>Time</th><th>Event</th><th>Amount</th><th>Note</th></tr>
          </thead>
          <tbody id="cashBody"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>

<script>
let currentTf = 10;
let selectedSide = 'yes';
let sizeMode = 'usd';
let historyTab = 'orders';
let lastChart = null;
let lastPaper = null;
let hoverIdx = null;
let paperInFlight = false;
let chartInFlight = false;

const canvas = document.getElementById('chartCanvas');
const ctx = canvas.getContext('2d');

document.getElementById('toggleFundsBtn').addEventListener('click', () => {
  document.getElementById('fundsBox').classList.toggle('open');
});

function setTf(tf) {
  currentTf = tf;
  document.querySelectorAll('.tf-btn[data-tf]').forEach(b => {
    b.classList.toggle('active', Number(b.dataset.tf) === tf);
  });
  pollChart();
}

function selectSide(side) {
  selectedSide = side;
  document.getElementById('cardYes').classList.toggle('selected', side === 'yes');
  document.getElementById('cardNo').classList.toggle('selected', side === 'no');
  renderOrderPreview();
}

function setSizeMode(mode) {
  sizeMode = mode;
  document.getElementById('modeUsdBtn').classList.toggle('active', mode === 'usd');
  document.getElementById('modeQtyBtn').classList.toggle('active', mode === 'qty');
  document.getElementById('presetUsdRow').style.display = mode === 'usd' ? 'flex' : 'none';
  document.getElementById('presetQtyRow').style.display = mode === 'qty' ? 'flex' : 'none';
  document.getElementById('orderInput').value = mode === 'usd' ? '15' : '25';
  renderOrderPreview();
}

function setAmt(v) {
  document.getElementById('orderInput').value = String(v);
  renderOrderPreview();
}

function setPct(pct) {
  const cash = lastPaper?.account?.cash || 0;
  const v = Math.max(1, Math.floor(cash * pct * 100) / 100);
  document.getElementById('orderInput').value = v.toFixed(2);
  renderOrderPreview();
}

function setHistoryTab(tab) {
  historyTab = tab;
  document.getElementById('tabOrdersBtn').classList.toggle('active', tab === 'orders');
  document.getElementById('tabCashBtn').classList.toggle('active', tab === 'cash');
  document.getElementById('ordersTable').style.display = tab === 'orders' ? 'table' : 'none';
  document.getElementById('cashTable').style.display = tab === 'cash' ? 'table' : 'none';
}

function showToast(msg, isErr) {
  const el = document.getElementById('orderToast');
  el.textContent = msg;
  el.className = 'toast ' + (isErr ? 'err' : 'ok');
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.className = 'toast'; }, 4500);
}

function fmtUsd(v, signed=false) {
  if (v === null || v === undefined || Number.isNaN(v)) return '--';
  const abs = Math.abs(v).toFixed(2);
  const sign = v < 0 ? '-' : (signed && v > 0 ? '+' : '');
  return `${sign}$${abs}`;
}

function fmtCents(p) {
  if (p === null || p === undefined) return '--';
  return `${(p * 100).toFixed(1)}c`;
}

function kalshiFee(price, qty) {
  if (!price || qty <= 0) return 0;
  return Math.ceil(0.07 * price * (1 - price) * qty * 100) / 100;
}

function renderOrderPreview() {
  const q = lastPaper?.quote;
  const cash = lastPaper?.account?.cash ?? 0;
  const raw = parseFloat(document.getElementById('orderInput').value || '0');
  const ask = selectedSide === 'yes' ? q?.yes_ask : q?.no_ask;
  const askSize = selectedSide === 'yes' ? q?.yes_ask_size : q?.no_ask_size;
  const btn = document.getElementById('submitBuyBtn');
  btn.className = 'btn ' + (selectedSide === 'yes' ? 'btn-yes' : 'btn-no');

  if (!ask || !raw || raw <= 0 || q?.stale) {
    btn.textContent = `BUY ${selectedSide.toUpperCase()}`;
    document.getElementById('orderPreview').innerHTML =
      `<span>Qty: --</span><span>Fee: --</span><span>Total: --</span>`;
    return;
  }

  let qty = 0;
  if (sizeMode === 'qty') {
    qty = Math.floor(raw);
  } else {
    const cap = Math.min(raw, cash);
    let est = Math.floor(cap / ask);
    while (est > 0 && (est * ask + kalshiFee(ask, est)) > cap + 1e-9) {
      est -= 1;
    }
    qty = est;
  }
  const fee = kalshiFee(ask, qty);
  const total = qty * ask + fee;
  const maxWin = qty - total;
  btn.textContent = `PAPER BUY ${selectedSide.toUpperCase()} (${qty} @ ${fmtCents(ask)})`;
  document.getElementById('orderPreview').innerHTML =
    `<span>Qty: <b>${qty}</b> (book ${Math.floor(askSize || 0)})</span>` +
    `<span>Fee: <b>$${fee.toFixed(2)}</b></span>` +
    `<span>Cost: <b>$${total.toFixed(2)}</b> / Win: <b class="pos">+$${Math.max(0, maxWin).toFixed(2)}</b></span>`;
}

async function submitBuy() {
  const q = lastPaper?.quote;
  const raw = parseFloat(document.getElementById('orderInput').value || '0');
  if (!q || !q.ticker) return showToast('No active Kalshi contract yet', true);
  if (q.stale) return showToast('Waiting for fresh Kalshi tick...', true);
  if (!raw || raw <= 0) return showToast('Enter a valid amount or contract quantity', true);

  const body = { ticker: q.ticker, side: selectedSide };
  if (sizeMode === 'qty') body.qty = Math.floor(raw);
  else body.spend_dollars = raw;

  try {
    const res = await fetch('/api/paper/buy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Order rejected');
    showToast(`Filled ${data.qty} ${data.side.toUpperCase()} @ ${fmtCents(data.price)} (fee $${data.fee.toFixed(2)}, total $${data.total.toFixed(2)})`, false);
    pollPaper();
  } catch (e) {
    showToast(e.message, true);
  }
}

async function submitSell(ticker, side, qty) {
  try {
    const res = await fetch('/api/paper/sell', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ticker, side, qty }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Close rejected');
    showToast(`Closed ${data.qty} ${data.side.toUpperCase()} @ ${fmtCents(data.price)} (${fmtUsd(data.realized_pnl, true)})`, false);
    pollPaper();
  } catch (e) {
    showToast(e.message, true);
  }
}

async function doDeposit(amt) {
  const num = parseFloat(amt);
  if (!num || num < 1) return showToast('Deposit must be at least $1.00', true);
  try {
    const res = await fetch('/api/paper/deposit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ amount: num }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Deposit failed');
    showToast(`Added ${fmtUsd(data.deposited)} to paper cash (Balance ${fmtUsd(data.cash)})`, false);
    pollPaper();
  } catch (e) {
    showToast(e.message, true);
  }
}

async function doReset() {
  if (!confirm('Reset manual paper trading desk back to $300.00 and clear open/order history?')) return;
  try {
    const res = await fetch('/api/paper/reset', { method: 'POST', body: '{}' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Reset failed');
    showToast('Account reset to $300.00', false);
    pollPaper();
  } catch (e) {
    showToast(e.message, true);
  }
}

function updateTimerDisplay() {
  const closeTs = lastPaper?.quote?.close_time;
  const el = document.getElementById('mktTimer');
  if (!closeTs) { el.textContent = '--:--'; return; }
  const rem = Math.max(0, closeTs - Date.now() / 1000);
  const m = Math.floor(rem / 60);
  const s = Math.floor(rem % 60);
  el.textContent = `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  el.style.color = rem < 120 ? 'var(--red)' : (rem < 360 ? 'var(--yellow)' : 'var(--green)');
}

function renderPaper(data) {
  lastPaper = data;
  const a = data.account;
  const q = data.quote || {};

  document.getElementById('accCash').textContent = fmtUsd(a.cash);
  document.getElementById('accEquity').textContent = fmtUsd(a.equity);
  const netEl = document.getElementById('accNetPnl');
  netEl.textContent = fmtUsd(a.net_pnl, true);
  netEl.className = 'val ' + (a.net_pnl >= 0 ? 'pos' : 'neg');
  document.getElementById('accSplit').textContent = `${fmtUsd(a.realized_pnl, true)} / ${fmtUsd(a.unrealized_pnl, true)}`;
  document.getElementById('accRecord').textContent = `${a.wins}W - ${a.losses}L`;
  document.getElementById('totalDepLbl').textContent = fmtUsd(a.total_deposited);

  const age = q.age_ms;
  const dot = document.getElementById('feedDot');
  const feedTxt = document.getElementById('feedText');
  if (age === null || age === undefined) {
    dot.className = 'dot red';
    feedTxt.textContent = q.feed_error ? `Err: ${q.feed_error}` : 'Waiting...';
  } else {
    dot.className = 'dot ' + (age < 600 ? '' : (age < 1500 ? 'amber' : 'red'));
    const srcLbl = q.source === 'kalshi_ws' ? 'KALSHI WS' : 'KALSHI REST';
    feedTxt.textContent = `${srcLbl} • ${Math.round(age)}ms • ${q.updates_per_sec || 0}/s`;
  }

  document.getElementById('mktTicker').textContent = q.ticker || 'No active KXBTC15M market';
  const strike = q.strike;
  const spot = data.spot;
  const gapStr = (strike && spot) ? fmtUsd(spot - strike, true) : '--';
  const fairStr = (data.fair_yes_c !== null && data.fair_yes_c !== undefined)
    ? `${data.fair_yes_c}c / ${data.fair_no_c}c` : '--';
  document.getElementById('mktStrikeLine').textContent =
    `Strike: ${strike ? '$' + Number(strike).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2}) : '--'} | Gap: ${gapStr} | Fair Y/N: ${fairStr}`;

  document.getElementById('yesAskBig').textContent = fmtCents(q.yes_ask);
  document.getElementById('noAskBig').textContent = fmtCents(q.no_ask);
  document.getElementById('yesBidInfo').textContent = `Bid ${fmtCents(q.yes_bid)} (${Math.floor(q.yes_bid_size || 0)})`;
  document.getElementById('noBidInfo').textContent = `Bid ${fmtCents(q.no_bid)} (${Math.floor(q.no_bid_size || 0)})`;
  document.getElementById('yesDepthInfo').textContent = `Ask size: ${Math.floor(q.yes_ask_size || 0)} contracts`;
  document.getElementById('noDepthInfo').textContent = `Ask size: ${Math.floor(q.no_ask_size || 0)} contracts`;
  document.getElementById('lastPrintInfo').textContent = `Last trade: ${fmtCents(q.last_price)} • Vol ${q.volume ? Math.round(q.volume).toLocaleString() : '--'}`;

  updateTimerDisplay();
  renderOrderPreview();

  const posBody = document.getElementById('openPosBody');
  if (!data.open_positions || data.open_positions.length === 0) {
    posBody.innerHTML = '<tr><td colspan="5" class="muted">No open paper positions</td></tr>';
  } else {
    posBody.innerHTML = data.open_positions.map(p => {
      const half = Math.max(1, Math.floor(p.qty / 2));
      const uCls = p.unrealized_pnl >= 0 ? 'pos' : 'neg';
      const sCls = p.side === 'yes' ? 'pos' : 'neg';
      const dis = p.can_sell ? '' : 'disabled';
      return `<tr>
        <td><b class="${sCls}">${p.side.toUpperCase()}</b> <span class="muted" style="font-size:10px;">${p.ticker.slice(-11)}</span></td>
        <td>${p.qty}</td>
        <td>${fmtCents(p.avg_price)} / <b>${fmtCents(p.live_bid)}</b></td>
        <td class="${uCls}">${fmtUsd(p.unrealized_pnl, true)}</td>
        <td>
          <button class="btn btn-sm" ${dis} onclick="submitSell('${p.ticker}','${p.side}',${p.qty})">Sell All</button>
          ${p.qty > 1 ? `<button class="btn btn-sm" ${dis} onclick="submitSell('${p.ticker}','${p.side}',${half})">${half}</button>` : ''}
        </td>
      </tr>`;
    }).join('');
  }

  const ordBody = document.getElementById('ordersBody');
  if (!data.recent_orders || data.recent_orders.length === 0) {
    ordBody.innerHTML = '<tr><td colspan="6" class="muted">No orders yet</td></tr>';
  } else {
    ordBody.innerHTML = data.recent_orders.map(o => {
      const t = o.created_at ? o.created_at.slice(11, 19) : '--';
      const pnlStr = o.realized_pnl === null ? '--' : fmtUsd(o.realized_pnl, true);
      const pnlCls = o.realized_pnl === null ? 'muted' : (o.realized_pnl >= 0 ? 'pos' : 'neg');
      return `<tr>
        <td class="muted">${t}</td>
        <td>${o.action}</td>
        <td class="${o.side==='yes'?'pos':'neg'}">${o.side.toUpperCase()}</td>
        <td>${o.qty} @ ${fmtCents(o.price)}</td>
        <td>$${o.fee.toFixed(2)}</td>
        <td class="${pnlCls}">${pnlStr}</td>
      </tr>`;
    }).join('');
  }

  const cashBody = document.getElementById('cashBody');
  cashBody.innerHTML = (data.cash_events || []).map(c => `<tr>
    <td class="muted">${c.created_at.slice(11, 19)}</td>
    <td>${c.event_type}</td>
    <td class="pos">${fmtUsd(c.amount, true)}</td>
    <td class="muted">${c.note || ''}</td>
  </tr>`).join('');
}

function drawChart(state) {
  if (!state) return;
  lastChart = state;

  const sess = state.session || {};
  const sessTxt = `${sess.session || '--'} • ${sess.utc_time || ''}${sess.open_warning ? ' • ' + sess.open_warning : ''}`;
  document.getElementById('sessionBadge').textContent = sessTxt;

  const ora = state.oracle || {};
  const ana = state.analytics || {};
  document.getElementById('oSpot').textContent = ana.spot ? `$${ana.spot.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2})} (${ana.spot_source || ''})` : '--';
  const leanEl = document.getElementById('oLean');
  leanEl.textContent = `${ora.lean || '--'} (${ora.mtf_sum ?? '--'})`;
  leanEl.style.color = ora.lean === 'BULLISH' ? 'var(--green)' : (ora.lean === 'BEARISH' ? 'var(--red)' : 'var(--text)');
  const fl = ora.flow || {};
  document.getElementById('oFlow').textContent = `$${Math.round((fl.buy_30s||0)/1000)}k / $${Math.round((fl.sell_30s||0)/1000)}k`;
  const ch = ora.chop || {};
  document.getElementById('oRange').textContent = `$${(ch.range_60s||0).toFixed(1)} • eff ${(ch.efficiency_3m||0).toFixed(2)}`;

  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(300, Math.floor(rect.width));
  const h = Math.max(300, Math.floor(rect.height));
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
    canvas.width = w * dpr;
    canvas.height = h * dpr;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const bars = state.bars || [];
  if (bars.length === 0) {
    ctx.fillStyle = '#8a96b2';
    ctx.font = '13px sans-serif';
    ctx.fillText('Warming up live Coinbase BTC-USD feed...', 20, 40);
    return;
  }

  const padL = 12, padR = 72, padT = 16, padB = 26;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  let minP = Infinity, maxP = -Infinity;
  bars.forEach(b => {
    if (b.low < minP) minP = b.low;
    if (b.high > maxP) maxP = b.high;
  });
  const strike = state.market?.strike || lastPaper?.quote?.strike;
  const brti = state.market?.brti;
  if (strike && Math.abs(strike - (minP + maxP) / 2) < (maxP - minP) * 2.5) {
    minP = Math.min(minP, strike);
    maxP = Math.max(maxP, strike);
  }
  if (brti) {
    minP = Math.min(minP, brti);
    maxP = Math.max(maxP, brti);
  }
  const span = Math.max(10, maxP - minP);
  minP -= span * 0.08;
  maxP += span * 0.08;

  const yOf = p => padT + ((maxP - p) / (maxP - minP)) * plotH;
  const stepX = plotW / Math.max(1, bars.length);
  const barW = Math.max(2, stepX * 0.68);

  // Grid lines
  ctx.strokeStyle = '#192033';
  ctx.lineWidth = 1;
  ctx.font = '11px monospace';
  for (let i = 0; i <= 5; i++) {
    const p = minP + (maxP - minP) * (i / 5);
    const y = yOf(p);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + plotW, y); ctx.stroke();
    ctx.fillStyle = '#7382a3';
    ctx.fillText(p.toFixed(0), padL + plotW + 6, y + 4);
  }

  // FVGs
  (state.fvgs || []).forEach(f => {
    const y1 = yOf(f.high);
    const y2 = yOf(f.low);
    const idx = bars.findIndex(b => b.ts >= f.ts);
    const xStart = idx >= 0 ? padL + idx * stepX : padL;
    const isBull = f.kind === 'bull_fvg';
    ctx.fillStyle = isBull ? 'rgba(76,154,255,0.08)' : 'rgba(167,139,250,0.08)';
    ctx.fillRect(xStart, y1, (padL + plotW) - xStart, Math.max(2, y2 - y1));
  });

  // Supply & Demand Zones
  const drawZones = (zones, isSupply) => {
    (zones || []).forEach(z => {
      const y1 = yOf(z.high);
      const y2 = yOf(z.low);
      const zh = Math.max(3, y2 - y1);
      const idx = bars.findIndex(b => b.ts >= z.created_ts);
      const xStart = idx >= 0 ? padL + idx * stepX : padL;
      const alpha = z.weakened ? 0.10 : 0.22;
      ctx.fillStyle = isSupply ? `rgba(242,87,103,${alpha})` : `rgba(31,209,139,${alpha})`;
      ctx.fillRect(xStart, y1, (padL + plotW) - xStart, zh);
      ctx.strokeStyle = isSupply ? (z.weakened ? 'rgba(242,87,103,0.45)' : '#f25767') : (z.weakened ? 'rgba(31,209,139,0.45)' : '#1fd18b');
      ctx.lineWidth = z.rejection ? 1.6 : 1;
      ctx.setLineDash(z.weakened ? [4, 4] : []);
      ctx.strokeRect(xStart, y1, (padL + plotW) - xStart, zh);
      ctx.setLineDash([]);
      ctx.fillStyle = isSupply ? '#ff8b97' : '#57e8ae';
      ctx.font = '10px monospace';
      const tag = z.tag || ((isSupply ? 'S' : 'D') + (z.rejection ? 'R' : ''));
      ctx.fillText(`${tag} [t=${z.touches}]`, xStart + 4, Math.max(padT + 10, y1 + 11));
    });
  };
  drawZones(state.supply_zones, true);
  drawZones(state.demand_zones, false);

  // Strike line
  if (strike) {
    const sy = yOf(strike);
    if (sy >= padT && sy <= padT + plotH) {
      ctx.strokeStyle = '#f6c445';
      ctx.lineWidth = 1.5;
      ctx.setLineDash([6, 4]);
      ctx.beginPath(); ctx.moveTo(padL, sy); ctx.lineTo(padL + plotW, sy); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = '#f6c445';
      ctx.font = 'bold 11px monospace';
      ctx.fillText(`STRIKE ${strike.toFixed(0)}`, padL + plotW + 4, sy + 4);
    }
  }

  // BRTI line
  if (brti) {
    const by = yOf(brti);
    if (by >= padT && by <= padT + plotH) {
      ctx.strokeStyle = '#4c9aff';
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(padL, by); ctx.lineTo(padL + plotW, by); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = '#4c9aff';
      ctx.fillText(`BRTI ${brti.toFixed(0)}`, padL + 6, by - 4);
    }
  }

  // Candles
  bars.forEach((b, i) => {
    const cx = padL + i * stepX + stepX / 2;
    const up = b.close >= b.open;
    const col = up ? '#1fd18b' : '#f25767';
    ctx.strokeStyle = col;
    ctx.fillStyle = col;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(cx, yOf(b.high));
    ctx.lineTo(cx, yOf(b.low));
    ctx.stroke();

    const yo = yOf(b.open);
    const yc = yOf(b.close);
    const top = Math.min(yo, yc);
    const bodyH = Math.max(1.5, Math.abs(yc - yo));
    ctx.fillRect(cx - barW / 2, top, barW, bodyH);
  });

  // Signals
  (state.signals || []).forEach(s => {
    const idx = bars.findIndex(b => b.ts === s.ts);
    if (idx < 0) return;
    const b = bars[idx];
    const cx = padL + idx * stepX + stepX / 2;
    const isYes = s.side === 'YES';
    const cy = isYes ? yOf(b.low) + 12 : yOf(b.high) - 10;
    ctx.fillStyle = isYes ? '#1fd18b' : '#f25767';
    ctx.font = 'bold 11px sans-serif';
    ctx.fillText(`${s.grade}:${isYes ? 'Y' : 'N'}`, cx - 10, Math.min(h - 6, Math.max(padT + 10, cy)));
  });

  // Hover crosshair
  if (hoverIdx !== null && hoverIdx >= 0 && hoverIdx < bars.length) {
    const b = bars[hoverIdx];
    const cx = padL + hoverIdx * stepX + stepX / 2;
    ctx.strokeStyle = 'rgba(230,236,248,0.35)';
    ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, padT + plotH); ctx.stroke();
    ctx.setLineDash([]);
    document.getElementById('hoverHud').textContent =
      `O:${b.open.toFixed(1)} H:${b.high.toFixed(1)} L:${b.low.toFixed(1)} C:${b.close.toFixed(1)} | 30s B:$${Math.round(b.buy_30s/1000)}k S:$${Math.round(b.sell_30s/1000)}k`;
  }
}

canvas.addEventListener('mousemove', e => {
  const bars = lastChart?.bars || [];
  if (!bars.length) return;
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left - 12;
  const plotW = rect.width - 12 - 72;
  const idx = Math.floor((x / plotW) * bars.length);
  hoverIdx = (idx >= 0 && idx < bars.length) ? idx : null;
  if (lastChart) drawChart(lastChart);
});
canvas.addEventListener('mouseleave', () => {
  hoverIdx = null;
  if (lastChart) drawChart(lastChart);
});

async function pollPaper() {
  if (paperInFlight) return;
  paperInFlight = true;
  try {
    const res = await fetch('/api/paper/state', { cache: 'no-store' });
    if (res.ok) renderPaper(await res.json());
  } catch (_) {}
  finally { paperInFlight = false; }
}

async function pollChart() {
  if (chartInFlight) return;
  chartInFlight = true;
  try {
    const bias = document.getElementById('chkBias').checked ? 1 : 0;
    const showC = document.getElementById('chkC').checked ? 1 : 0;
    const res = await fetch(`/api/state?tf=${currentTf}&bias=${bias}&show_c=${showC}`, { cache: 'no-store' });
    if (res.ok) drawChart(await res.json());
  } catch (_) {}
  finally { chartInFlight = false; }
}

pollPaper();
pollChart();
setInterval(pollPaper, 250);
setInterval(pollChart, 1000);
setInterval(updateTimerDisplay, 250);
</script>
</body>
</html>
"""
