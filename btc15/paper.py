"""Persistent simulated purchases. Nothing in this module submits a real order."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from .data import PublicReply
from .timing import validate_horizon

UNITS = 10000  # Keep sub-cent reference prices without floating-point cash drift.


def units(value: float) -> int:
    return int((Decimal(str(value)) * UNITS).to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class Settings:
    forecast_schedule: str = "single"
    paper_entry_policy: str = "edge"
    decision_minutes_before_close: int = 8
    training_history_days: int = 365
    confidence_threshold: float = 0.8
    max_entry_ask: float = 1.0  # Exclusive quoted-price cap, before assumed costs.
    paper_quote_source: str = "reference"
    minimum_edge: float = 0.03
    initial_paper_cash: float = 1000.0
    max_spend_per_trade: float = 10.0
    max_open_positions: int = 3
    daily_loss_limit: float = 50.0
    fee_per_contract: float = 0.02
    slippage_per_contract: float = 0.01
    max_spread: float = 0.05
    entry_grace_seconds: int = 20
    max_quote_age_seconds: float = 5
    max_model_age_days: float = 7
    poll_seconds: float = 5
    model_refresh_hours: float = 6
    paper_entries_enabled: bool = True
    trade_alerts_enabled: bool = True
    retrain_min_new_markets: int = 500

    def __post_init__(self):
        for field in fields(self):
            if field.name in ("paper_entries_enabled", "trade_alerts_enabled"):
                if type(getattr(self, field.name)) is not bool:
                    raise ValueError(f"{field.name} must be a boolean")
                continue
            if field.name in ("forecast_schedule", "paper_entry_policy", "paper_quote_source"):
                continue
            value = getattr(self, field.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{field.name} must be a finite number")
        if self.forecast_schedule not in ("single", "every_minute"):
            raise ValueError("forecast_schedule must be single or every_minute")
        if type(self.retrain_min_new_markets) is not int or not 50 <= self.retrain_min_new_markets <= 10000:
            raise ValueError("retrain_min_new_markets must be an integer from 50 to 10000")
        if self.paper_entry_policy not in ("edge", "confidence", "value"):
            raise ValueError("paper_entry_policy must be edge, confidence or value")
        if self.paper_quote_source not in ("reference", "robinhood"):
            raise ValueError("paper_quote_source must be reference or robinhood")
        if not 0 < self.max_entry_ask <= 1:
            raise ValueError("max_entry_ask must be in (0, 1]")
        if not isinstance(self.decision_minutes_before_close, int):
            raise ValueError("decision_minutes_before_close must be an integer")
        validate_horizon(self.remaining_seconds)
        if not isinstance(self.training_history_days, int) or not 7 <= self.training_history_days <= 730:
            raise ValueError("training_history_days must be an integer from 7 to 730")
        if not 0.5 < self.confidence_threshold < 1:
            raise ValueError("confidence_threshold must be between 0.5 and 1")
        for name in ("minimum_edge", "fee_per_contract", "slippage_per_contract", "max_spread"):
            if not 0 <= getattr(self, name) < 1:
                raise ValueError(f"{name} must be in [0, 1)")
        for name in ("initial_paper_cash", "max_spend_per_trade", "daily_loss_limit"):
            if getattr(self, name) <= 0 or units(getattr(self, name)) < 1:
                raise ValueError(f"{name} must be positive")
        if not isinstance(self.max_open_positions, int) or not 1 <= self.max_open_positions <= 100:
            raise ValueError("max_open_positions must be an integer from 1 to 100")
        if not isinstance(self.entry_grace_seconds, int) or not 1 <= self.entry_grace_seconds <= 30:
            raise ValueError("entry_grace_seconds must be an integer from 1 to 30")
        if not 1 <= self.max_quote_age_seconds <= 30:
            raise ValueError("max_quote_age_seconds must be between 1 and 30")
        if not 0 < self.max_model_age_days <= 55:
            raise ValueError("max_model_age_days must be between 0 and 55")
        if not 1 <= self.poll_seconds <= self.entry_grace_seconds:
            raise ValueError("poll_seconds must be between 1 and entry_grace_seconds")
        if not 1 <= self.model_refresh_hours <= 48:
            raise ValueError("model_refresh_hours must be between 1 and 48")

    @property
    def remaining_seconds(self) -> int:
        return self.decision_minutes_before_close * 60

    @classmethod
    def load(cls, path: Path) -> Settings:
        if not path.exists():
            raise ValueError(f"Configuration file not found: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Configuration must be a JSON object")
        unknown = set(raw) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError("Unknown config fields: " + ", ".join(sorted(unknown)))
        return cls(**raw)


@dataclass(frozen=True)
class Book:
    yes_bid: float
    yes_ask: float
    no_bid: float
    no_ask: float
    yes_ask_size: float
    no_ask_size: float
    as_of: float  # Conservative HTTP Date/cache-Age timestamp.


def entry_timing(cutoff, grace, provenance=None):
    """Only a validated fresh-input model may renew a minute prior's age."""
    data_as_of = cutoff
    if (provenance and provenance.get('lead_model_id')
            and provenance.get('probability_source') == 'Prospectively validated five-second model'):
        created = provenance.get('forecast_created_at')
        if (not isinstance(created, (int,float)) or not math.isfinite(created)
                or not cutoff <= created < cutoff+60):
            raise ValueError('Invalid validated prediction timestamp')
        data_as_of = created
    return data_as_of, min(cutoff+60, data_as_of+grace)


def parse_book(reply: PublicReply) -> Book:
    if reply.server_time is None:
        raise ValueError("Order book response has no server timestamp")
    raw = reply.payload.get("orderbook_fp")
    if not isinstance(raw, dict):
        raise ValueError("Unrecognized order book schema")

    def best(name: str) -> tuple[float, float]:
        levels = []
        for price, size in raw.get(name, []) or []:
            price, size = float(price), float(size)
            if not math.isfinite(price) or not math.isfinite(size):
                raise ValueError("Invalid order book value")
            if not 0 <= price <= 1 or size < 0:
                raise ValueError("Invalid order book price or quantity")
            if size > 0 and 0 < price < 1:
                levels.append((price, size))
        if not levels:
            raise ValueError("Order book has no usable liquidity on both sides")
        return max(levels, key=lambda pair: pair[0])

    yes, yes_size = best("yes_dollars")
    no, no_size = best("no_dollars")
    if yes + no > 1 + 1e-9:
        raise ValueError("Crossed order book; skip this snapshot")
    # Kalshi returns bids only. Opposite-side bids create the executable asks.
    return Book(yes, float(Decimal("1") - Decimal(str(no))), no,
                float(Decimal("1") - Decimal(str(yes))), no_size, yes_size, reply.server_time)


class PaperLedger:
    def __init__(self, path: Path, settings: Settings):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS paper_account (
                id INTEGER PRIMARY KEY CHECK(id = 1), initial_cash INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paper_decisions (
                ticker TEXT PRIMARY KEY, decided_at REAL NOT NULL, details TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paper_orders (
                ticker TEXT PRIMARY KEY, model_id TEXT NOT NULL, side TEXT NOT NULL,
                quantity INTEGER NOT NULL, cost INTEGER NOT NULL, entry_price REAL NOT NULL,
                fee_per_contract REAL NOT NULL, confidence REAL NOT NULL, edge REAL NOT NULL,
                opened_at REAL NOT NULL, close_time INTEGER NOT NULL,
                status TEXT NOT NULL, outcome TEXT, payout INTEGER, settled_at REAL
            );
            CREATE TABLE IF NOT EXISTS minute_forecasts (
                ticker TEXT NOT NULL, cutoff INTEGER NOT NULL, details TEXT NOT NULL,
                PRIMARY KEY(ticker, cutoff)
            );
            CREATE TABLE IF NOT EXISTS entry_vetoes (
                ticker TEXT PRIMARY KEY, blocked_at REAL NOT NULL, details TEXT NOT NULL
            );
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO paper_account VALUES (1,?)",
                            (units(settings.initial_paper_cash),))

    def has_decision(self, ticker: str) -> bool:
        return self.db.execute("SELECT 1 FROM paper_decisions WHERE ticker=?", (ticker,)).fetchone() is not None

    def position(self, ticker: str) -> dict | None:
        row = self.db.execute("SELECT * FROM paper_orders WHERE ticker=?", (ticker,)).fetchone()
        return {**dict(row), "cost": row["cost"] / UNITS} if row is not None else None

    def entry_veto(self, ticker: str) -> dict | None:
        row = self.db.execute("SELECT details FROM entry_vetoes WHERE ticker=?", (ticker,)).fetchone()
        return json.loads(row[0]) if row else None

    def forecast(self, ticker: str, cutoff: int) -> dict | None:
        row = self.db.execute("SELECT details FROM minute_forecasts WHERE ticker=? AND cutoff=?",
                              (ticker, cutoff)).fetchone()
        return json.loads(row[0]) if row else None

    def record_forecast(self, forecast: dict) -> dict:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO minute_forecasts VALUES (?,?,?)", (
                forecast["ticker"], forecast["forecast_cutoff"], json.dumps(forecast, allow_nan=False)))
        return self.forecast(forecast["ticker"], forecast["forecast_cutoff"])

    def status(self, now: float) -> dict:
        initial = self.db.execute("SELECT initial_cash FROM paper_account WHERE id=1").fetchone()[0]
        rows = self.db.execute("SELECT * FROM paper_orders").fetchall()
        open_rows = [r for r in rows if r["status"] == "open"]
        settled = [r for r in rows if r["status"] == "settled"]
        realized = sum(r["payout"] - r["cost"] for r in settled)
        open_cost = sum(r["cost"] for r in open_rows)
        today = now // 86400 * 86400
        daily = sum(r["payout"] - r["cost"] for r in settled if r["settled_at"] >= today)
        return {"initial_paper_cash": initial / UNITS,
                "cash": (initial + realized - open_cost) / UNITS,
                "realized_pnl": realized / UNITS, "open_cost": open_cost / UNITS,
                "open_positions": len(open_rows), "settled_positions": len(settled),
                "wins": sum(r["payout"] > 0 for r in settled),
                "daily_realized_pnl_utc": daily / UNITS,
                "decisions": self.db.execute("SELECT COUNT(*) FROM paper_decisions").fetchone()[0]}

    def consider(self, ticker: str, close_time: int, p_yes: float, book: Book,
                 model_id: str, now: float, *, forecast_seconds: int | None = None,
                 is_active=None, entry_guard=None, probability_provenance=None, quote_provenance=None) -> dict:
        started = time.monotonic()
        cfg = self.settings
        seconds = cfg.remaining_seconds if forecast_seconds is None else validate_horizon(forecast_seconds)
        cutoff = close_time - seconds
        data_as_of, deadline = entry_timing(cutoff, cfg.entry_grace_seconds, probability_provenance)
        if ticker.startswith("PMUS:"):
            if not quote_provenance or not isinstance(quote_provenance.get("valid_until"), (int,float)) or not math.isfinite(quote_provenance["valid_until"]):
                return {"action": "SKIP", "ticker": ticker, "reason": "Polymarket needs a valid temporary entry deadline"}
            deadline = min(deadline, quote_provenance["valid_until"])
        confidence_only = cfg.paper_entry_policy in ("confidence", "value")
        value_checks = cfg.paper_entry_policy != "confidence"
        side = "yes" if p_yes >= 0.5 else "no"
        confidence = p_yes if side == "yes" else 1 - p_yes
        ask = book.yes_ask if side == "yes" else book.no_ask
        bid = book.yes_bid if side == "yes" else book.no_bid
        size = book.yes_ask_size if side == "yes" else book.no_ask_size
        entry = float(Decimal(str(ask)) + Decimal(str(cfg.slippage_per_contract)))
        if cfg.paper_entry_policy == "confidence":
            entry = min(entry, .9999)
        fee = cfg.fee_per_contract
        if ticker.startswith("PMUS:"):
            coefficient = quote_provenance.get("fee_coefficient")
            if not isinstance(coefficient, (float,int)) or not math.isfinite(coefficient) or not 0 <= coefficient < 1:
                raise ValueError("Invalid Polymarket fee coefficient")
            fee = coefficient*entry*(1-entry)
        all_in = float(Decimal(str(entry)) + Decimal(str(fee)))
        edge = confidence - all_in
        details = {"action": "SKIP", "reason": "", "ticker": ticker,
                   "paper_entry_policy": cfg.paper_entry_policy,
                   "p_yes": p_yes, "side": side, "confidence": confidence,
                   "ask": ask, "entry_price_with_slippage": entry,
                   "fee_per_contract": fee, "edge": edge,
                   "remaining_seconds": close_time - now, "model_id": model_id,
                   "decision_seconds_before_close": seconds,
                   "forecast_data_cutoff": data_as_of, "forecast_data_age_seconds": now-data_as_of,
                   "entry_deadline": deadline,
                   "quote_as_of": book.as_of,
                   "quote_source": "Kalshi public reference book; not Robinhood",
                   "settings": asdict(cfg)}
        if quote_provenance is not None:
            details["quote_provenance"] = quote_provenance
            details["quote_source"] = quote_provenance["source"]
        if cfg.paper_quote_source == "robinhood" and (
                not quote_provenance or quote_provenance.get("source") != ("Polymarket US public book" if ticker.startswith("PMUS:") else "Robinhood public quote feed")
                or quote_provenance.get("ticker") != ticker):
            return {**details, "reason": "waiting for a verified Robinhood entry quote"}
        if entry_guard is not None:
            details["entry_price_guard"] = entry_guard
        if probability_provenance is not None:
            details["probability_provenance"] = probability_provenance
        if not cfg.paper_entries_enabled:
            return {**details, "reason": "Research mode: entries disabled until the strategy is validated after costs"}
        numeric = (p_yes, ask, bid, size, book.as_of, now)
        if not all(math.isfinite(v) for v in numeric) or not 0 <= p_yes <= 1:
            raise ValueError("Invalid probability or quote")
        if is_active is not None and not is_active():
            return {**details, "reason": "monitoring is paused or closed"}
        if data_as_of > now:
            return {**details, "reason": "prediction inputs are timestamped in the future"}
        if now < cutoff or now > deadline or (cfg.forecast_schedule == "every_minute" and now >= deadline):
            # Timing and transport failures are transient: don't consume a window.
            return {**details, "reason": "outside configured decision window"}
        if not -2 <= now - book.as_of <= cfg.max_quote_age_seconds:
            return {**details, "reason": "stale quote or local clock differs from server"}

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # Another watcher can hold the SQLite lock. Include that wait in
            # timing/freshness checks before an entry can be committed.
            now += time.monotonic() - started
            if is_active is not None and not is_active():
                return {**details, "reason": "monitoring is paused or closed"}
            details["remaining_seconds"] = close_time - now
            details["forecast_data_age_seconds"] = now-data_as_of
            if now > deadline or (cfg.forecast_schedule == "every_minute" and now >= deadline):
                return {**details, "reason": "outside configured decision window"}
            if now - book.as_of > cfg.max_quote_age_seconds:
                return {**details, "reason": "stale quote after waiting for ledger"}
            if self.position(ticker) is not None:
                return {**details, "reason": "already entered this market"}
            veto = self.entry_veto(ticker) if cfg.paper_entry_policy != "confidence" else None
            if veto:
                return {**details, "reason": veto["reason"], "entry_price_guard": veto}
            if entry_guard is not None:
                guard_fresh = (isinstance(entry_guard.get("checked_at"), (float, int))
                               and isinstance(entry_guard.get("expires_at"), (float, int))
                               and entry_guard["checked_at"] <= now <= entry_guard["expires_at"])
                if not guard_fresh or not entry_guard.get("allowed", False):
                    reason = entry_guard["reason"] if guard_fresh else "Bitcoin price recheck expired while waiting for ledger"
                    details["reason"] = reason
                    if guard_fresh and entry_guard.get("block_market"):
                        self.db.execute("INSERT OR IGNORE INTO entry_vetoes VALUES (?,?,?)", (
                            ticker, now, json.dumps(entry_guard, allow_nan=False)))
                    self.db.execute("INSERT INTO paper_decisions VALUES (?,?,?) ON CONFLICT(ticker) DO UPDATE SET "
                                    "decided_at=excluded.decided_at,details=excluded.details", (
                                        ticker, now, json.dumps(details, allow_nan=False)))
                    return details
            if cfg.forecast_schedule == "single" and self.has_decision(ticker):
                return {**details, "reason": "already evaluated this window"}
            state = self.status(now)
            quantity = 0
            cost = 0
            reason = ""
            if not 0 < bid <= ask < 1 or size < 1:
                reason = "no executable whole-contract liquidity"
            elif confidence < cfg.confidence_threshold:
                reason = "confidence below threshold"
            elif ask >= cfg.max_entry_ask:
                reason = f"entry ask must be below ${cfg.max_entry_ask:.2f}"
            elif value_checks and ask - bid > cfg.max_spread + 1e-9:
                reason = "spread exceeds limit"
            elif value_checks and edge + 1e-12 < cfg.minimum_edge:
                reason = "insufficient edge after fees and slippage"
            elif value_checks and all_in >= 1:
                reason = "all-in price reaches the maximum payout"
            elif cfg.paper_entry_policy != "confidence" and state["open_positions"] >= cfg.max_open_positions:
                reason = "open-position limit"
            elif confidence_only and units(state["cash"]) < units(cfg.max_spend_per_trade):
                reason = "cash is below the configured entry budget"
            else:
                # Round per-contract cost up so sizing cannot overspend by float error.
                per_contract = units(all_in)
                budget = min(units(state["cash"]), units(cfg.max_spend_per_trade))
                quantity = max(0, min(budget // per_contract, math.floor(size)))
                cost = quantity * per_contract
                daily_at_risk = units(max(0.0, -state["daily_realized_pnl_utc"])) + units(state["open_cost"])
                if not quantity:
                    reason = "insufficient paper cash or size"
                elif cfg.paper_entry_policy != "confidence" and daily_at_risk + cost > units(cfg.daily_loss_limit):
                    reason = "daily loss budget including unresolved positions"
            if not reason:
                details.update(action="PAPER_BUY", quantity=quantity, cost=cost / UNITS)
                self.db.execute("""INSERT INTO paper_orders VALUES
                    (?,?,?,?,?,?,?,?,?,?,?,'open',NULL,NULL,NULL)""", (
                        ticker, model_id, side, quantity, cost, entry, fee,
                        confidence, edge, now, close_time))
            details["reason"] = reason or (f"{cfg.confidence_threshold:.0%} confidence + estimated value rule: simulated entry" if cfg.paper_entry_policy == "value"
                                            else f"{cfg.confidence_threshold:.0%} confidence rule: simulated entry" if confidence_only
                                            else "confidence, edge, liquidity and risk checks passed")
            self.db.execute("INSERT INTO paper_decisions VALUES (?,?,?) "
                            "ON CONFLICT(ticker) DO UPDATE SET decided_at=excluded.decided_at,details=excluded.details", (
                ticker, now, json.dumps(details, allow_nan=False)))
        return details

    def pending(self, now: float) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM paper_orders WHERE status='open' AND close_time <= ? ORDER BY close_time",
            (now,))]

    def settle(self, ticker: str, official_outcome: str, now: float) -> bool:
        if official_outcome not in ("yes", "no"):
            raise ValueError("Need an official binary outcome; spot prices cannot settle contracts")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM paper_orders WHERE ticker=? AND status='open'",
                                  (ticker,)).fetchone()
            if row is None or now < row["close_time"]:
                return False
            payout = row["quantity"] * UNITS if row["side"] == official_outcome else 0
            self.db.execute("""UPDATE paper_orders SET status='settled', outcome=?, payout=?,
                settled_at=? WHERE ticker=? AND status='open'""", (official_outcome, payout, now, ticker))
        return True

    def recent_decisions(self, limit: int = 10) -> list[dict]:
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT details FROM paper_decisions ORDER BY decided_at DESC LIMIT ?", (limit,))]

    def recent_orders(self, limit: int = 30) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM paper_orders ORDER BY opened_at DESC LIMIT ?", (limit,))]
