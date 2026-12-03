"""Expiring trade drafts and signed browser handoff; never submits a purchase."""

from __future__ import annotations

import base64
import json
import math
import os
import sqlite3
import time
import uuid
from decimal import Decimal
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from .data import market_window
from .paper import Settings, units, UNITS
from .robinhood import RobinhoodContract, validate_event_url
from .timing import validate_horizon


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class DraftSigner:
    def __init__(self, root: Path):
        key_path = root / "data/review-signing-key.pem"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            raw = key_path.read_bytes()
        except FileNotFoundError:
            key = ec.generate_private_key(ec.SECP256R1())
            raw = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            # Exclusive creation also handles two desktop launches racing.
            try:
                fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(raw)
            except FileExistsError:
                raw = key_path.read_bytes()
        self.key = serialization.load_pem_private_key(raw, password=None)
        if not isinstance(self.key, ec.EllipticCurvePrivateKey) or not isinstance(self.key.curve, ec.SECP256R1):
            raise ValueError("Invalid local draft-signing key")

    def install_public_key(self, extension_dir: Path) -> None:
        public = self.key.public_key().public_numbers()
        jwk = {"kty": "EC", "crv": "P-256", "x": b64(public.x.to_bytes(32, "big")),
               "y": b64(public.y.to_bytes(32, "big")), "ext": True}
        extension_dir.mkdir(parents=True, exist_ok=True)
        target = extension_dir / "trusted-key.js"
        text = "globalThis.BTC15_PUBLIC_KEY = " + json.dumps(jwk) + ";\n"
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            temp = target.with_name(target.name + f".{os.getpid()}.tmp")
            temp.write_text(text, encoding="utf-8")
            temp.replace(target)

    def handoff_url(self, ticket: dict, now: float) -> str:
        if ticket.get("synthetic") or ticket.get("version") != 2:
            raise ValueError("Demo drafts cannot be handed to Robinhood")
        seconds = validate_horizon(ticket.get("decision_seconds_before_close"))
        cutoff = ticket["close_time"] - seconds
        if not cutoff <= ticket["created_at"] < ticket["expires_at"] <= cutoff + 30:
            raise ValueError("Draft does not match its trained decision horizon")
        if not ticket["created_at"] - 2 <= now < ticket["expires_at"] <= ticket["created_at"] + 30:
            raise ValueError("Draft expired or has an invalid lifetime")
        url = validate_event_url(ticket["url"])
        raw = json.dumps(ticket, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        signature = self.key.sign(raw, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(signature)
        compact_signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return url + "#btc15=" + b64(raw) + "." + b64(compact_signature)


def build_ticket(decision: dict, reference: dict, rh: RobinhoodContract,
                 cfg: Settings, now: float) -> dict:
    start, end, strike = market_window(reference)
    seconds = validate_horizon(decision.get("decision_seconds_before_close"))
    cutoff = end - seconds
    if decision.get("action") != "PAPER_BUY":
        raise ValueError("Reference strategy did not qualify this window")
    if cfg.forecast_schedule != "every_minute" and seconds != cfg.remaining_seconds:
        raise ValueError("Forecast and review decision horizon do not match")
    if not cutoff <= now < cutoff + cfg.entry_grace_seconds:
        raise ValueError("Review opportunity has expired")
    if rh.symbol != reference["ticker"] or rh.target != strike or rh.start != start or rh.close != end:
        raise ValueError("Robinhood contract does not match the forecast")
    if not -2 <= now - rh.quote_at <= cfg.max_quote_age_seconds:
        raise ValueError("Robinhood public quote is stale; no draft will be prepared")
    p = float(decision["p_yes"])
    if not math.isfinite(p) or not 0 <= p <= 1:
        raise ValueError("Invalid probability")
    side = "yes" if p >= 0.5 else "no"
    confidence = p if side == "yes" else 1 - p
    if side != decision["side"] or confidence < cfg.confidence_threshold:
        raise ValueError("Forecast does not meet the chosen-side threshold")
    bid, ask = rh.quote(side)
    if ask >= cfg.max_entry_ask:
        raise ValueError(f"Robinhood ask must be below ${cfg.max_entry_ask:.2f}")
    if cfg.paper_entry_policy != "confidence" and ask - bid > cfg.max_spread + 1e-9:
        raise ValueError("Robinhood spread is above the configured limit")
    limit = rh.round_price_up(ask + cfg.slippage_per_contract)
    all_in = Decimal(str(limit)) + Decimal(str(cfg.fee_per_contract))
    if cfg.paper_entry_policy != "confidence" and (all_in >= 1 or confidence - float(all_in) + 1e-12 < cfg.minimum_edge):
        raise ValueError("Robinhood price has insufficient estimated edge after costs")
    per_contract = units(float(all_in))
    quantity = min(int(decision["quantity"]), units(cfg.max_spend_per_trade) // per_contract)
    if quantity < 1:
        raise ValueError("Draft exceeds the configured per-trade budget")
    return {
        "version": 2, "synthetic": False, "id": str(uuid.uuid4()),
        "decision_seconds_before_close": seconds,
        "created_at": now, "expires_at": cutoff + cfg.entry_grace_seconds,
        "ticker": rh.symbol, "event_id": rh.event_id, "contract_id": rh.contract_id,
        "title": rh.title, "url": rh.url, "target": strike,
        "window_start": start, "close_time": end, "p_yes": p, "side": side,
        "confidence": confidence, "quote_at": rh.quote_at,
        "observed_bid": bid, "observed_ask": ask, "limit_price": limit,
        "quantity": quantity, "estimated_fee_per_contract": cfg.fee_per_contract,
        "estimated_total": quantity * per_contract / UNITS,
        "maximum_spend": cfg.max_spend_per_trade,
        "estimated_edge": confidence - float(all_in), "model_id": decision["model_id"],
        "reference_liquidity_only": True,
        "note": "Draft only. Review Robinhood's current price and fees; buy in Robinhood yourself.",
    }


def recheck_ticket(ticket: dict, rh: RobinhoodContract, cfg: Settings, now: float) -> dict:
    seconds = validate_horizon(ticket.get("decision_seconds_before_close"))
    if (ticket.get("version") != 2
            or (cfg.forecast_schedule != "every_minute" and seconds != cfg.remaining_seconds)):
        raise ValueError("Draft and configured decision horizon do not match")
    if ticket.get("synthetic") or not now < ticket["expires_at"]:
        raise ValueError("Draft expired; wait for the next verified signal")
    if (ticket["ticker"], ticket["contract_id"], ticket["event_id"], ticket["target"], ticket["close_time"]) != (
            rh.symbol, rh.contract_id, rh.event_id, rh.target, rh.close):
        raise ValueError("Robinhood contract identity changed")
    if not -2 <= now - rh.quote_at <= cfg.max_quote_age_seconds:
        raise ValueError("Robinhood quote is too old to hand off")
    bid, ask = rh.quote(ticket["side"])
    if ask >= cfg.max_entry_ask:
        raise ValueError(f"Robinhood ask must be below ${cfg.max_entry_ask:.2f}")
    if ask > ticket["limit_price"] + 1e-9 or (cfg.paper_entry_policy != "confidence" and ask - bid > cfg.max_spread + 1e-9):
        raise ValueError("Robinhood price or spread moved beyond the approved draft")
    if (ticket["confidence"] < cfg.confidence_threshold
            or (cfg.paper_entry_policy != "confidence" and ticket["estimated_edge"] + 1e-12 < cfg.minimum_edge)
            or ticket["estimated_total"] > cfg.max_spend_per_trade + 1e-9):
        raise ValueError("Draft does not meet the current settings")
    return {**ticket, "quote_at": rh.quote_at, "observed_bid": bid, "observed_ask": ask}


class ReviewStore:
    """Review history records handoffs, never broker orders or assumed fills."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY, ticker TEXT UNIQUE NOT NULL,
                created_at REAL NOT NULL, expires_at REAL NOT NULL,
                state TEXT NOT NULL, handoff_at REAL, estimated_cost INTEGER NOT NULL,
                ticket TEXT NOT NULL, message TEXT NOT NULL DEFAULT ''
            );
        """)

    def put(self, ticket: dict) -> bool:
        with self.db:
            cursor = self.db.execute("INSERT OR IGNORE INTO drafts VALUES (?,?,?,?,'ready',NULL,?,?, '')", (
                ticket["id"], ticket["ticker"], ticket["created_at"], ticket["expires_at"],
                units(ticket["estimated_total"]), json.dumps(ticket, allow_nan=False)))
        return cursor.rowcount == 1

    def expire(self, now: float) -> None:
        with self.db:
            self.db.execute("UPDATE drafts SET state='expired',message='Decision window ended' "
                            "WHERE state='ready' AND expires_at<=?", (now,))

    def get(self, draft_id: str) -> dict:
        row = self.db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None:
            raise ValueError("Draft not found")
        return {**dict(row), "ticket": json.loads(row["ticket"])}

    def recent(self, now: float) -> list[dict]:
        self.expire(now)
        return [{**dict(row), "ticket": json.loads(row["ticket"])} for row in self.db.execute(
            "SELECT * FROM drafts ORDER BY created_at DESC LIMIT 30")]

    def dismiss(self, draft_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE drafts SET state='dismissed',message='Dismissed by you' "
                            "WHERE id=? AND state='ready'", (draft_id,))

    def cancel_ready(self, message: str) -> None:
        with self.db:
            self.db.execute("UPDATE drafts SET state='dismissed',message=? WHERE state='ready'", (message,))

    def reserve_handoff(self, ticket: dict, cfg: Settings, now: float) -> None:
        started = time.monotonic()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            now += time.monotonic() - started
            row = self.get(ticket["id"])
            if row["state"] != "ready" or now >= row["expires_at"]:
                raise ValueError("Draft already handled or expired")
            original = row["ticket"]
            immutable = ("ticker", "event_id", "contract_id", "target", "side", "quantity",
                         "limit_price", "estimated_total", "model_id", "expires_at",
                         "version", "decision_seconds_before_close")
            if any(ticket.get(k) != original.get(k) for k in immutable):
                raise ValueError("Draft terms changed during handoff")
            if now - ticket["quote_at"] > cfg.max_quote_age_seconds:
                raise ValueError("Quote expired while waiting for the review ledger")
            spent = self.db.execute("SELECT COALESCE(SUM(estimated_cost),0) FROM drafts "
                                    "WHERE handoff_at>=?", (now // 86400 * 86400,)).fetchone()[0]
            if spent + row["estimated_cost"] > units(cfg.daily_loss_limit):
                raise ValueError("Daily draft budget reached; no more handoffs today (UTC)")
            self.db.execute("UPDATE drafts SET state='handed_off',handoff_at=?,ticket=?, "
                            "message='Opened for manual review; fill is unknown' WHERE id=?", (
                                now, json.dumps(ticket, allow_nan=False), ticket["id"]))

    def handoff_failed(self, draft_id: str, message: str) -> None:
        with self.db:
            self.db.execute("UPDATE drafts SET state='open_failed',message=? WHERE id=?", (message, draft_id))
