"""Read-only live [30, 90]s BRTI order-book depth shadow watcher.

Observes live Kalshi Direct and Polymarket US order books in the final 30-90 seconds,
evaluates causal average_moments + 5s post-delay no-deterioration rechecks, records
top-of-book executable size (ask_size), and settles against official outcomes.

Strictly isolated in data/late_window_shadow.sqlite3. Never places orders and never
modifies config.json, trial artifacts, or the running uncertainty-2026-11-30-v1 study.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
import json
import math
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

import numpy as np
from scipy.special import ndtr

from .terminal_backtest import BUDGET, entry_fee, size_contracts
from .data import KALSHI_BASE, PublicClient, market_window
from .model import write_json
from .paper import Book, parse_book
from .polymarket_us import PolymarketUS
from .settlement_research import average_moments
from .uncertainty import UncertaintyReader, probabilities

ROOT = Path(__file__).resolve().parent.parent


def compute_late_window_probability(
    reader: UncertaintyReader,
    strike: float,
    close_time: float,
    now: float,
    uncertainty_model: dict,
) -> dict | None:
    """Causal average_moments probability using live BRTI + 5s adaptive volatility."""
    remaining = float(close_time) - float(now)
    if not (0.0 < remaining <= 960.0) or not math.isfinite(strike) or strike <= 0:
        return None
    try:
        index = reader.latest("brti", now)
        spot = float(index["payload"]["value"])
        stats = reader.statistics(now)
        integral = reader.integral(close_time - 60.0, now) if remaining < 60.0 else None
    except (ValueError, KeyError, TypeError):
        return None

    if spot <= 0 or not math.isfinite(spot):
        return None
    sigma = spot * math.sqrt(float(stats["adaptive_variance"])) / 10000.0
    mean, variance = average_moments(spot, sigma, remaining, observed_integral=integral)
    if variance <= 0:
        return None

    z = (mean - strike) / math.sqrt(variance)
    family = uncertainty_model.get("family", "normal")
    sd_scale = float(uncertainty_model.get("sd_scale", 1.0))
    p_yes = float(probabilities(z, family, sd_scale))
    raw_p_yes = float(np.clip(ndtr(z), 1e-6, 1.0 - 1e-6))
    return {
        "p_yes": p_yes,
        "raw_p_yes": raw_p_yes,
        "spot": spot,
        "adaptive_variance": float(stats["adaptive_variance"]),
        "index_at": float(index["event_at"]),
        "remaining_s": remaining,
    }


def evaluate_quote_candidate(
    p_yes: float,
    book: Book,
    venue: str,
    *,
    now: float,
    min_prob: float = 0.80,
    min_net_edge: float = 0.03,
    max_ask: float = 0.90,
    max_spread: float = 0.05,
    max_book_age_s: float = 5.0,
    budget: Decimal = BUDGET,
) -> dict:
    """Evaluate a live order-book snapshot against 1-leg venue fees and depth."""
    side = "YES" if p_yes >= 0.5 else "NO"
    prob = p_yes if side == "YES" else (1.0 - p_yes)
    ask_f = book.yes_ask if side == "YES" else book.no_ask
    bid_f = book.yes_bid if side == "YES" else book.no_bid
    ask_size = book.yes_ask_size if side == "YES" else book.no_ask_size
    spread = ask_f - bid_f
    book_age = max(0.0, now - book.as_of)

    ask_d = Decimal(str(round(ask_f, 2)))
    desired_qty = size_contracts(ask_d, venue, budget=budget)
    fee_tot = entry_fee(ask_d, desired_qty, venue) if desired_qty > 0 else Decimal("0.00")
    fee_per_c = float(fee_tot / Decimal(desired_qty)) if desired_qty > 0 else 0.0
    net_edge = prob - float(ask_d) - fee_per_c
    executable_qty = min(desired_qty, math.floor(ask_size)) if desired_qty > 0 else 0

    reason = None
    if book_age > max_book_age_s:
        reason = f"stale_book:{book_age:.2f}s"
    elif prob < min_prob:
        reason = f"low_prob:{prob:.3f}"
    elif not (0.0 < ask_f < max_ask):
        reason = f"ask_cap:{ask_f:.2f}"
    elif spread < 0.0 or spread > max_spread + 1e-9:
        reason = f"wide_spread:{spread:.2f}"
    elif desired_qty <= 0:
        reason = "zero_budget_qty"
    elif net_edge < min_net_edge:
        reason = f"low_edge:{net_edge:.4f}"
    elif executable_qty <= 0:
        reason = f"no_depth:{ask_size:.2f}"

    return {
        "eligible": reason is None,
        "reason": reason,
        "side": side,
        "prob": round(prob, 6),
        "ask": float(ask_d),
        "bid": float(round(bid_f, 2)),
        "spread": round(spread, 4),
        "ask_size": float(ask_size),
        "book_age_s": round(book_age, 3),
        "fee_per_contract": round(fee_per_c, 6),
        "net_edge": round(net_edge, 6),
        "desired_qty": desired_qty,
        "executable_qty": executable_qty,
        "depth_constrained": executable_qty < desired_qty,
    }


class ShadowDepthStore:
    """Isolated SQLite store for [30, 90]s live order-book depth shadow validation."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10.0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS shadow_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                venue TEXT NOT NULL,
                ticker TEXT NOT NULL,
                observed_at REAL NOT NULL,
                close_time INTEGER NOT NULL,
                remaining_s REAL NOT NULL,
                strike REAL NOT NULL,
                spot REAL NOT NULL,
                p_yes REAL NOT NULL,
                side TEXT NOT NULL,
                ask REAL NOT NULL,
                bid REAL NOT NULL,
                ask_size REAL NOT NULL,
                spread REAL NOT NULL,
                fee_per_contract REAL NOT NULL,
                net_edge REAL NOT NULL,
                eligible INTEGER NOT NULL,
                reason TEXT
            );
            CREATE TABLE IF NOT EXISTS shadow_attempts (
                venue TEXT NOT NULL,
                ticker TEXT NOT NULL,
                signal_at REAL NOT NULL,
                recheck_due REAL NOT NULL,
                close_time INTEGER NOT NULL,
                strike REAL NOT NULL,
                side TEXT NOT NULL,
                signal_prob REAL NOT NULL,
                signal_ask REAL NOT NULL,
                signal_ask_size REAL NOT NULL,
                signal_net_edge REAL NOT NULL,
                state TEXT NOT NULL,
                recheck_at REAL,
                recheck_reason TEXT,
                PRIMARY KEY (venue, ticker)
            );
            CREATE TABLE IF NOT EXISTS shadow_entries (
                venue TEXT NOT NULL,
                ticker TEXT NOT NULL,
                entered_at REAL NOT NULL,
                close_time INTEGER NOT NULL,
                strike REAL NOT NULL,
                side TEXT NOT NULL,
                prob REAL NOT NULL,
                fill_ask REAL NOT NULL,
                fill_bid REAL NOT NULL,
                fill_ask_size REAL NOT NULL,
                desired_qty INTEGER NOT NULL,
                executable_qty INTEGER NOT NULL,
                depth_constrained INTEGER NOT NULL,
                desired_cost REAL NOT NULL,
                depth_capped_cost REAL NOT NULL,
                net_edge REAL NOT NULL,
                status TEXT NOT NULL,
                outcome TEXT,
                desired_pnl REAL,
                depth_capped_pnl REAL,
                settled_at REAL,
                PRIMARY KEY (venue, ticker)
            );
            """
        )

    def log_snapshot(self, venue: str, ticker: str, observed_at: float, close_time: int, strike: float, prob_info: dict, ev: dict) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO shadow_snapshots
                   (venue, ticker, observed_at, close_time, remaining_s, strike, spot,
                    p_yes, side, ask, bid, ask_size, spread, fee_per_contract, net_edge, eligible, reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    venue,
                    ticker,
                    observed_at,
                    close_time,
                    prob_info["remaining_s"],
                    strike,
                    prob_info["spot"],
                    prob_info["p_yes"],
                    ev["side"],
                    ev["ask"],
                    ev["bid"],
                    ev["ask_size"],
                    ev["spread"],
                    ev["fee_per_contract"],
                    ev["net_edge"],
                    int(ev["eligible"]),
                    ev["reason"],
                ),
            )

    def has_attempt_or_entry(self, venue: str, ticker: str) -> bool:
        a = self.db.execute(
            "SELECT 1 FROM shadow_attempts WHERE venue=? AND ticker=?", (venue, ticker)
        ).fetchone()
        e = self.db.execute(
            "SELECT 1 FROM shadow_entries WHERE venue=? AND ticker=?", (venue, ticker)
        ).fetchone()
        return a is not None or e is not None

    def create_attempt(
        self,
        venue: str,
        ticker: str,
        now: float,
        delay_s: float,
        close_time: int,
        strike: float,
        ev: dict,
    ) -> bool:
        with self.db:
            cur = self.db.execute(
                """INSERT OR IGNORE INTO shadow_attempts
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)""",
                (
                    venue,
                    ticker,
                    now,
                    now + delay_s,
                    close_time,
                    strike,
                    ev["side"],
                    ev["prob"],
                    ev["ask"],
                    ev["ask_size"],
                    ev["net_edge"],
                    "pending",
                ),
            )
            return cur.rowcount == 1

    def pending_attempts(self, now: float) -> list[dict]:
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM shadow_attempts WHERE state='pending' AND recheck_due <= ?",
                (now,),
            ).fetchall()
        ]

    def complete_attempt_rejected(self, venue: str, ticker: str, now: float, reason: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE shadow_attempts SET state='rejected', recheck_at=?, recheck_reason=? "
                "WHERE venue=? AND ticker=? AND state='pending'",
                (now, reason, venue, ticker),
            )

    def promote_attempt_to_entry(
        self,
        venue: str,
        ticker: str,
        now: float,
        close_time: int,
        strike: float,
        ev: dict,
    ) -> None:
        ask_d = Decimal(str(ev["ask"]))
        d_qty = int(ev["desired_qty"])
        e_qty = int(ev["executable_qty"])
        d_cost = float(Decimal(d_qty) * ask_d + entry_fee(ask_d, d_qty, venue))
        e_cost = float(Decimal(e_qty) * ask_d + entry_fee(ask_d, e_qty, venue)) if e_qty > 0 else 0.0
        with self.db:
            self.db.execute(
                "UPDATE shadow_attempts SET state='entered', recheck_at=?, recheck_reason='passed' "
                "WHERE venue=? AND ticker=? AND state='pending'",
                (now, venue, ticker),
            )
            self.db.execute(
                """INSERT OR IGNORE INTO shadow_entries VALUES
                   (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',NULL,NULL,NULL,NULL)""",
                (
                    venue,
                    ticker,
                    now,
                    close_time,
                    strike,
                    ev["side"],
                    ev["prob"],
                    ev["ask"],
                    ev["bid"],
                    ev["ask_size"],
                    d_qty,
                    e_qty,
                    int(ev["depth_constrained"]),
                    round(d_cost, 4),
                    round(e_cost, 4),
                    ev["net_edge"],
                ),
            )

    def pending_settlements(self, now: float) -> list[dict]:
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM shadow_entries WHERE status='open' AND close_time <= ?",
                (now,),
            ).fetchall()
        ]

    def settle_entry(self, venue: str, ticker: str, official_outcome: str, now: float) -> bool:
        if official_outcome not in ("yes", "no"):
            raise ValueError("Official settlement outcome required")
        with self.db:
            row = self.db.execute(
                "SELECT * FROM shadow_entries WHERE venue=? AND ticker=? AND status='open'",
                (venue, ticker),
            ).fetchone()
            if row is None or now < row["close_time"]:
                return False
            won = row["side"].lower() == official_outcome
            d_pnl = (float(row["desired_qty"]) if won else 0.0) - float(row["desired_cost"])
            e_pnl = (float(row["executable_qty"]) if won else 0.0) - float(row["depth_capped_cost"])
            self.db.execute(
                """UPDATE shadow_entries
                   SET status='settled', outcome=?, desired_pnl=?, depth_capped_pnl=?, settled_at=?
                   WHERE venue=? AND ticker=? AND status='open'""",
                (
                    official_outcome,
                    round(d_pnl, 4),
                    round(e_pnl, 4),
                    now,
                    venue,
                    ticker,
                ),
            )
            return True

    def summary(self) -> dict:
        attempts = [
            dict(r)
            for r in self.db.execute(
                "SELECT venue, state, COUNT(*) n FROM shadow_attempts GROUP BY venue, state"
            ).fetchall()
        ]
        entries = [
            dict(r)
            for r in self.db.execute("SELECT * FROM shadow_entries ORDER BY entered_at DESC").fetchall()
        ]
        by_venue: dict[str, dict] = {}
        for row in entries:
            v = by_venue.setdefault(
                row["venue"],
                {
                    "open": 0,
                    "settled": 0,
                    "wins": 0,
                    "losses": 0,
                    "depth_constrained": 0,
                    "desired_pnl": 0.0,
                    "depth_capped_pnl": 0.0,
                },
            )
            if row["depth_constrained"]:
                v["depth_constrained"] += 1
            if row["status"] == "settled":
                v["settled"] += 1
                dp = float(row["desired_pnl"] or 0.0)
                ep = float(row["depth_capped_pnl"] or 0.0)
                v["desired_pnl"] = round(v["desired_pnl"] + dp, 4)
                v["depth_capped_pnl"] = round(v["depth_capped_pnl"] + ep, 4)
                if dp > 0:
                    v["wins"] += 1
                else:
                    v["losses"] += 1
            else:
                v["open"] += 1
        snap_count = self.db.execute("SELECT COUNT(*) FROM shadow_snapshots").fetchone()[0]
        recent_snapshots = [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM shadow_snapshots ORDER BY observed_at DESC LIMIT 20"
            ).fetchall()
        ]
        recent_attempts = [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM shadow_attempts ORDER BY signal_at DESC LIMIT 20"
            ).fetchall()
        ]
        return {
            "snapshots": int(snap_count),
            "attempts": attempts,
            "by_venue": by_venue,
            "recent_entries": entries[:20],
            "recent_snapshots": recent_snapshots,
            "recent_attempts": recent_attempts,
        }

    def close(self) -> None:
        self.db.close()


def render_shadow_report(
    root: Path,
    store: ShadowDepthStore,
    note: str = "",
    *,
    live_targets: list[dict] | None = None,
    errors: list[str] | None = None,
) -> dict:
    summary = store.summary()
    now = time.time()
    payload = {
        "updated_at": now,
        "window_seconds": [30, 90],
        "delay_seconds": 5.0,
        "note": note,
        "live_targets": live_targets or [],
        "errors": errors or [],
        **summary,
    }
    out_dir = root / "data" / "reports" / "late_window_shadow"
    out_dir.mkdir(parents=True, exist_ok=True)
    for attempt in range(5):
        try:
            write_json(out_dir / "status.json", payload)
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)

    tz = ZoneInfo("America/Los_Angeles")
    local = datetime.fromtimestamp(now, tz).strftime("%b %d %I:%M:%S %p PST")

    def fmt_ts(ts: float | None) -> str:
        if not ts:
            return "-"
        return datetime.fromtimestamp(float(ts), tz).strftime("%I:%M:%S %p")

    live_rows_html = ""
    for lt in live_targets or []:
        rem_s = float(lt.get("remaining_s", 0.0))
        if rem_s > 90.0:
            win_badge = f"Opens in {int(rem_s - 90)}s"
        elif rem_s >= 30.0:
            win_badge = f"ACTIVE ({int(rem_s)}s left)"
        else:
            win_badge = f"Settling ({int(rem_s)}s left)"
        p_yes = lt.get("p_yes")
        spot = lt.get("spot")
        ask_val = lt.get("ask")
        ask_sz = lt.get("ask_size")
        edge_val = lt.get("net_edge")
        live_rows_html += (
            f"<tr><td>{escape(str(lt.get('venue', '')))}</td>"
            f"<td>{escape(str(lt.get('ticker', '')))}</td>"
            f"<td>{escape(win_badge)}</td>"
            f"<td>${float(lt.get('strike', 0.0)):,.2f}</td>"
            f"<td>{f'${spot:,.2f}' if spot else '-'}</td>"
            f"<td>{f'{p_yes:.1%}' if p_yes is not None else '-'}</td>"
            f"<td>{escape(str(lt.get('side') or '-'))}</td>"
            f"<td>{f'{ask_val:.3f}' if ask_val is not None else '-'}</td>"
            f"<td>{f'{ask_sz:.1f}' if ask_sz is not None else '-'}</td>"
            f"<td>{f'{edge_val:+.2%}' if edge_val is not None else '-'}</td>"
            f"<td>{escape(str(lt.get('status_text', '-')))}</td></tr>"
        )

    rows_html = "".join(
        f"<tr><td>{escape(v)}</td><td>{d['settled']}</td><td>{d['open']}</td>"
        f"<td>{d['wins']}W/{d['losses']}L</td><td>{d['depth_constrained']}</td>"
        f"<td>${d['desired_pnl']:.2f}</td><td>${d['depth_capped_pnl']:.2f}</td></tr>"
        for v, d in sorted(summary["by_venue"].items())
    )

    def fmt_entry(e: dict) -> str:
        out_str = f" ({e['outcome']})" if e["outcome"] else ""
        dp = f"${e['desired_pnl']:+.2f}" if e["desired_pnl"] is not None else "-"
        ep = f"${e['depth_capped_pnl']:+.2f}" if e["depth_capped_pnl"] is not None else "-"
        return (
            f"<tr><td>{escape(fmt_ts(e['entered_at']))}</td><td>{escape(e['venue'])}</td>"
            f"<td>{escape(e['ticker'])}</td><td>{escape(e['side'])}</td>"
            f"<td>{e['prob']:.1%}</td><td>{e['fill_ask']:.2f}</td><td>{e['fill_ask_size']:.1f}</td>"
            f"<td>{e['executable_qty']}/{e['desired_qty']}</td><td>{e['net_edge']:+.2%}</td>"
            f"<td>{escape(e['status'])}{escape(out_str)}</td>"
            f"<td>{dp}</td><td>{ep}</td></tr>"
        )

    entries_html = "".join(fmt_entry(e) for e in summary.get("recent_entries", [])[:15])

    snaps_html = "".join(
        f"<tr><td>{escape(fmt_ts(s['observed_at']))}</td><td>{escape(s['venue'])}</td>"
        f"<td>{escape(s['ticker'])}</td><td>{s['remaining_s']:.0f}s</td>"
        f"<td>{escape(s['side'])}</td><td>{s['p_yes']:.1%}</td><td>{s['ask']:.2f}</td>"
        f"<td>{s['ask_size']:.1f}</td><td>{s['net_edge']:+.2%}</td>"
        f"<td>{'ELIGIBLE' if s['eligible'] else escape(str(s['reason'] or '-'))}</td></tr>"
        for s in summary.get("recent_snapshots", [])[:15]
    )

    err_html = (
        "<p style='color:#ff9b9b'><b>Recent errors:</b> " + escape(" | ".join(errors)) + "</p>"
        if errors
        else ""
    )

    html = (
        "<!doctype html><html lang='en'><meta charset='utf-8'><meta http-equiv='refresh' content='10'>"
        "<title>BTC15 [30, 90]s Live Depth Shadow</title>"
        "<style>body{background:#0b131d;color:#eff5fc;font:15px/1.5 system-ui;max-width:1220px;margin:28px auto;padding:0 20px}"
        "h2{margin-top:26px;font-size:18px;color:#7fe9ce}"
        "table{border-collapse:collapse;width:100%;margin:12px 0;font-size:14px}th,td{text-align:right;padding:7px 8px;border-bottom:1px solid #344357}"
        "th:first-child,td:first-child,th:nth-child(2),td:nth-child(2),th:nth-child(3),td:nth-child(3){text-align:left}"
        ".note{background:#142130;padding:12px 16px;border-radius:8px}</style>"
        f"<h1>BTC15 [30, 90]s Live Order-Book Depth Shadow</h1>"
        f"<p class='note'><b>Last updated:</b> {escape(local)} &middot; <b>[30, 90]s Snapshots logged:</b> {summary['snapshots']} &middot; {escape(note)}</p>"
        f"{err_html}"
        "<h2>Live Contract Monitor (refreshes every 10s)</h2>"
        "<table><tr><th>Venue</th><th>Contract</th><th>Window</th><th>Strike</th><th>BRTI Spot</th><th>Model P(YES)</th><th>Side</th><th>Ask</th><th>Ask Size</th><th>Net Edge</th><th>Screen</th></tr>"
        f"{live_rows_html or '<tr><td colspan=11>No active open contracts discovered right now.</td></tr>'}</table>"
        "<h2>Shadow P&amp;L Summary (5s recheck + official settlement)</h2>"
        "<table><tr><th>Venue</th><th>Settled</th><th>Open</th><th>W/L</th><th>Depth-Capped</th>"
        "<th>Desired $10 P&amp;L</th><th>Depth-Capped P&amp;L</th></tr>"
        f"{rows_html or '<tr><td colspan=7>No shadow entries recorded yet &mdash; entries trigger inside [30, 90]s when net edge &ge; 3% survives a 5s recheck.</td></tr>'}</table>"
        "<h2>Recent Shadow Entries</h2>"
        "<table><tr><th>Time</th><th>Venue</th><th>Contract</th><th>Side</th><th>Prob</th><th>Ask</th><th>Ask Size</th><th>Qty (Exec/Req)</th><th>Edge</th><th>Status</th><th>$10 P&amp;L</th><th>Depth P&amp;L</th></tr>"
        f"{entries_html or '<tr><td colspan=12>No shadow entries yet.</td></tr>'}</table>"
        "<h2>Recent [30, 90]s Order-Book Snapshots</h2>"
        "<table><tr><th>Time</th><th>Venue</th><th>Contract</th><th>Rem</th><th>Side</th><th>P(YES)</th><th>Ask</th><th>Ask Size</th><th>Net Edge</th><th>Screen</th></tr>"
        f"{snaps_html or '<tr><td colspan=10>Waiting for next [30, 90]s window...</td></tr>'}</table></html>"
    )
    for attempt in range(5):
        try:
            (out_dir / "live.html").write_text(html, encoding="utf-8")
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)
    return payload


class LateWindowShadowRunner:
    """Runs one poll cycle or continuous loop across Kalshi Direct & Polymarket US."""

    def __init__(
        self,
        root: Path = ROOT,
        *,
        delay_s: float = 5.0,
        min_rem_s: float = 30.0,
        max_rem_s: float = 90.0,
        enable_kalshi: bool = True,
        enable_polymarket_us: bool = True,
    ):
        self.root = Path(root)
        self.delay_s = delay_s
        self.min_rem_s = min_rem_s
        self.max_rem_s = max_rem_s
        self.enable_kalshi = enable_kalshi
        self.enable_polymarket_us = enable_polymarket_us
        self.model = json.loads((self.root / "artifacts" / "uncertainty" / "model.json").read_text())
        self.store = ShadowDepthStore(self.root / "data" / "late_window_shadow.sqlite3")
        self.reader = UncertaintyReader(self.root / "data" / "research.sqlite3")
        self.kalshi = PublicClient(timeout=5.0, retries=1) if enable_kalshi else None
        self.pmus = PolymarketUS(self.root) if enable_polymarket_us else None
        self.last_errors: list[str] = []

    def _active_targets(self, now: float) -> list[tuple[str, dict, float, float]]:
        targets: list[tuple[str, dict, float, float]] = []
        self.last_errors = []
        if self.kalshi is not None:
            try:
                reply = self.kalshi.get(
                    KALSHI_BASE,
                    "/markets",
                    {"series_ticker": "KXBTC15M", "status": "open", "limit": 20},
                )
                for m in reply.payload.get("markets", []):
                    try:
                        start, end, strike = market_window(m)
                        if start <= now < end:
                            targets.append(("kalshi_direct", m, end, strike))
                    except (ValueError, KeyError, TypeError):
                        continue
            except Exception as exc:
                self.last_errors.append(f"kalshi_targets:{type(exc).__name__}:{exc}")
        if self.pmus is not None:
            try:
                for m in self.pmus.open_markets(now):
                    try:
                        end = float(
                            datetime.fromisoformat(str(m["close_time"]).replace("Z", "+00:00")).timestamp()
                        )
                        strike = float(m["floor_strike"])
                        targets.append(("polymarket_us_api_promo", m, end, strike))
                    except (ValueError, KeyError, TypeError):
                        continue
            except Exception as exc:
                self.last_errors.append(f"pmus_targets:{type(exc).__name__}:{exc}")
        return targets

    def _fetch_book(self, venue: str, ticker: str) -> Book | None:
        try:
            if venue == "kalshi_direct" and self.kalshi is not None:
                return parse_book(self.kalshi.book(ticker))
            if venue == "polymarket_us_api_promo" and self.pmus is not None:
                return parse_book(self.pmus.book(ticker))
        except Exception as exc:
            self.last_errors.append(f"book({venue}):{type(exc).__name__}:{exc}")
            return None
        return None

    def _settle_open(self, now: float) -> None:
        for row in self.store.pending_settlements(now):
            venue, ticker = row["venue"], row["ticker"]
            try:
                if venue == "kalshi_direct" and self.kalshi is not None:
                    m = self.kalshi.market(ticker)
                elif venue == "polymarket_us_api_promo" and self.pmus is not None:
                    m = self.pmus.market(ticker)
                else:
                    continue
                if (
                    m.get("status") in ("finalized", "settled")
                    and not m.get("is_provisional", False)
                    and m.get("result") in ("yes", "no")
                ):
                    self.store.settle_entry(venue, ticker, m["result"], now)
            except Exception:
                continue

    def step(self, now: float | None = None) -> tuple[dict, float]:
        now = time.time() if now is None else float(now)
        self._settle_open(now)

        # 1. Process pending 5s post-delay rechecks first.
        for att in self.store.pending_attempts(now):
            venue, ticker = att["venue"], att["ticker"]
            rem = float(att["close_time"]) - now
            if rem < 15.0:
                self.store.complete_attempt_rejected(venue, ticker, now, "too_close_to_expiry")
                continue
            prob_info = compute_late_window_probability(
                self.reader, float(att["strike"]), float(att["close_time"]), now, self.model
            )
            book = self._fetch_book(venue, ticker)
            if prob_info is None or book is None:
                self.store.complete_attempt_rejected(venue, ticker, now, "missing_brti_or_book")
                continue
            ev = evaluate_quote_candidate(prob_info["p_yes"], book, venue, now=now, min_prob=0.0)
            if ev["side"] != att["side"]:
                self.store.complete_attempt_rejected(venue, ticker, now, "side_flipped")
                continue
            if not ev["eligible"]:
                self.store.complete_attempt_rejected(venue, ticker, now, str(ev["reason"]))
                continue
            self.store.promote_attempt_to_entry(
                venue, ticker, now, int(att["close_time"]), float(att["strike"]), ev
            )

        # 2. Check active markets (always populate live monitor; log snapshots/entries in [30, 90]s).
        targets = self._active_targets(now)
        min_next_wake = 10.0
        live_targets: list[dict] = []

        for venue, market, close_time, strike in targets:
            ticker = market["ticker"]
            rem = close_time - now
            prob_info = compute_late_window_probability(
                self.reader, strike, close_time, now, self.model
            )
            book = self._fetch_book(venue, ticker)
            ev = (
                evaluate_quote_candidate(prob_info["p_yes"], book, venue, now=now)
                if (prob_info is not None and book is not None)
                else None
            )
            live_targets.append(
                {
                    "venue": venue,
                    "ticker": ticker,
                    "remaining_s": round(rem, 1),
                    "strike": strike,
                    "spot": prob_info["spot"] if prob_info else None,
                    "p_yes": prob_info["p_yes"] if prob_info else None,
                    "side": ev["side"] if ev else None,
                    "ask": ev["ask"] if ev else None,
                    "ask_size": ev["ask_size"] if ev else None,
                    "net_edge": ev["net_edge"] if ev else None,
                    "status_text": (
                        "ELIGIBLE"
                        if (ev and ev["eligible"])
                        else (ev["reason"] if ev else "unavailable")
                    ),
                }
            )

            if rem > self.max_rem_s:
                min_next_wake = min(min_next_wake, max(1.0, rem - self.max_rem_s))
                continue
            if rem < self.min_rem_s:
                continue
            min_next_wake = min(min_next_wake, 1.0)

            if prob_info is None or ev is None:
                continue
            self.store.log_snapshot(venue, ticker, now, int(close_time), strike, prob_info, ev)
            if ev["eligible"] and not self.store.has_attempt_or_entry(venue, ticker):
                self.store.create_attempt(
                    venue, ticker, now, self.delay_s, int(close_time), strike, ev
                )
                min_next_wake = min(min_next_wake, 1.0)

        if self.store.pending_attempts(now + 10.0):
            min_next_wake = min(min_next_wake, 1.0)

        note = f"Active targets: {len(targets)} | Window: [{int(self.min_rem_s)}, {int(self.max_rem_s)}]s | Read-only depth shadow"
        status = render_shadow_report(
            self.root,
            self.store,
            note=note,
            live_targets=live_targets,
            errors=self.last_errors,
        )
        return status, max(0.5, min_next_wake)

    def close(self) -> None:
        self.reader.close()
        self.store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Live [30, 90]s BRTI order-book depth shadow watcher")
    parser.add_argument("--once", action="store_true", help="Run one poll cycle and exit")
    parser.add_argument("--no-polymarket-us", action="store_true", help="Poll Kalshi Direct only")
    args = parser.parse_args()

    runner = LateWindowShadowRunner(enable_polymarket_us=not args.no_polymarket_us)
    try:
        if args.once:
            status, _ = runner.step()
            print(json.dumps(status, indent=2))
            return 0
        while True:
            _, sleep_s = runner.step()
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        return 0
    finally:
        runner.close()


if __name__ == "__main__":
    raise SystemExit(main())
