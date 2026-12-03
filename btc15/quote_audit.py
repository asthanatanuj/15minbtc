"""Prospective quote observations: do prices move after a forecast is recorded?"""

import json
from pathlib import Path
import sqlite3


class QuoteAudit:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, cutoff INTEGER NOT NULL,
                model_id TEXT NOT NULL, predicted_at REAL NOT NULL, observed_at REAL NOT NULL,
                quote_at REAL NOT NULL, close_time INTEGER NOT NULL,
                side TEXT NOT NULL, confidence REAL NOT NULL, entry_ask REAL NOT NULL,
                fee REAL NOT NULL, slippage REAL NOT NULL, net_edge REAL NOT NULL,
                UNIQUE(ticker,cutoff,model_id)
            );
            CREATE TABLE IF NOT EXISTS followups (
                signal_id INTEGER NOT NULL, horizon INTEGER NOT NULL,
                quote_at REAL NOT NULL, observed_at REAL NOT NULL, bid REAL NOT NULL,
                PRIMARY KEY(signal_id,horizon)
            );
        """)

    def observe(self, forecast: dict, quote: dict, cfg, now: float):
        if (quote["ticker"] != forecast["ticker"] or not -2 <= now - quote["quote_at"] <= cfg.max_quote_age_seconds
                or not forecast["forecast_cutoff"] <= now < forecast["forecast_cutoff"] + 60):
            return
        with self.db:
            # A stale pre-forecast quote would manufacture an apparent lead.
            if quote["quote_at"] >= forecast["forecast_created_at"]:
                side = forecast["side"]
                bid, ask = quote.get(side + "_bid"), quote.get(side + "_ask")
                if bid is not None and ask is not None and 0 < bid <= ask < 1:
                    net = forecast["confidence"] - ask - cfg.fee_per_contract - cfg.slippage_per_contract
                    self.db.execute("INSERT OR IGNORE INTO signals VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                        quote["ticker"], forecast["forecast_cutoff"], forecast["model_id"],
                        forecast["forecast_created_at"], now, quote["quote_at"], forecast["close_time"], side,
                        forecast["confidence"], ask, cfg.fee_per_contract, cfg.slippage_per_contract, net))
            pending = self.db.execute("SELECT * FROM signals WHERE ticker=? AND quote_at>=?", (
                quote["ticker"], now - 90)).fetchall()
            for signal in pending:
                bid, ask = quote.get(signal["side"] + "_bid"), quote.get(signal["side"] + "_ask")
                if bid is None or ask is None or not 0 < bid <= ask < 1:
                    continue
                for horizon in (30, 60):
                    due = signal["quote_at"] + horizon
                    if due <= quote["quote_at"] <= due + 15 and quote["quote_at"] < signal["close_time"]:
                        self.db.execute("INSERT OR IGNORE INTO followups VALUES (?,?,?,?,?)", (
                            signal["id"], horizon, quote["quote_at"], now, bid))

    def report(self, threshold=.8, edge=.03):
        report = {"observed_forecasts": self.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0],
                  "confidence_threshold": threshold, "minimum_net_edge": edge, "followups": {},
                  "note": "Fresh public Robinhood quotes only. Prospective observations, not actual fills or proof of predictive skill."}
        for horizon in (30, 60):
            rows = self.db.execute("SELECT s.*,f.bid FROM signals s JOIN followups f ON f.signal_id=s.id "
                                   "WHERE f.horizon=? AND s.confidence>=? AND s.net_edge>=?", (horizon, threshold, edge)).fetchall()
            moves = [r["bid"] - r["entry_ask"] for r in rows]
            net = [r["bid"] - r["entry_ask"] - 2 * r["fee"] - 2 * r["slippage"] for r in rows]
            report["followups"][str(horizon)] = {
                "count": len(rows), "contracts": len({r["ticker"] for r in rows}),
                "bid_above_entry_ask_fraction": sum(x > 0 for x in moves) / len(rows) if rows else None,
                "mean_price_change": sum(moves) / len(rows) if rows else None,
                "mean_change_after_assumed_round_trip_costs": sum(net) / len(rows) if rows else None}
        return report
