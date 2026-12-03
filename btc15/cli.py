"""PC-friendly command line workflow; all trading is simulated locally."""

from __future__ import annotations

import argparse
import json
import math
import sys
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np
import requests

from .data import Candle, History, PublicClient, iso, market_window, sync_history
from .features import FEATURE_NAMES, LOOKBACK_SECONDS, build_dataset, make_features
from .model import load_model, model_path, predict, short_report, train
from .paper import PaperLedger, Settings, parse_book
from .training import train_horizons

ROOT = Path(__file__).resolve().parent.parent


def say(message: str) -> None:
    print(message, flush=True)


def train_cached(days: int, settings: Settings, *, publish=True) -> dict:
    history = History(ROOT / "data/history.sqlite3")
    end = int(time.time())
    try:
        markets = history.markets(end - days * 86400, end)
        if not markets:
            raise ValueError("No cached official outcomes. Run python main.py setup first")
        candles = history.candles(end - days * 86400 - LOOKBACK_SECONDS - 900, end)
    finally:
        history.db.close()
    if settings.forecast_schedule == "every_minute":
        from .minute_training import train_minute_model
        secondary_history = History(ROOT / "data/bitstamp.sqlite3")
        try:
            secondary = secondary_history.candles(end - days * 86400 - LOOKBACK_SECONDS - 900, end)
        finally:
            secondary_history.db.close()
        if not secondary:
            raise ValueError("No Bitstamp cache. Run setup or fetch to obtain the independent price history")
        third_history = History(ROOT / "data/bitfinex.sqlite3")
        try:
            third = third_history.candles(end - days * 86400 - LOOKBACK_SECONDS - 900, end)
        finally:
            third_history.db.close()
        if not third:
            raise ValueError("No Bitfinex cache. Run setup or fetch first")
        model = train_minute_model(markets, candles, ROOT / "artifacts", settings.confidence_threshold, secondary, third,
                                   publish=publish)
    else:
        directory = ROOT / "artifacts" if publish else ROOT / "artifacts/candidate_training"
        model = train_horizons(markets, candles, directory, settings.remaining_seconds,
                               settings.confidence_threshold, days)
    say(short_report(model))
    say(f"Report: {ROOT / ('artifacts/minute_updates/report.json' if settings.forecast_schedule == 'every_minute' else 'artifacts/report.json')}")
    return model


def settle_pending(ledger: PaperLedger, client: PublicClient, now: float) -> None:
    for order in ledger.pending(now):
        try:
            market = client.market(order["ticker"])
            if market.get("ticker") != order["ticker"]:
                raise ValueError("Settlement response ticker does not match")
            if (market.get("status") in ("settled", "finalized")
                    and not market.get("is_provisional", False)
                    and market.get("result") in ("yes", "no")):
                if ledger.settle(order["ticker"], market["result"], time.time()):
                    say(f"PAPER SETTLED {order['ticker']}: official result {market['result'].upper()}")
        except (requests.RequestException, RuntimeError, ValueError, KeyError) as exc:
            say(f"Settlement pending for {order['ticker']}: {exc}")


def watch_cycle(model: dict, cfg: Settings, ledger: PaperLedger, client: PublicClient,
                on_market: Callable[[dict], None] | None = None,
                on_decision: Callable[[dict, dict], None] | None = None, is_active=None) -> str:
    if cfg.forecast_schedule == "every_minute":
        from .stream import stream_cycle
        return stream_cycle(model, cfg, ledger, client, on_market, on_decision, is_active)
    now = time.time()
    if model.get("synthetic") or model.get("decision_seconds_before_close") != cfg.remaining_seconds:
        raise ValueError("Model and live decision horizon do not match; retrain")
    age = (now - model["latest_data_end"]) / 86400
    if age < -0.01:
        raise ValueError("Model data is in the future; check the PC clock")
    if age > cfg.max_model_age_days:
        return f"Model data is {age:.1f} days old. Run python main.py setup to refresh it."
    active = []
    for market in client.open_markets():
        if market.get("status") not in ("active", "open"):
            continue
        try:
            start, end, strike = market_window(market)
        except (ValueError, KeyError, TypeError) as exc:
            say(f"Skipping unsupported reference contract: {exc}")
            continue
        if start <= now < end:
            active.append((end, strike, market))
    if not active:
        return "No active supported BTC 15-minute contract. Waiting."
    end, strike, market = sorted(active, key=lambda item: item[0])[0]
    if on_market:
        on_market(market)
    ticker = market["ticker"]
    cutoff = end - cfg.remaining_seconds
    if ledger.has_decision(ticker):
        return f"{ticker}: already evaluated; waiting for next contract."
    if now < cutoff:
        completed = int(now) // 60 * 60
        client.context_candles(completed - LOOKBACK_SECONDS, completed)
        return f"{ticker}: decision at {iso(cutoff)} (about {math.ceil((cutoff - now) / 60)} min away)."
    if now > cutoff + cfg.entry_grace_seconds:
        return f"{ticker}: missed the {cfg.decision_minutes_before_close}-minute decision point; waiting for next contract."

    # Some exchanges publish the final completed candle a few seconds late.
    # A missing minute is retried only inside the configured short grace period.
    bars = client.context_candles(cutoff - LOOKBACK_SECONDS, cutoff)
    features = make_features({c.time: c for c in bars}, cutoff, strike, cfg.remaining_seconds)
    p_yes = predict(model, features)
    book = parse_book(client.book(ticker))
    from .quotes import paper_entry_book
    book, quote_provenance = paper_entry_book(client, market, book, cfg)
    # Recheck wall-clock time after network requests, immediately before simulation.
    decision = ledger.consider(ticker, end, p_yes, book, model["model_id"], time.time(), quote_provenance=quote_provenance)
    decision["pattern_context"] = {f"{n}m_return_pct": float(features[FEATURE_NAMES.index(f"rolling_{n}m_return_bps")] / 100)
                                   for n in (15, 60, 180, 1440)}
    if on_decision:
        on_decision(decision, market)
    say(json.dumps({"time_utc": iso(time.time()), **decision}, allow_nan=False))
    if decision["action"] == "PAPER_BUY":
        return (f"PAPER ONLY: simulated {decision['quantity']} {decision['side'].upper()} contracts; "
                f"cost ${decision['cost']:.2f}; estimated confidence {decision['confidence']:.1%}.")
    return f"No paper purchase: {decision['reason']}."


def watch(cfg: Settings, once: bool) -> None:
    model = load_model(model_path(ROOT / "artifacts", cfg.remaining_seconds, cfg.forecast_schedule), cfg.remaining_seconds)
    if model["synthetic"]:
        raise ValueError("A synthetic demo model cannot be used with live market observations")
    ledger = PaperLedger(ROOT / "data/paper.sqlite3", cfg)
    client = PublicClient(retries=1, timeout=5, history_path=ROOT / "data/history.sqlite3",
                          provider_schedule_path=ROOT / "data/temporary_provider.json")
    from .secondary import BitstampClient, BitfinexClient
    client.secondary = BitstampClient(retries=1, timeout=5, history_path=ROOT / "data/bitstamp.sqlite3")
    client.third = BitfinexClient(retries=1, timeout=5, history_path=ROOT / "data/bitfinex.sqlite3")
    from .learning_runtime import LearningRuntime
    learning_stop = threading.Event()
    client.learning_runtime = LearningRuntime(ROOT, learning_stop, cfg)
    client.learning_runtime.start()
    say("PAPER ONLY. Public data; no account access or real purchases.")
    say(f"Paper price source: {cfg.paper_quote_source}; displayed quotes do not guarantee fills.")
    timing = "opening and every minute" if cfg.forecast_schedule == "every_minute" else f"{cfg.decision_minutes_before_close} min before close"
    say(f"Threshold {cfg.confidence_threshold:.0%}; forecasts {timing}; "
        f"max paper spend ${cfg.max_spend_per_trade:.2f}. Ctrl+C stops watching.")
    say("Fees and slippage in config.json are simulation assumptions, not a verified broker fee schedule.")
    last_message = ""
    last_settlement = 0.0
    while True:
        try:
            now = time.time()
            if now - last_settlement >= 60:
                settle_pending(ledger, client, now)
                last_settlement = now
            message = watch_cycle(model, cfg, ledger, client)
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as exc:
            message = f"Skipped this poll: {exc}"
        if message != last_message:
            say(f"[{iso(time.time())}] {message}")
            last_message = message
        if once:
            client.learning_runtime.close()
            break
        time.sleep(cfg.poll_seconds)


def synthetic_dataset():
    """Deterministic offline smoke test. Never mixed with real history or models."""
    rng = np.random.default_rng(4711)
    start = 1767225600  # 2026-01-01 00:00 UTC, aligned to a quarter hour.
    candles = {}
    previous = 60000.0
    for i in range(12 * 1440):
        close = previous * math.exp(float(rng.normal(0, 0.00045)))
        high = max(previous, close) * (1 + float(rng.uniform(0, 0.0002)))
        low = min(previous, close) * (1 - float(rng.uniform(0, 0.0002)))
        t = start + i * 60
        candles[t] = Candle(t, previous, high, low, close, float(rng.uniform(0.5, 20)))
        previous = close
    markets = []
    for offset in range(60, 12 * 1440 - 15, 15):
        opening = start + offset * 60
        end = opening + 900
        first = candles[opening - 60]
        final = candles[end - 60]
        strike = round((first.open + first.high + first.low + first.close) / 4, 2)
        final_average = round((final.open + final.high + final.low + final.close) / 4, 2)
        markets.append({
            "ticker": f"KXBTC15M-SYNTHETIC-{end}", "open_time": iso(opening),
            "close_time": iso(end), "floor_strike": strike,
            "strike_type": "greater_or_equal", "status": "finalized",
            "rules_primary": "Synthetic test of CF Benchmarks BRTI sixty seconds rule",
            "result": "yes" if final_average >= strike else "no",
        })
    return build_dataset(markets, candles)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Local BTC 15-minute research and PAPER simulation")
    result.add_argument("--config", type=Path, default=ROOT / "config.json")
    commands = result.add_subparsers(dest="command", required=True)
    for name, help_text in (("setup", "Download public history and train"),
                            ("fetch", "Download/resume public history"),
                            ("train", "Train on cached history")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--days", type=int, default=None, help="History length, 1-730 (default: training_history_days in config)")
    command = commands.add_parser("watch", help="Watch public markets and simulate entries")
    command.add_argument("--once", action="store_true", help="One observation cycle, then exit")
    commands.add_parser("status", help="Show local simulated cash and recent decisions")
    commands.add_parser("report", help="Show held-out prediction results")
    commands.add_parser("lead-report", help="Show prospective Robinhood quote-follow-up observations")
    commands.add_parser("fast-report", help="Show five-second shadow-model training and price-lead validation")
    commands.add_parser("feedback-report", help="Show verified prediction mistakes and learning status")
    commands.add_parser("feed-status", help="Show source connectivity, including missing entitlements")
    index = commands.add_parser("fetch-index", help="Download one entitled hour of actual BRTI history")
    index.add_argument("--ending-at", required=True, help="Timezone-aware ISO timestamp in the past")
    commands.add_parser("demo", help="Offline synthetic training smoke test; not market results")
    dashboard = commands.add_parser("dashboard", help="Desktop monitor and Robinhood draft review")
    dashboard.add_argument('--research-only', action='store_true', help='Require entries and alerts to be disabled for automatic recovery')
    dashboard.add_argument("--demo", action="store_true", help="Preview the review UI without network access")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        cfg = Settings.load(args.config)
        if args.command in ("setup", "fetch", "train"):
            args.days = args.days if args.days is not None else cfg.training_history_days
            if not 1 <= args.days <= 730:
                raise ValueError("--days must be from 1 to 730")
            if args.command in ("setup", "fetch"):
                history = History(ROOT / "data/history.sqlite3")
                try:
                    summary = sync_history(history, PublicClient(), args.days, say)
                finally:
                    history.db.close()
                say(json.dumps(summary))
                if cfg.forecast_schedule == "every_minute":
                    from .secondary import sync_bitstamp, sync_bitfinex
                    history = History(ROOT / "data/history.sqlite3")
                    try:
                        markets = history.markets(int(time.time()) - args.days * 86400, int(time.time()))
                    finally:
                        history.db.close()
                    say(json.dumps(sync_bitstamp(ROOT / "data/bitstamp.sqlite3", markets, say)))
                    say(json.dumps(sync_bitfinex(ROOT / "data/bitfinex.sqlite3", markets, say)))
            if args.command in ("setup", "train"):
                train_cached(args.days, cfg)
        elif args.command == "watch":
            watch(cfg, args.once)
        elif args.command == "status":
            ledger = PaperLedger(ROOT / "data/paper.sqlite3", cfg)
            say("SIMULATED ACCOUNT ONLY - amounts are USD; daily limits use UTC.")
            say(json.dumps(ledger.status(time.time()), indent=2))
            for decision in ledger.recent_decisions():
                say(f"{decision['ticker']}: {decision['action']} - {decision['reason']}")
        elif args.command == "report":
            say(short_report(load_model(model_path(ROOT / "artifacts", cfg.remaining_seconds, cfg.forecast_schedule), cfg.remaining_seconds)))
        elif args.command == "lead-report":
            from .quote_audit import QuoteAudit
            audit = QuoteAudit(ROOT / "data/quote_audit.sqlite3")
            try:
                say(json.dumps(audit.report(cfg.confidence_threshold, cfg.minimum_edge), indent=2))
            finally:
                audit.db.close()
        elif args.command == "feedback-report":
            path = ROOT / "artifacts/feedback/status.json"
            if not path.exists():
                say("No verified feedback yet. Start the desktop app to collect and label predictions.")
            else:
                say(path.read_text(encoding="utf-8"))
        elif args.command == "fast-report":
            from .lead_store import LeadStore
            from .lead_research import research_report
            store=LeadStore(ROOT/'data/lead.sqlite3')
            try: say(json.dumps(research_report(ROOT,store),indent=2))
            finally: store.db.close()
        elif args.command == "feed-status":
            path = ROOT / "data/research.sqlite3"
            if not path.exists():
                say("No feed observations yet. Start the desktop app.")
            else:
                db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
                try:
                    say(json.dumps([{"source": s, "state": state, "seconds_since_check": round(time.time() - at), "detail": detail}
                        for s, at, state, detail in db.execute("SELECT * FROM feed_status ORDER BY source")], indent=2))
                finally:
                    db.close()
        elif args.command == "fetch-index":
            from .brti import BrtiClient
            from .microstructure import seconds
            from .model import write_json
            client = BrtiClient.configured(ROOT)
            if client is None:
                raise ValueError("BRTI credentials are not configured. Follow FEED_SETUP.md; entitlement is also required")
            try:
                end = seconds(args.ending_at)
                raw = client.history(end)
                path = ROOT / "data/brti_history" / (str(int(end)) + ".json")
                write_json(path, {"downloaded_at": time.time(), "requested_end": end, "response": raw,
                    "note": "Historical values may be revised; download time is not proof of original availability. Not mixed into prospective feedback."})
                say(f"Saved actual entitled BRTI history to {path}")
            finally:
                client.session.close()
        elif args.command == "demo":
            say("SYNTHETIC OFFLINE TEST ONLY. These results say nothing about Bitcoin predictability.")
            model = train(synthetic_dataset(), ROOT / "artifacts/demo", cfg.confidence_threshold, True)
            say(short_report(model))
            say("Demo artifacts are separate. The real model and paper account were not changed.")
        elif args.command == "dashboard":
            from .dashboard import launch
            from .desktop_recovery import collector_slot
            if args.research_only and (cfg.paper_entries_enabled or cfg.trade_alerts_enabled):
                raise ValueError('Automatic startup requires research-only settings')
            if args.demo:
                launch(cfg, demo=True, config_path=args.config)
            else:
                with collector_slot(ROOT / 'data/dashboard.lock') as acquired:
                    if acquired:
                        launch(cfg, config_path=args.config)
        return 0
    except KeyboardInterrupt:
        say("Stopped. Paper decisions and positions remain saved locally.")
        return 0
    except (requests.RequestException, RuntimeError, ValueError, OSError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
