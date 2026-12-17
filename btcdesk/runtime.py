"""Shared local services. Original recordings and model pointers stay read-only."""

import csv
from io import StringIO
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time

from .data import Library, Recordings, forecast_status, read_json, read_rows
from .paths import Paths

LOG = logging.getLogger(__name__)


class Runtime:
    def __init__(self, paths: Paths, *, demo=False, background_research=True):
        from btc15.manual_paper import ManualPaperLedger
        self.paths, self.demo = paths, demo
        self.background_research = background_research
        paths.state.mkdir(parents=True, exist_ok=True)
        self.ledger = ManualPaperLedger(paths.state / ("demo-paper.sqlite3" if demo else "paper.sqlite3"))
        self.recordings = Recordings(paths.source)
        self.library = Library(paths.app, paths.state / "demo-library" if demo else paths.source)
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.trade_lock = threading.Lock()
        self.threads = []
        self.feed = None
        self.chart_feed = None
        self.chart_cache = {}
        self.forecast = None
        self.forecast_message = "Connecting to minute forecasts…"
        self.direction = {"state": "waiting", "message": "Waiting for fresh contract inputs."}
        self.strike_minute = {"state": "waiting", "message": "Preparing the one-minute strike model…"}
        self.hourly = {"state": "loading", "message": "Preparing the hourly outlook…"}
        self.live_model_reader = None
        self.live_pnl_reader = None
        self.started_at = time.time()

    def spawn(self, name, target):
        thread = threading.Thread(name=name, target=target, daemon=True)
        self.threads.append(thread)
        thread.start()

    def start(self):
        if self.demo:
            from .demo import DemoFeed, hourly
            self.feed = DemoFeed(self.ledger)
            self.hourly = hourly()
            return
        self.spawn("desk-chart", self._chart_start)
        self.spawn("desk-strike-minute", self._strike_loop)
        if self.background_research:
            self.spawn("desk-minute", self._minute_loop)
            self.spawn("desk-hourly", self._hourly_loop)
            self.spawn("desk-resale", self._direction_loop)
        else:
            self.forecast_message = "Background research paused"
            self.hourly = {"state": "paused", "message": "Background research paused"}

    def _chart_start(self):
        try:
            from btc15.terminal_chart import LiveTradeFeed
            from btc15.manual_paper import KalshiFastBookFeed
            # The app checkout contains no inherited credentials. Public REST works
            # without account access; the original collector keeps its own feeds.
            feed = KalshiFastBookFeed(self.paths.app, self.ledger)
            with self.lock:
                self.feed = feed
            chart_feed = LiveTradeFeed(self.paths.source, paper_feed=feed)
            with self.lock:
                self.chart_feed = chart_feed
        except Exception:
            LOG.exception("Could not initialize chart")

    def chart(self, tf=10, *, show_c_signals=False, require_bias_alignment=False, force_refresh=False):
        if tf not in (5, 10, 15):
            raise ValueError("Choose 5, 10, or 15 second candles")
        with self.lock:
            if self.demo:
                from .demo import chart
                value = chart(self.feed, tf, show_c_signals=show_c_signals,
                              require_bias_alignment=require_bias_alignment)
                value['strike_minute'] = self._demo_strike(value)
                return value
            key = (tf, show_c_signals, require_bias_alignment)
            cached = self.chart_cache.get(key)
            if not force_refresh and cached and time.monotonic() - cached[0] < 1.5:
                return cached[1]
            if self.chart_feed is None:
                return {"bars": [], "market": {}, "oracle": {}, "signals": [],
                        "message": "Connecting to the live price feed…"}
            try:
                value = self.chart_feed.snapshot(tf_seconds=tf, show_c_signals=show_c_signals,
                                                 require_bias_alignment=require_bias_alignment)
                value['strike_minute'] = self._strike_status()
                self.chart_cache[key] = (time.monotonic(), value)
                return value
            except Exception:
                LOG.exception("Chart refresh failed")
                return {**(cached[1] if cached else {"bars": [], "market": {}}),
                        "strike_minute": {'state':'waiting','message':'Waiting for a fresh chart update'},
                        "error": "The price feed is temporarily unavailable. Retrying automatically."}

    def _strike_status(self):
        value = dict(self.strike_minute)
        now = time.time()
        if value.get('state') == 'ready' and (now >= value.get('due_at', 0) or now >= value.get('close_time', 0)):
            return {'state': 'waiting', 'message': 'Waiting for the next one-minute call',
                    'feedback': value.get('feedback', {})}
        return value

    def _demo_strike(self, chart):
        now = time.time()
        return dict(state='ready', demo=True, ticker='DEMO-BTC15', strike=97400,
                    p_up=.72, p_down=.28, side='UP', confidence=.72, created_at=now-10,
                    due_at=now+50, close_time=self.feed.current_quote()['close_time'],
                    legacy_p_yes=.683, feedback={'scored':0,'wins':0,'unobserved':0,'last':None},
                    historical_test={}, target='Synthetic preview')

    def _strike_loop(self):
        reader = None
        try:
            from .strike import StrikeReader
            from btc15.strike_minute import POINTER
            if not (self.paths.source / POINTER).is_file():
                self.strike_minute = {'state':'needs_model','message':'Train the one-minute strike model to enable this reading'}
                return
            reader = StrikeReader(self.paths.source, self.paths.state)
            while not self.stop_event.is_set():
                try:
                    feed = self.chart_feed
                    if feed is None:
                        raise ValueError('Waiting for the chart price feed')
                    with feed.lock:
                        feed.refresh()
                        buckets = dict(feed._merged_buckets())
                    value = reader.read(self.quote(), buckets)
                    self.strike_minute = value
                except Exception as exc:
                    self.strike_minute = {'state':'waiting', 'message':str(exc) if isinstance(exc,ValueError) else
                                          'One-minute inputs are temporarily unavailable',
                                          'feedback':reader.feedback.status(),
                                          'historical_test':reader.bundle['test']}
                    LOG.debug('One-minute strike inputs waiting',exc_info=True)
                self.stop_event.wait(2)
        except Exception:
            self.strike_minute = {'state':'waiting','message':'One-minute model could not be loaded'}
            LOG.exception('One-minute strike model unavailable')
        finally:
            if reader:
                reader.close()

    def quote(self):
        return self.feed.current_quote() if self.feed else {"stale": True}

    def _minute_loop(self):
        clients = None
        model = None
        model_stamp = None
        while not self.stop_event.is_set():
            try:
                quote = self.quote()
                recorded = self.recordings.forecast(quote.get("ticker"))
                state = forecast_status(recorded, ticker=quote.get("ticker"))
                if state["state"] == "current":
                    self.forecast = recorded
                    self.forecast_message = "Reading the existing minute collector"
                else:
                    # The app can forecast independently when the legacy collector
                    # is closed. Use the same verified schema, with no model refit.
                    from btc15.model import load_model, predict
                    from btc15.features import make_features, LOOKBACK_SECONDS, FEATURE_NAMES
                    from btc15.crossvenue import SECONDARY_LOOKBACK_SECONDS
                    from btc15.data import Candle, PublicClient
                    from btc15.secondary import BitstampClient, BitfinexClient
                    from btc15.stream import completed_context
                    path = self.paths.source / "artifacts/minute_model.json"
                    if not path.exists():
                        self.forecast_message = "Add a trained minute model to enable settlement forecasts. Live prices and paper trading are ready."
                        self.stop_event.wait(15)
                        continue
                    stamp = path.stat().st_mtime_ns
                    if model_stamp != stamp:
                        model = load_model(path)
                        if model.get("synthetic") or model.get("forecast_schedule") != "every_minute":
                            raise ValueError("A trained minute model is required")
                        model_stamp = stamp
                    if clients is None:
                        clients = [(PublicClient(timeout=5, retries=1), "history.sqlite3"),
                                   (BitstampClient(timeout=5, retries=1), "bitstamp.sqlite3"),
                                   (BitfinexClient(timeout=5, retries=1), "bitfinex.sqlite3")]
                    now = time.time()
                    cutoff = int(now // 60) * 60
                    if not quote.get("ticker") or not quote.get("strike") or (quote.get("close_time") or 0) <= now:
                        self.forecast_message = "Waiting for an active 15-minute contract."
                        self.stop_event.wait(3)
                        continue
                    old = self.forecast
                    if old and old.get("ticker") == quote["ticker"] and old.get("forecast_cutoff") == cutoff:
                        self.stop_event.wait(3)
                        continue
                    contexts = []
                    for i, (client, filename) in enumerate(clients):
                        needed = i == 0 or (i == 1 and model.get("requires_secondary_feed")) or (i == 2 and model.get("uses_third_feed"))
                        if not needed:
                            contexts.append(None)
                            continue
                        start = cutoff - (LOOKBACK_SECONDS if i == 0 else SECONDARY_LOOKBACK_SECONDS)
                        rows = read_rows(self.paths.source / "data" / filename,
                            "SELECT time,open,high,low,close,volume FROM candles WHERE time>=? AND time<? ORDER BY time", (start, cutoff))
                        client._context = client._context or {}
                        client._context.update({r["time"]: Candle(**r) for r in rows})
                        bars = client.context_candles(start, cutoff)
                        contexts.append({c.time: c for c in bars} if i == 2 else
                                        completed_context(filename.split(".")[0], bars, start, cutoff))
                    features = make_features(contexts[0], cutoff, quote["strike"],
                                             int(quote["close_time"]) - cutoff, contexts[1], contexts[2])
                    probability = predict(model, features)
                    issued = time.time()
                    if issued >= cutoff + 60 or issued >= quote["close_time"]:
                        raise ValueError("Inputs arrived after this forecast minute; waiting for the next minute")
                    self.forecast = dict(ticker=quote["ticker"], target=quote["strike"], close_time=quote["close_time"],
                        forecast_cutoff=cutoff, forecast_created_at=issued, p_yes=probability,
                        confidence=max(probability, 1-probability), model_id=model["model_id"],
                        model_age_days=(issued-model["latest_data_end"])/86400,
                        model_stale_research_only=(issued-model["latest_data_end"])/86400 > 7,
                        regime=("range", "quiet", "trend", "reversal")[int(features[FEATURE_NAMES.index("regime_code")])],
                        probability_source="Frozen minute model · research")
                    with (self.paths.state / "minute-forecasts.jsonl").open("a", encoding="utf-8") as f:
                        f.write(json.dumps(self.forecast, allow_nan=False) + "\n")
                    self.forecast_message = "Independent minute forecasts are running"
            except Exception as exc:
                self.forecast_message = str(exc) if isinstance(exc, ValueError) else "Minute inputs are temporarily unavailable. Retrying automatically."
                LOG.debug("Minute forecast waiting", exc_info=True)
            self.stop_event.wait(5)
        for client, _ in clients or []:
            client.session.close()

    def _hourly_loop(self):
        path = self.paths.source / "artifacts/btc1h/model_bundle.joblib"
        if not path.is_file():
            self.hourly = {"state": "needs_model", "message": "No trained one-hour model was found. Add your BTC1H artifacts to enable this outlook."}
            return
        while not self.stop_event.is_set():
            try:
                from btc1h.live_advisor import run_advisor_once
                from threadpoolctl import threadpool_limits
                with threadpool_limits(limits=2):
                    result = run_advisor_once(path, source_root=self.paths.source,
                        live_db_path=self.paths.state / "hourly-context.sqlite3", quiet=True)
                self.hourly = dict(result, state="ready")
            except Exception as exc:
                LOG.exception("Hourly outlook waiting")
                self.hourly = {"state": "waiting", "message": str(exc) if isinstance(exc, ValueError) else
                               "Hourly inputs are temporarily unavailable. Retrying automatically."}
            self.stop_event.wait(60)

    def _direction_loop(self):
        from btc15.contract_direction import POINTER
        if not (self.paths.source / POINTER).is_file():
            self.direction = {"state": "needs_model", "message": "No contract-direction model is installed."}
            return
        reader = None
        try:
            from btc15.direction_view import DirectionReader
            reader = DirectionReader(self.paths.source)
            while not self.stop_event.is_set():
                try:
                    value = reader.read()
                    # Limit the browser payload to display data, leaving full research
                    # in the library. Do not expose model arrays to every poll.
                    self.direction = {"state": "ready", **{k: value[k] for k in
                        ("ticker", "decision_at", "quote_at", "close_time", "outcomes")}}
                except Exception as exc:
                    self.direction = {"state": "waiting", "message": str(exc) if isinstance(exc, ValueError) else
                                      "Waiting for fresh resale inputs."}
                self.stop_event.wait(5)
        except Exception:
            LOG.exception("Contract outlook unavailable")
            self.direction = {"state": "waiting", "message": "The contract-direction model could not be loaded."}
        finally:
            if reader:
                reader.close()

    def overview(self, tf=10):
        chart = self.chart(tf)
        quote = self.quote()
        now = time.time()
        if self.demo:
            forecast = dict(ticker="DEMO-BTC15", target=97400, close_time=quote["close_time"],
                forecast_created_at=now-8, p_yes=.683, confidence=.683, regime="trend", model_id="demo",
                probability_source="Synthetic preview")
            feeds = [dict(source=s, health="healthy", state="demo", age_seconds=1) for s in
                     ("coinbase_micro", "brti", "bitstamp_quote", "bitfinex_quote", "kraken_quote")]
        else:
            forecast = self.forecast
            try:
                feeds = self.recordings.feeds()
            except (OSError, ValueError, json.JSONDecodeError, sqlite3.Error):
                feeds = []
        hourly = dict(self.hourly)
        if hourly.get("state") == "ready" and now - hourly.get("created_at", 0) > 150:
            hourly.update(state="delayed", message="Last hourly outlook · waiting for fresh inputs")
        direction = dict(self.direction)
        if direction.get("state") == "ready" and (now - direction.get("quote_at", 0) > 10 or now >= direction.get("close_time", 0)):
            direction = {"state": "waiting", "message": "Waiting for a fresh contract quote."}
        return dict(server_ts=now, demo=self.demo, chart=chart, quote=quote,
            forecast=forecast_status(forecast, now, quote.get("ticker")),
            forecast_message=self.forecast_message, feeds=feeds, hourly=hourly, direction=direction,
            account=self._portfolio(quote)["account"])

    def _portfolio(self, quote):
        now = time.time()
        current = (not quote.get("stale", True) and -2 <= now-float(quote.get("updated_at") or 0) <= 2.5
                   and now < float(quote.get("close_time") or 0))
        safe_quote = quote if current else None
        snapshot = self.ledger.state_snapshot(live_quote=safe_quote)
        for position in snapshot["open_positions"]:
            position["mark_basis"] = "Live bid" if position["live_bid"] is not None else "Entry cost"
        return snapshot

    def paper(self):
        quote = self.quote()
        return dict(server_ts=time.time(), quote=quote, **self._portfolio(quote))

    def models(self):
        chart = self.chart(10, force_refresh=False)
        with self.lock:
            if self.live_model_reader is None:
                from .live_models import LiveModelReader
                self.live_model_reader = LiveModelReader(self.paths)
            reader = self.live_model_reader
            hourly = dict(self.hourly)
            direction = dict(self.direction)
            demo = self.demo
        return reader.snapshot(chart, hourly, direction, demo=demo)

    def pnl(self):
        quote = self.quote()
        portfolio = self._portfolio(quote)
        with self.lock:
            if self.live_pnl_reader is None:
                from .live_pnl import LivePnlReader
                self.live_pnl_reader = LivePnlReader(self.paths)
            reader = self.live_pnl_reader
            demo = self.demo
        return reader.snapshot(quote, portfolio, demo=demo)

    def trade(self, action, body):
        if action not in ("buy", "sell"):
            raise ValueError("Unknown paper action")
        if action == 'buy' and not self.demo:
            from .paper_control import entries_paused
            if entries_paused(self.paths.state):
                raise ValueError('Paper trading has ended at the scheduled cutoff.')
        with self.trade_lock:
            quote = self.quote()
            now = time.time()
            ticker = body.get("ticker")
            side = body.get("side")
            if not ticker or ticker != quote.get("ticker"):
                raise ValueError("The contract changed. Review the new contract and try again.")
            age = now - float(quote.get("updated_at") or 0)
            if quote.get("stale") or not -2 <= age <= 2.5:
                raise ValueError("Waiting for a fresh executable quote. Try again in a moment.")
            if now >= float(quote.get("close_time") or 0):
                raise ValueError("This contract has closed. Wait for the next market.")
            if side not in ("yes", "no"):
                raise ValueError("Choose YES or NO")
            expected = body.get("expected_price")
            if isinstance(expected, bool) or not isinstance(expected, (int, float)) or not math.isfinite(expected):
                raise ValueError("Review the latest price before placing a paper order")
            price = quote.get(f"{side}_{'ask' if action == 'buy' else 'bid'}")
            if price is None or (action == "buy" and price > expected + .00001) or (action == "sell" and price < expected - .00001):
                raise ValueError("The price moved. Review the updated quote and try again.")
            qty = body.get("qty")
            if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= 100_000:
                raise ValueError("Enter a whole number of contracts between 1 and 100,000")
            args = dict(ticker=ticker, side=side, quote=quote, qty=qty)
            if action == "buy":
                args.update(strike=quote.get("strike"), close_time=quote.get("close_time"))
            return getattr(self.ledger, action)(**args)

    def export_orders(self):
        rows = read_rows(self.ledger.db_path,
            "SELECT id,action,ticker,side,qty,price_units,gross_units,fee_units,realized_pnl_units,created_at FROM manual_orders ORDER BY id")
        output = StringIO(newline="")
        fields = ["id", "action", "ticker", "side", "qty", "price", "gross", "fee", "realized_pnl", "created_at"]
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            for name in ("price", "gross", "fee", "realized_pnl"):
                raw = row.pop(name + "_units")
                row[name] = "" if raw is None else f"{raw/10000:.4f}"
            writer.writerow(row)
        return output.getvalue().encode("utf-8-sig")

    def system(self):
        return dict(app="BTC Workspace", version="1.0.0", demo=self.demo,
            source=str(self.paths.source), state=str(self.paths.state), uptime_seconds=int(time.time()-self.started_at),
            models={"minute": (self.paths.source / "artifacts/minute_model.json").is_file(),
                    "strike_minute": (self.paths.source / "artifacts/strike_minute/current.json").is_file(),
                    "hourly": (self.paths.source / "artifacts/btc1h/model_bundle.joblib").is_file(),
                    "resale": (self.paths.source / "artifacts/contract_direction_display.json").is_file()},
            forecast_message=self.forecast_message)

    def close(self):
        self.stop_event.set()
        if self.feed:
            self.feed.stop()
            thread = getattr(self.feed, "_ws_thread", None)
            if thread:
                thread.join(timeout=6)
        for thread in self.threads:
            thread.join(timeout=1)
        self.ledger.close()
