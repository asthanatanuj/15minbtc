"""Small, bounded, read-only views of the existing collectors and research."""

import hashlib
import json
import math
import re
from pathlib import Path
import sqlite3
import time


def read_rows(path, sql, params=()):
    path = Path(path)
    if not path.is_file():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    deadline = time.monotonic() + 1.5
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    try:
        return [dict(row) for row in db.execute(sql, params)]
    finally:
        db.close()


def read_json(path):
    path = Path(path)
    if not path.is_file():
        return None
    if path.stat().st_size > 8_000_000:
        raise ValueError("This report is too large to preview")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def forecast_status(forecast, now=None, ticker=None):
    now = time.time() if now is None else now
    if not forecast:
        return {"state": "waiting", "message": "Waiting for the next recorded minute forecast."}
    try:
        issued = float(forecast.get("forecast_created_at") or 0)
        close = float(forecast.get("close_time") or 0)
        probability = forecast.get("p_yes")
        if (isinstance(probability, bool) or not isinstance(probability, (int, float)) or
                not 0 <= probability <= 1 or not math.isfinite(issued) or not math.isfinite(close)):
            raise ValueError("Invalid recorded forecast")
    except (ValueError, TypeError):
        return {"state": "waiting", "message": "Waiting for a valid recorded minute forecast."}
    age = now - issued
    current = (0 <= age <= 90 and now < close and
               (not ticker or ticker == forecast.get("ticker")))
    keys = ("ticker", "forecast_cutoff", "forecast_created_at", "target", "close_time",
            "model_id", "p_yes", "confidence", "regime", "probability_source",
            "model_age_days", "model_stale_research_only", "pattern_context")
    return {**{k: forecast.get(k) for k in keys}, "age_seconds": round(age, 1),
            "state": "current" if current else "delayed",
            "message": "Updated every minute" if current else "Last recorded forecast · waiting for fresh inputs"}


class Recordings:
    def __init__(self, source):
        self.root = Path(source)

    def forecast(self, ticker=None):
        # The original schema has no cutoff index: bound the rowid scan on large ledgers.
        rows = read_rows(self.root / "data/paper.sqlite3",
                         "SELECT details FROM minute_forecasts ORDER BY rowid DESC LIMIT 60")
        forecasts = [json.loads(r["details"]) for r in rows]
        if ticker:
            matching = [f for f in forecasts if f.get("ticker") == ticker]
            forecasts = matching or forecasts
        return max(forecasts, key=lambda f: f.get("forecast_created_at", 0), default=None)

    def feeds(self):
        rows = read_rows(self.root / "data/research.sqlite3",
                         "SELECT source,checked_at,state,detail FROM feed_status ORDER BY source")
        now = time.time()
        for row in rows:
            age = now - float(row["checked_at"] or 0)
            row["age_seconds"] = round(age, 1)
            limit = 120 if row["source"].startswith("news_") else 7200 if row["source"].startswith("calendar_") else 30
            row["health"] = ("waiting" if row["state"] in ("not_configured", "unavailable") else
                             "delayed" if age < -2 or age > limit else
                             "healthy" if row["state"] in ("collecting", "normal") else "error")
        return rows


DOCS = {
    "getting-started": ("Getting started", "APP_GUIDE.md", "Start here"),
    "remote-access": ("Remote access and sign in", "REMOTE_ACCESS.md", "Start here"),
    "original-platform": ("Original BTC15 platform", "LEGACY_README.md", "Reference"),
    "feeds": ("Data feeds & learning", "FEED_SETUP.md", "Data"),
    "minute": ("One-minute spot lab", "ONE_MINUTE_LAB.md", "Models"),
    "queue": ("Index & queue model", "INDEX_QUEUE.md", "Models"),
    "resale": ("Contract resale outlook", "RESALE_MODEL.md", "Models"),
    "trials": ("Retraining & forward trials", "RETRAINING_RESEARCH.md", "Research"),
    "profitability": ("Profitability review", "PROFITABILITY_REVIEW.md", "Research"),
    "entry": ("Entry development", "ENTRY_DEVELOPMENT.md", "Research"),
    "transfer": ("Transfer experiment", "TRANSFER_EXPERIMENT.md", "Research"),
    "pressure": ("Pressure model background", "PRESSURE_MODEL_SECOND_OPINION_2026-12-04.md", "Research"),
    "archives": ("Historical data & pressure training", "TARDIS_TRAINING_HANDOFF_2026-12-04.md", "Research"),
    "alerts": ("Legacy notifications", "NOTIFICATIONS.md", "Reference"),
}


class Library:
    def __init__(self, app, source):
        self.app, self.source = Path(app), Path(source)
        self.entries = {}
        self.updated = 0
        # Archived research may live in an older checkout. Derive obsolete
        # family labels from its directory names so previews and downloads use
        # the current terminology without changing historical evidence on disk.
        self.report_aliases = []
        for directory in (self.source / "artifacts").glob("*_pressure_runs"):
            prefix = directory.name.removesuffix("_pressure_runs")
            if prefix != "terminal" and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", prefix):
                self.report_aliases.append(re.compile(re.escape(prefix), re.IGNORECASE))

    def display_text(self, value):
        def replacement(match):
            text = match.group()
            return "TERMINAL" if text.isupper() else "Terminal" if text[0].isupper() else "terminal"
        for pattern in self.report_aliases:
            value = pattern.sub(replacement, value)
        return value

    def refresh(self):
        if time.monotonic() - self.updated < 30 and self.entries:
            return
        entries = {}
        for key, (title, filename, group) in DOCS.items():
            path = self.app / filename
            if path.is_file():
                entries[key] = dict(id=key, title=title, category=group, format="md", path=path)
        patterns = (
            "data/reports/*/report.json", "data/reports/*/*/report.json",
            "data/reports/*/report.html", "data/reports/*/*/report.html",
            "data/reports/late_window_shadow/status.json",
            "artifacts/*/report.json", "artifacts/*/*/report.json",
            "artifacts/btc1h/*report.json", "artifacts/feedback/status.json",
        )
        for pattern in patterns:
            for path in self.source.glob(pattern):
                # Never serve symlinks outside the chosen recording directory.
                if not path.resolve().is_relative_to(self.source.resolve()):
                    continue
                relative = path.relative_to(self.source).as_posix()
                key = hashlib.sha256(relative.encode()).hexdigest()[:20]
                base = self.source / ("data/reports" if relative.startswith("data/reports/") else "artifacts")
                title = " / ".join(path.parent.relative_to(base).parts)
                if path.name != "report.json" and path.name != "report.html":
                    title += " / " + path.stem.replace("_", " ")
                entries[key] = dict(id=key, title=self.display_text(title.replace("_", " ")), category="Saved reports",
                                    format=path.suffix[1:], path=path)
        self.entries, self.updated = entries, time.monotonic()

    def list(self):
        self.refresh()
        return [{k: v for k, v in e.items() if k != "path"} |
                {"modified_at": e["path"].stat().st_mtime} for e in self.entries.values()]

    def get(self, key):
        self.refresh()
        if key not in self.entries:
            raise KeyError("Document not found")
        entry = self.entries[key]
        path = entry["path"]
        if path.stat().st_size > 8_000_000:
            raise ValueError("This report is too large to preview")
        return entry, self.display_text(path.read_text(encoding="utf-8-sig")).encode("utf-8")
