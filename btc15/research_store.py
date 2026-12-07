"""Observed-at timestamps keep research joins causal and missing feeds explicit."""

import json
import math
from pathlib import Path
import sqlite3


RAW_RETENTION_DAYS = 30  # Preserve multiple weeks for microstructure/settlement research.


class ResearchStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30.0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS samples (
                source TEXT, sample_id TEXT, event_at REAL NOT NULL, available_at REAL NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY(source,sample_id));
            CREATE INDEX IF NOT EXISTS samples_asof ON samples(source,available_at,event_at);
            CREATE INDEX IF NOT EXISTS samples_event_asof ON samples(source,event_at DESC,available_at DESC);
            CREATE INDEX IF NOT EXISTS samples_available_at ON samples(available_at);
            CREATE TABLE IF NOT EXISTS trades (
                venue TEXT, trade_id TEXT, event_at REAL NOT NULL, received_at REAL NOT NULL,
                price REAL NOT NULL, size REAL NOT NULL, taker_side TEXT NOT NULL,
                PRIMARY KEY(venue,trade_id));
            CREATE INDEX IF NOT EXISTS trades_received_at ON trades(received_at);
            CREATE TABLE IF NOT EXISTS feed_status (
                source TEXT PRIMARY KEY, checked_at REAL, state TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS calendar_events (
                event_id TEXT, known_at REAL, starts_at REAL, title TEXT, source TEXT,
                PRIMARY KEY(event_id,known_at));
        """)

    def sample(self, source, sample_id, event_at, available_at, payload):
        if not all(math.isfinite(x) for x in (event_at, available_at)) or event_at > available_at + 2:
            raise ValueError("Invalid or future observation timestamp")
        self.db.execute("INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?)", (
            source, str(sample_id), event_at, available_at, json.dumps(payload, allow_nan=False)))

    def latest(self, source, as_of, max_age):
        row = self.db.execute("SELECT * FROM samples WHERE source=? AND available_at<=? AND event_at<=? "
                              "ORDER BY event_at DESC,available_at DESC LIMIT 1", (source, as_of, as_of)).fetchone()
        if row is None or as_of - row["event_at"] > max_age:
            return None
        return {**dict(row), "payload": json.loads(row["payload"])}

    def status(self, source, now, state, detail):
        with self.db:
            self.db.execute("INSERT INTO feed_status VALUES (?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
                            "checked_at=excluded.checked_at,state=excluded.state,detail=excluded.detail",
                            (source, now, state, str(detail)[:300]))

    def try_status(self, source, now, state, detail) -> bool:
        """Best-effort feed status update that never kills background collector threads on DB contention."""
        try:
            self.status(source, now, state, detail)
            return True
        except sqlite3.Error:
            return False

    def prune(self, now, retention_days=RAW_RETENTION_DAYS, batch_size=10000):
        cutoff = now - retention_days * 86400
        while True:
            with self.db:
                cur = self.db.execute(
                    "DELETE FROM trades WHERE rowid IN (SELECT rowid FROM trades WHERE received_at<? LIMIT ?)",
                    (cutoff, batch_size),
                )
                deleted = cur.rowcount
            if deleted < batch_size:
                break
        while True:
            with self.db:
                cur = self.db.execute(
                    "DELETE FROM samples WHERE rowid IN "
                    "(SELECT rowid FROM samples WHERE available_at<? AND source NOT LIKE 'news_%' LIMIT ?)",
                    (cutoff, batch_size),
                )
                deleted = cur.rowcount
            if deleted < batch_size:
                break

    def close(self):
        self.db.close()
