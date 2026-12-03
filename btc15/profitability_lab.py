"""Append-only prospective trials, isolated from the account and notification system."""
from collections import defaultdict
from datetime import datetime
from html import escape
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

import numpy as np

from .estimators import probabilities
from .lead_learning import fast_probabilities
from .market_model import features as market_features, predict as market_predict
from .model import model_hash, write_json
from .profitability import read_rows, stop_replay
from .fees import sized_order, SOURCE as FEE_SOURCE


def eligible(row, p, maximum_minutes, cfg):
    """Only quotes/data known now enter this predicate; labels are never consulted."""
    side = "yes" if p >= .5 else "no"
    try:
        ask, bid = row[side+"_ask"], row[side+"_bid"]
        cost = ask+row["fee"]+row["slippage"]
        return (math.isfinite(p) and .5 < max(p, 1-p) < 1
                and max(p, 1-p) >= cfg.confidence_threshold and 0 < bid <= ask < cfg.max_entry_ask
                and ask-bid <= cfg.max_spread+1e-12 and max(p, 1-p)-cost >= cfg.minimum_edge-1e-12
                and row["created_at"] <= row["quote_at"] <= row["received_at"] < row["close_time"]
                and 0 <= row["received_at"]-row["quote_at"] <= cfg.max_quote_age_seconds
                and row["received_at"] < row["cutoff"]+cfg.entry_grace_seconds
                and 0 < row["close_time"]-row["received_at"] <= maximum_minutes*60)
    except (KeyError, TypeError):
        return False


class TrialStore:
    def __init__(self, path, fee_profile="fixed"):
        self.fee_profile = fee_profile
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS trial_entries (
              trial TEXT, policy TEXT, ticker TEXT, model_id TEXT, created REAL, cutoff REAL,
              close_time REAL, side TEXT, probability REAL, state TEXT, due REAL, deadline REAL,
              quantity INTEGER, entry_at REAL, cost REAL, outcome INTEGER, pnl REAL,
              stop_pnl REAL, stop_coverage INTEGER, PRIMARY KEY(trial,policy,ticker));
            CREATE TABLE IF NOT EXISTS trial_forecasts (
              trial TEXT, model TEXT, ticker TEXT, slot INTEGER, model_id TEXT,
              observed REAL, source_created REAL, cutoff REAL, close_time REAL, p_yes REAL,
              yes_bid REAL, yes_ask REAL, no_bid REAL, no_ask REAL, quote_at REAL, received_at REAL,
              PRIMARY KEY(trial,model,ticker,slot));
            CREATE TABLE IF NOT EXISTS trial_outcomes (
              ticker TEXT PRIMARY KEY, close_time REAL, actual_yes INTEGER, confirmed_at REAL);
            CREATE TABLE IF NOT EXISTS trial_reviews (
              trial TEXT PRIMARY KEY, evaluation_end REAL, reviewed_at REAL, payload TEXT);
        """)
        if "entry_probability" not in {r[1] for r in self.db.execute("PRAGMA table_info(trial_entries)")}:
            self.db.execute("ALTER TABLE trial_entries ADD COLUMN entry_probability REAL")
        if "fee_profile" not in {r[1] for r in self.db.execute("PRAGMA table_info(trial_entries)")}:
            self.db.execute("ALTER TABLE trial_entries ADD COLUMN fee_profile TEXT DEFAULT 'fixed'")
        self.db.commit()

    def forecast(self, trial, name, model_id, row, p, now):
        if (not math.isfinite(p) or not 0 <= p <= 1
                or not row["cutoff"] <= row["created_at"] <= row["quote_at"] <= row["received_at"] <= now < row["close_time"]):
            return False
        with self.db:
            result = self.db.execute("INSERT OR IGNORE INTO trial_forecasts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (trial,name,row["ticker"],row["slot"],model_id,now,row["created_at"],row["cutoff"],row["close_time"],p,
                 row["yes_bid"],row["yes_ask"],row["no_bid"],row["no_ask"],row["quote_at"],row["received_at"]))
        return result.rowcount == 1

    def intent(self, trial, policy, row, p, model_id, now, cfg):
        side = "yes" if p >= .5 else "no"
        with self.db:
            self.db.execute("""INSERT OR IGNORE INTO trial_entries
                (trial,policy,ticker,model_id,created,cutoff,close_time,side,probability,state,due,deadline,fee_profile)
                VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?)""", (trial, policy, row["ticker"], model_id,
                now, row["cutoff"], row["close_time"], side, p, now+5,
                min(row["cutoff"]+cfg.entry_grace_seconds, row["close_time"]), self.fee_profile))

    def process_pending(self, quotes, now, cfg, latest=None):
        """A new quote after the fixed five-second latency is required; never backfill."""
        for entry in self.db.execute("SELECT * FROM trial_entries WHERE state='pending'").fetchall():
            if now >= entry["deadline"]:
                with self.db:
                    self.db.execute("UPDATE trial_entries SET state='expired' WHERE trial=? AND policy=? AND ticker=?",
                                    (entry["trial"], entry["policy"], entry["ticker"]))
                continue
            p = entry["probability"]
            choices = quotes.get(entry["ticker"], [])
            if latest is not None:
                name = entry["policy"].rsplit("_", 1)[0]
                refreshed = latest.get((name, entry["ticker"]))
                if refreshed is None:
                    continue
                p, current = refreshed
                if ("yes" if p >= .5 else "no") != entry["side"] or max(p, 1-p) < cfg.confidence_threshold:
                    with self.db:
                        self.db.execute("UPDATE trial_entries SET state='invalidated' WHERE trial=? AND policy=? AND ticker=?",
                                        (entry["trial"], entry["policy"], entry["ticker"]))
                    continue
                if current["cutoff"] != entry["cutoff"] or current["created_at"] < entry["created"]:
                    continue
                choices = [current]
            for quote in sorted(choices, key=lambda q: q["received_at"]):
                if not (entry["due"] <= quote["received_at"] <= now
                        and entry["due"] <= quote["quote_at"]
                        and 0 <= now-quote["received_at"] <= cfg.max_quote_age_seconds
                        and 0 <= quote["received_at"]-quote["quote_at"] <= cfg.max_quote_age_seconds):
                    continue
                row = {**quote, "ticker": entry["ticker"], "created_at": entry["created"],
                       "cutoff": entry["cutoff"], "close_time": entry["close_time"]}
                max_minutes = int(entry["policy"].rsplit("_", 1)[-1])
                if not eligible(row, p, max_minutes, cfg):
                    continue
                price = quote[entry["side"]+"_ask"]+quote["slippage"]
                quantity, total_cost = sized_order(price, cfg.max_spend_per_trade, entry["fee_profile"], quote["fee"])
                if quantity < 1:
                    continue
                with self.db:
                    self.db.execute("""UPDATE trial_entries SET state='open',quantity=?,cost=?,entry_at=?,entry_probability=?
                        WHERE trial=? AND policy=? AND ticker=? AND state='pending'""",
                        (quantity, total_cost, now, p, entry["trial"], entry["policy"], entry["ticker"]))
                break

    def settle(self, outcomes, all_quotes, now, cfg):
        outcomes = {r["ticker"]: r for r in outcomes
                    if r["actual_yes"] in (0,1) and r["close_time"] <= r["confirmed_at"] <= now}
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO trial_outcomes VALUES(?,?,?,?)",
                [(r["ticker"],r["close_time"],r["actual_yes"],r["confirmed_at"]) for r in outcomes.values()])
        for entry in self.db.execute("SELECT * FROM trial_entries WHERE state='open' AND close_time<=?", (now,)).fetchall():
            result = outcomes.get(entry["ticker"])
            if not result or result["close_time"] != entry["close_time"]:
                continue
            win = int((entry["side"] == "yes") == bool(result["actual_yes"]))
            payout = entry["quantity"]*win
            order = {**dict(entry), "opened_at": entry["entry_at"], "payout": int(payout*10000),
                     "cost": int(round(entry["cost"]*10000))}
            stop = stop_replay(order, all_quotes.get(entry["ticker"], []), cfg, .2)
            with self.db:
                self.db.execute("""UPDATE trial_entries SET state='settled',outcome=?,pnl=?,stop_pnl=?,stop_coverage=?
                    WHERE trial=? AND policy=? AND ticker=? AND state='open'""",
                    (result["actual_yes"], payout-entry["cost"], stop["stop_pnl"], int(stop["coverage_complete"]),
                     entry["trial"], entry["policy"], entry["ticker"]))

    def summary(self, trial, primary=None, cutoff=None):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM trial_entries WHERE trial=? AND close_time<=?",
                                               (trial,float("inf") if cutoff is None else cutoff))]
        groups = defaultdict(list)
        for row in rows:
            groups[row["policy"]].append(row)
        result = {}
        for policy, group in groups.items():
            settled = [r for r in group if r["state"] == "settled"]
            days = defaultdict(float)
            for row in settled:
                days[int(row["close_time"]//86400)] += row["pnl"]
            lower = None
            if len(days) >= 7:
                # Day blocks preserve within-day dependence. No minute-row independence claim.
                v = np.array(list(days.values()))
                rng = np.random.default_rng(8291)
                samples = rng.choice(v, size=(4000, len(v)), replace=True).sum(axis=1)
                lower = float(np.quantile(samples, .01))
            result[policy] = {"settled": len(settled), "observed_days": len(days),
                "pending_or_open": sum(r["state"] in ("pending", "open") for r in group),
                "expired_unfilled": sum(r["state"] == "expired" for r in group),
                "invalidated_before_fill": sum(r["state"] == "invalidated" for r in group),
                "hypothetical_net": sum(r["pnl"] for r in settled), "daily_bootstrap_99pct_lower": lower,
                "net_with_extra_1c_cost_per_contract": sum(r["pnl"]-.01*r["quantity"] for r in settled),
                "stop_20pct_complete_paths": sum(bool(r["stop_coverage"]) for r in settled),
                "stop_20pct_net_on_covered": sum(r["stop_pnl"] for r in settled if r["stop_coverage"]),
                "hold_net_on_stop_covered": sum(r["pnl"] for r in settled if r["stop_coverage"]),
                "eligible_for_manual_review": policy == primary and len(settled) >= 100 and len(days) >= 7
                    and lower is not None and lower > 0 and sum(r["pnl"]-.01*r["quantity"] for r in settled) > 0}
        return result

    def prediction_summary(self, trial, cutoff=None):
        rows = self.db.execute("""SELECT f.*,o.actual_yes FROM trial_forecasts f
            JOIN trial_outcomes o ON f.ticker=o.ticker AND f.close_time=o.close_time
            WHERE f.trial=? AND f.close_time<=? ORDER BY f.observed""",
            (trial,float("inf") if cutoff is None else cutoff)).fetchall()
        groups = defaultdict(list)
        for row in rows:
            groups[row["model"]].append(row)
            if (row["model"] == "baseline"
                    and all(isinstance(row[k],(int,float)) and math.isfinite(row[k]) for k in ("yes_bid","yes_ask"))
                    and 0 < row["yes_bid"] <= row["yes_ask"] < 1):
                # Diagnostic benchmark on the baseline's exact saved quote cohort.
                # Derived from immutable receipts, not a new tradable model.
                groups["market_midpoint"].append({**dict(row),
                    "p_yes":(row["yes_bid"]+row["yes_ask"])/2})
        output = {}
        for name, group in groups.items():
            markets, first_80, bands = defaultdict(list), {}, {"70_to_80":{},"80_to_90":{},"90_to_100":{}}
            for row in group:
                p, y, ticker = row["p_yes"], row["actual_yes"], row["ticker"]
                confidence = max(p,1-p)
                item = {"brier":(p-y)**2,"correct":int((p>=.5)==bool(y)),"confidence":confidence}
                markets[ticker].append(item)
                if confidence >= .8:
                    first_80.setdefault(ticker,item)
                band = "70_to_80" if .7 <= confidence < .8 else "80_to_90" if .8 <= confidence < .9 else "90_to_100" if confidence >= .9 else None
                if band:
                    bands[band].setdefault(ticker,item)
            def stats(items):
                values = list(items.values())
                return {"markets":len(values),"accuracy":sum(v["correct"] for v in values)/len(values) if values else None,
                        "mean_confidence":sum(v["confidence"] for v in values)/len(values) if values else None}
            output[name] = {"labeled_signal_window_forecasts":len(group),"markets":len(markets),
                "equal_market_brier":sum(sum(v["brier"] for v in m)/len(m) for m in markets.values())/len(markets),
                "first_80":stats(first_80),"confidence_bands":{band:stats(items) for band,items in bands.items()}}
            if name == "market_midpoint":
                output[name]["note"] = ("Diagnostic probability benchmark on baseline's recorded quote cohort. "
                    "Quote receipt can be later than model creation; this alone does not measure a causal lead or executable edge.")
        return output

    def fixed_review(self, registry, now):
        """One review of a predeclared window; daily dashboard peeking cannot retry it."""
        trial, end = registry["trial_id"], registry.get("evaluation_end")
        previous = self.db.execute("SELECT payload FROM trial_reviews WHERE trial=?", (trial,)).fetchone()
        if previous:
            return json.loads(previous[0])
        if not isinstance(end,(int,float)) or not math.isfinite(end):
            return {"state":"no_preregistered_window","eligible_for_manual_review":False}
        if now < end:
            return {"state":"collecting_fixed_window","evaluation_end":end,"eligible_for_manual_review":False}
        pending = self.db.execute("SELECT COUNT(*) FROM trial_entries WHERE trial=? AND close_time<=? AND state IN ('pending','open')",
                                  (trial,end)).fetchone()[0]
        unlabeled = self.db.execute("""SELECT COUNT(DISTINCT f.ticker) FROM trial_forecasts f
            LEFT JOIN trial_outcomes o ON f.ticker=o.ticker
            WHERE f.trial=? AND f.close_time<=? AND o.ticker IS NULL""", (trial,end)).fetchone()[0]
        if pending or unlabeled:
            return {"state":"waiting_for_official_outcomes","pending":pending,
                    "unlabeled_forecast_markets":unlabeled,"eligible_for_manual_review":False}
        policies = self.summary(trial,registry["primary_policy"],end)
        approved = policies.get(registry["primary_policy"],{}).get("eligible_for_manual_review",False)
        result = {"state":"review_frozen","evaluation_end":end,"reviewed_at":now,
                  "eligible_for_manual_review":approved,"policies":policies,
                  "prediction_validation":self.prediction_summary(trial,end),"automatic_promotion":False,
                  "note":"A descriptive screening review, not a trading authorization or guaranteed statistical proof. A failed/insufficient window is not repeatedly retested."}
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO trial_reviews VALUES(?,?,?,?)",(trial,end,now,json.dumps(result)))
        return result


class ProfitabilityLab(threading.Thread):
    def __init__(self, root, stop, cfg):
        super().__init__(daemon=True, name="btc15-frozen-profitability")
        self.root, self.stop, self.cfg = Path(root), stop, cfg

    def run(self):
        registry_path = self.root/"artifacts/profitability_trial.json"
        if not registry_path.exists():
            return
        registry = json.loads(registry_path.read_text())
        models = {}
        for name, path in registry["models"].items():
            model = json.loads((self.root/path).read_text())
            if (model_hash(model) != model.get("model_id") or model.get("created_at", 0) > registry["created_at"]
                    or model["model_id"] != registry["model_ids"][name]):
                raise ValueError("Frozen trial model does not match its checksum/availability time")
            models[name] = model
        store = TrialStore(self.root/"data/profitability_trials.sqlite3", registry.get("fee_profile", "fixed"))
        cfg = self.cfg
        # Trial settings are immutable even if the user later changes the account budget.
        from dataclasses import replace
        cfg = replace(cfg, **registry["entry_settings"])
        last_report = 0
        try:
            while not self.stop.is_set():
                now = time.time()
                try:
                    rows = read_rows(self.root/"data/lead.sqlite3", """SELECT p.*,q.quote_at,q.received_at,
                        q.yes_bid,q.yes_ask,q.no_bid,q.no_ask,q.fee,q.slippage
                        FROM fast_predictions p JOIN quote_pairs q ON p.ticker=q.ticker AND p.slot=q.slot
                        WHERE p.origin='live' AND p.created_at>="""+str(max(registry["created_at"], now-25)))
                    recent = read_rows(self.root/"data/lead.sqlite3", "SELECT * FROM quotes WHERE received_at>="+str(now-30))
                    quote_map = defaultdict(list)
                    for q in recent:
                        quote_map[q["ticker"]].append(q)
                    latest = {}
                    for row in rows:
                        if (row["baseline_model_id"] != registry["baseline_model_id"]
                                or now >= registry.get("evaluation_end",float("inf"))
                                or row["close_time"] > registry.get("evaluation_end",float("inf"))
                                or not 0 <= now-row["received_at"] <= cfg.max_quote_age_seconds
                                or now >= row["cutoff"]+cfg.entry_grace_seconds):
                            continue
                        X = np.array(json.loads(row["features"]))
                        predictions = {"baseline": row["baseline_p"],
                            "index_flow": float(fast_probabilities(models["index_flow"], X)[0])}
                        vector, offset = market_features(row)
                        predictions["market_residual"] = float(market_predict(models["market_residual"], vector, [offset])[0])
                        raw = read_rows(self.root/"data/paper.sqlite3", "SELECT details FROM minute_forecasts WHERE ticker='"
                            +row["ticker"].replace("'", "''")+"' AND cutoff="+str(row["cutoff"]))
                        if raw:
                            snapshot = json.loads(raw[0]["details"])
                            predictions["retrained"] = float(probabilities(models["retrained"], snapshot["feature_snapshot"])[0])
                        for name, p in predictions.items():
                            mid = registry["baseline_model_id"] if name == "baseline" else models[name]["model_id"]
                            store.forecast(registry["trial_id"],name,mid,row,p,now)
                            key = (name, row["ticker"])
                            if key not in latest or row["created_at"] > latest[key][1]["created_at"]:
                                latest[key] = (p, row)
                            for horizon in (15, 5, 3):
                                if eligible(row, p, horizon, cfg):
                                    store.intent(registry["trial_id"], name+"_"+str(horizon), row, p, mid, now, cfg)
                    store.process_pending(quote_map, now, cfg, latest)
                    if now-last_report >= 60:
                        pending = store.db.execute("SELECT MIN(entry_at) FROM trial_entries WHERE state='open'").fetchone()[0]
                        quotes = read_rows(self.root/"data/lead.sqlite3", "SELECT * FROM quotes WHERE received_at>="+str(pending or now))
                        all_quotes = defaultdict(list)
                        for q in quotes:
                            all_quotes[q["ticker"]].append(q)
                        outcomes = read_rows(self.root/"data/feedback.sqlite3", "SELECT * FROM outcomes")
                        store.settle(outcomes, all_quotes, now, cfg)
                        policies = store.summary(registry["trial_id"], registry["primary_policy"])
                        review = store.fixed_review(registry,now)
                        for name, policy in policies.items():
                            policy["descriptive_screen_passed"] = policy["eligible_for_manual_review"]
                            policy["eligible_for_manual_review"] = (name == registry["primary_policy"]
                                and review.get("state") == "review_frozen" and review["eligible_for_manual_review"])
                        summary = {"trial": registry, "updated_at": now, "mode": "Research only; no account entries or buy notifications",
                                   "policies": policies, "fixed_window_review":review,
                                   "prediction_validation":store.prediction_summary(registry["trial_id"]),
                                   "automatic_promotion": False,
                                   "fee_source": FEE_SOURCE,
                                   "limitations": "Public quotes, hypothetical whole-contract fills, five-second latency, Gold commission with order rounding and 1c/contract exchange upper bound. Eligibility still uses a conservative 2c fee; exit slippage and fees also counted. RH depth/fills unknown. No-trade control earns zero. Manual review also requires calibration and stressed-cost checks."}
                        write_json(self.root/"artifacts/profitability/status.json", summary)
                        path = self.root/"data/reports/profitability/live.html"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("<!doctype html><meta charset='utf-8'><title>Frozen BTC15 trials</title>"
                            "<style>body{font:16px system-ui;max-width:1100px;margin:40px auto}pre{white-space:pre-wrap}</style>"
                            "<h1>Frozen prospective trials — research only</h1><pre>"+escape(json.dumps(summary, indent=2))+"</pre>", encoding="utf-8")
                        last_report = now
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                    import logging
                    logging.exception("Prospective profitability trial skipped a poll")
                self.stop.wait(1)
        finally:
            store.db.close()
