"""Learn from all verified outcomes; new context models prove themselves prospectively."""

from collections import defaultdict
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

import numpy as np
import requests
from sklearn.linear_model import LogisticRegression
from threadpoolctl import threadpool_limits

from .context import AUX_NAMES, AUX_SCHEMA
from .data import History, PublicClient, market_window
from .estimators import fit_component, probabilities, raw_scores
from .model import model_hash, write_json
from .paper import UNITS
from .external import EQUITIES

FEED_FLAGS = ("micro_available", "brti_available", "news_available", "calendar_available") + tuple(s + "_available" for s in EQUITIES)


def feed_mode(values, feeds=None):
    feeds = feeds or {}
    return "".join(str(int(bool(values[AUX_NAMES.index(name)]))) for name in FEED_FLAGS) + "".join(
        str(int(bool(feeds.get(name)))) for name in ("bitstamp_quote", "bitfinex_quote", "kraken_quote", "news_fed", "news_coindesk"))


def training_rows(rows):
    result = []
    for row in rows:
        if not row["context"]:
            continue
        context = json.loads(row["context"])
        if (context["schema"] == AUX_SCHEMA and context["values"][AUX_NAMES.index("micro_available")] == 1
                and context["values"][AUX_NAMES.index("coverage_60s")] == 1):
            result.append(row)
    return result


class FeedbackStore:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS predictions (
                ticker TEXT, cutoff INTEGER, created_at REAL, close_time INTEGER,
                base_p REAL, chosen_p REAL, model_id TEXT, context TEXT, shadow_id TEXT, shadow_p REAL,
                PRIMARY KEY(ticker,cutoff));
            CREATE TABLE IF NOT EXISTS outcomes (
                ticker TEXT PRIMARY KEY, close_time INTEGER, actual_yes INTEGER, confirmed_at REAL, raw TEXT);
        """)

    def add_forecast(self, forecast):
        context = forecast.get("additional_inputs")
        created = forecast["forecast_created_at"]
        if not forecast["forecast_cutoff"] <= created < min(forecast["forecast_cutoff"] + 60, forecast["close_time"]):
            return False  # A delayed or post-settlement forecast cannot teach the learner.
        if context and (context["schema"] != AUX_SCHEMA or context["as_of"] > created
                        or len(context["values"]) != len(AUX_NAMES) or not np.isfinite(context["values"]).all()):
            raise ValueError("Forecast context was unavailable at prediction time")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO predictions VALUES (?,?,?,?,?,?,?,?,?,?)", (
                forecast["ticker"], forecast["forecast_cutoff"], created, forecast["close_time"],
                forecast.get("base_p_yes", forecast["p_yes"]), forecast["p_yes"], forecast["model_id"],
                json.dumps(context, allow_nan=False) if context else None,
                forecast.get("shadow_model_id"), forecast.get("shadow_p_yes")))

    def confirm(self, market, confirmed_at):
        _, end, _ = market_window(market)
        if (market.get("result") not in ("yes", "no") or market.get("is_provisional", False)
                or market.get("status") not in ("settled", "finalized") or confirmed_at < end):
            raise ValueError("A confirmed official final outcome is required")
        old = self.db.execute("SELECT actual_yes FROM outcomes WHERE ticker=?", (market["ticker"],)).fetchone()
        actual = int(market["result"] == "yes")
        if old and old[0] != actual:
            raise ValueError("Conflicting final outcomes; stop feedback for this contract")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO outcomes VALUES (?,?,?,?,?)", (
                market["ticker"], end, actual, confirmed_at, json.dumps(market)))

    def examples(self, now):
        return [dict(r) for r in self.db.execute("SELECT p.*,o.actual_yes,o.confirmed_at FROM predictions p "
            "JOIN outcomes o ON p.ticker=o.ticker WHERE o.confirmed_at<=? AND p.created_at<o.confirmed_at "
            "AND p.close_time=o.close_time ORDER BY p.close_time,p.cutoff", (now,))]

    def unresolved(self, now):
        return [r[0] for r in self.db.execute("SELECT DISTINCT p.ticker FROM predictions p LEFT JOIN outcomes o "
            "ON p.ticker=o.ticker WHERE o.ticker IS NULL AND p.close_time<? ORDER BY p.close_time LIMIT 8", (now,))]


def error_report(rows, orders):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["ticker"]].append(row)
    first = []
    for forecasts in grouped.values():
        eligible = [r for r in forecasts if max(r["base_p"], 1 - r["base_p"]) >= .8]
        if eligible:
            first.append(eligible[0])
    settled = [o for o in orders if o["status"] == "settled"]
    regimes = defaultdict(list)
    for row in first:
        context = json.loads(row["context"]) if row["context"] else None
        regime = ("range", "quiet", "trend", "reversal")[int(context["values"][AUX_NAMES.index("regime_code")])] if context else "unknown"
        regimes[regime].append(row)
    return {"resolved_contracts": len(grouped), "labeled_minute_forecasts": len(rows),
        "first_80pct_forecasts": len(first),
        "first_80pct_accuracy": sum((r["base_p"] >= .5) == bool(r["actual_yes"]) for r in first) / len(first) if first else None,
        "settled_paper_trades": len(settled),
        "realized_pnl": sum(o["payout"] - o["cost"] for o in settled) / UNITS,
        "negative_estimated_edge_entries": sum(o["edge"] < 0 for o in settled),
        "wrong_direction_losses": sum(o["payout"] == 0 for o in settled),
        "correct_but_unprofitable": sum(0 < o["payout"] < o["cost"] for o in settled),
        "first_signal_by_regime": {name: {"contracts": len(group),
            "accuracy": sum((r["base_p"] >= .5) == bool(r["actual_yes"]) for r in group) / len(group),
            "mean_confidence": sum(max(r["base_p"], 1 - r["base_p"]) for r in group) / len(group)} for name, group in regimes.items()},
        "losses": [{"ticker": o["ticker"], "model_confidence": o["confidence"], "estimated_edge": o["edge"],
                    "pnl": (o["payout"] - o["cost"]) / UNITS} for o in settled if o["payout"] < o["cost"]],
        "note": "All verified forecast outcomes are retained, including untraded markets. One losing trade is not enough to refit or flip a signal."}


def train_challenger(rows, now, minimum_contracts=500):
    eligible = training_rows(rows)
    tickers = list(dict.fromkeys(r["ticker"] for r in eligible))
    if len(tickers) < minimum_contracts:
        return None, {"state": "collecting", "eligible_contracts": len(tickers), "required_contracts": minimum_contracts}
    ends = {r["ticker"]: r["close_time"] for r in eligible}
    tickers.sort(key=lambda t: ends[t])
    first, second = ends[tickers[int(len(tickers) * .6)]], ends[tickers[int(len(tickers) * .8)]]
    X = np.array([json.loads(r["context"])["values"] for r in eligible])
    y = np.array([r["actual_yes"] for r in eligible])
    times = np.array([r["close_time"] for r in eligible])
    tr, ca, va = np.flatnonzero(times < first - 3600), np.flatnonzero((times >= first) & (times < second - 3600)), np.flatnonzero(times >= second)
    if any(len(ix) < 30 or len(set(y[ix])) < 2 for ix in (tr, ca, va)):
        return None, {"state": "collecting", "reason": "Need both outcomes in all purged chronological partitions"}
    counts = {t: sum(r["ticker"] == t for r in eligible) for t in tickers}
    weight = np.array([1 / counts[eligible[i]["ticker"]] for i in tr])
    weight *= np.exp(-np.log(2) * (times[tr].max() - times[tr]) / (30 * 86400))
    weight /= weight.mean()
    component = fit_component({"kind": "linear", "C": .01}, X[tr], y[tr], weight)
    scores = raw_scores(component, X[ca])
    with threadpool_limits(limits=2):
        cal = LogisticRegression(C=.1, max_iter=2000, random_state=17).fit(scores[:, None], y[ca])
    if cal.coef_[0, 0] <= 0:
        return None, {"state": "rejected", "reason": "Calibration did not preserve direction"}
    fitted = {"estimator": component, "calibration_coefficient": float(cal.coef_[0, 0]), "calibration_intercept": float(cal.intercept_[0])}
    p, base = probabilities(fitted, X[va]), X[va, 0]
    issued = np.array([eligible[i].get("chosen_p", eligible[i].get("base_p", X[i, 0])) for i in va])
    report = {"state": "shadow_only", "eligible_contracts": len(tickers),
              "validation_contracts": len({eligible[i]["ticker"] for i in va}),
              "brier_score": float(np.mean((p - y[va]) ** 2)), "base_brier_score": float(np.mean((base - y[va]) ** 2)),
              "issued_brier_score": float(np.mean((issued - y[va]) ** 2)),
              "selection": "Fixed regularized candidate; 60/20/20 chronological split with 1-hour purges; no live activation from these scores"}
    if report["brier_score"] >= report["issued_brier_score"]:
        return None, {**report, "state": "rejected", "reason": "No improvement over the issued probability on later validation"}
    model = {"schema": AUX_SCHEMA, "feature_names": list(AUX_NAMES), "created_at": now,
             "latest_training_settlement": int(times[ca].max()), "report": report, **fitted}
    modes = defaultdict(set)
    for i in tr:
        modes[feed_mode(X[i], json.loads(eligible[i]["context"]).get("feeds"))].add(eligible[i]["ticker"])
    model["supported_feed_modes"] = [mode for mode, contracts in modes.items() if len(contracts) >= 20]
    model["model_id"] = model_hash(model)
    return model, report


def prospective_gate(rows, model, minimum_contracts=100, minimum_days=3):
    grouped = defaultdict(list)
    for row in rows:
        if (row.get("shadow_id") == model["model_id"] and row.get("shadow_p") is not None
                and row["created_at"] > model["created_at"]):
            y = row["actual_yes"]
            issued = row.get("chosen_p", row["base_p"])
            grouped[row["ticker"]].append(((issued - y) ** 2 - (row["shadow_p"] - y) ** 2, row["close_time"] // 86400))
    daily = defaultdict(list)
    for examples in grouped.values():
        daily[examples[0][1]].append(float(np.mean([x[0] for x in examples])))
    info = {"prospective_contracts": len(grouped), "utc_days": len(daily), "required_contracts": minimum_contracts,
            "required_days": minimum_days, "promote": False, "compared_with": "Probability issued by the incumbent at prediction time"}
    if len(grouped) < minimum_contracts or len(daily) < minimum_days:
        return info
    # One mean per contract, bootstrapped in UTC-day blocks to respect clustering.
    groups = list(daily.values())
    totals, counts = np.array([sum(x) for x in groups]), np.array([len(x) for x in groups])
    rng = np.random.default_rng(914)
    draws = rng.integers(0, len(groups), size=(2000, len(groups)))
    gains = totals[draws].sum(axis=1) / counts[draws].sum(axis=1)
    low, high = np.quantile(gains, [.025, .975])
    info.update(mean_brier_improvement=float(totals.sum() / counts.sum()), interval_95=[float(low), float(high)], promote=bool(low > 0))
    return info


class FeedbackPredictor:
    def __init__(self, directory):
        self.directory = directory

    def predict(self, context, base, now):
        result = {"p_yes": base, "base_p_yes": base, "probability_source": "base model"}
        if context["values"][AUX_NAMES.index("coverage_60s")] != 1:
            return result
        for name in ("active", "challenger"):
            path = self.directory / (name + ".json")
            if not path.exists():
                continue
            model = json.loads(path.read_text(encoding="utf-8"))
            if (model.get("schema") != AUX_SCHEMA or model.get("feature_names") != list(AUX_NAMES)
                    or model.get("model_id") != model_hash(model) or model["created_at"] > now):
                continue
            if feed_mode(context["values"], context.get("feeds")) not in model.get("supported_feed_modes", []):
                continue  # Never extrapolate to an unseen feed/outage configuration.
            p = float(probabilities(model, context["values"])[0])
            if not math.isfinite(p) or not 0 <= p <= 1:
                continue
            if name == "active" and model.get("prospective_validation", {}).get("promote"):
                result.update(p_yes=p, feedback_model_id=model["model_id"], probability_source="prospectively validated feedback model")
            elif name == "challenger":
                result.update(shadow_p_yes=p, shadow_model_id=model["model_id"])
        return result


class FeedbackLearner(threading.Thread):
    def __init__(self, root, stop):
        super().__init__(daemon=True, name="btc15-feedback-learning")
        self.root, self.stop = Path(root), stop

    def run(self):
        directory = self.root / "artifacts/feedback"
        directory.mkdir(parents=True, exist_ok=True)
        store = FeedbackStore(self.root / "data/feedback.sqlite3")
        client = PublicClient(retries=1, timeout=5)
        history = History(self.root / "data/history.sqlite3")
        ledger = sqlite3.connect((self.root / "data/paper.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=5)
        ledger.row_factory = sqlite3.Row
        last_imported = 0
        try:
            while not self.stop.is_set():
                try:
                    now = time.time()
                    for row in ledger.execute("SELECT cutoff,details FROM minute_forecasts WHERE cutoff>=? ORDER BY cutoff", (last_imported - 900,)):
                        store.add_forecast(json.loads(row["details"]))
                        last_imported = max(last_imported, row["cutoff"])
                    for ticker in store.unresolved(now):
                        if self.stop.is_set():
                            break
                        try:
                            market = client.market(ticker)
                            if market.get("ticker") != ticker:
                                raise ValueError("Outcome ticker mismatch")
                            store.confirm(market, time.time())
                            history.put_markets([market])
                        except (ValueError, KeyError, requests.RequestException, RuntimeError):
                            continue
                    rows = store.examples(time.time())
                    orders = [dict(r) for r in ledger.execute("SELECT * FROM paper_orders ORDER BY opened_at")]
                    report = error_report(rows, orders)
                    active = directory / "active.json"
                    report["active_feedback_model_id"] = json.loads(active.read_text())["model_id"] if active.exists() else None
                    staged = directory / "challenger.json"
                    if staged.exists():
                        model = json.loads(staged.read_text(encoding="utf-8"))
                        gate = prospective_gate(rows, model)
                        report["learning"] = {"state": "prospective_validation", **gate}
                        if gate["promote"]:
                            # Add validation, then recompute the integrity checksum.
                            # The original id remains in the evaluation record.
                            model["prospective_validation"] = {**gate, "evaluated_model_id": model["model_id"]}
                            model["model_id"] = model_hash(model)
                            write_json(directory / "active.json", model)
                            staged.replace(directory / ("promoted-" + model["model_id"] + ".json"))
                        elif gate["prospective_contracts"] >= gate["required_contracts"] and gate["utc_days"] >= gate["required_days"]:
                            # One prospective decision per frozen challenger, rather
                            # than testing the same model repeatedly until it wins.
                            staged.replace(directory / ("rejected-" + model["model_id"] + ".json"))
                            write_json(directory / "last_trial.json", {"state": "prospective_rejected", **gate,
                                "eligible_contracts": len({r["ticker"] for r in training_rows(rows)})})
                    else:
                        trial_path = directory / "last_trial.json"
                        previous = json.loads(trial_path.read_text()) if trial_path.exists() else {}
                        eligible_count = len({r["ticker"] for r in training_rows(rows)})
                        if eligible_count >= 500 and eligible_count >= previous.get("eligible_contracts", 0) + 50:
                            model, trial = train_challenger(rows, time.time())
                            write_json(trial_path, {**trial, "eligible_contracts": eligible_count})
                            if model:
                                write_json(staged, model)
                            report["learning"] = trial
                        else:
                            report["learning"] = {"state": "collecting", "eligible_contracts": eligible_count,
                                                  "required_contracts": max(500, previous.get("eligible_contracts", 0) + 50)}
                    write_json(directory / "status.json", report)
                except Exception as exc:
                    write_json(directory / "error.json", {"at": time.time(), "error": type(exc).__name__,
                        "detail": str(exc)[:180], "effect": "Base model remains active; no unvalidated feedback model is used"})
                self.stop.wait(30)
        finally:
            ledger.close()
            history.db.close()
            client.session.close()
            store.db.close()
