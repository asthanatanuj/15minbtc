"""Local desktop monitor and human-controlled Robinhood review handoff."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import math
import os
import queue
import json
import sqlite3
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser
from datetime import datetime
from pathlib import Path

from .cli import ROOT, settle_pending, train_cached, watch_cycle
from .data import History, PublicClient, market_window, sync_history, CandleDataPending
from .model import load_model, model_path
from .paper import PaperLedger, Settings, entry_timing
from .review import DraftSigner, ReviewStore, build_ticket, recheck_ticket
from .robinhood import HUB, RobinhoodReader
from .signals import signal_side
from .secondary import BitstampClient, BitfinexClient, sync_bitstamp, sync_bitfinex
from .comparison import comparison
from .preferences import entry_budget, save_budget
from .quotes import QuoteMonitor
from .quote_audit import QuoteAudit
from .learning_runtime import LearningRuntime
from .cadence import aligned_ten_second
from .index_queue_lab import latest_index_queue
from .uncertainty_lab import latest_uncertainty
from .notifications import AlertService
from .notification_ui import AlertsWindow, show_signal_popup
from .retraining_policy import progress as retrain_progress, read_progress, record_training

BG, PANEL, LINE = "#0b131d", "#142130", "#2a3b4f"
FG, MUTED, GREEN, AMBER = "#eff5fc", "#9bb0c7", "#58e1bb", "#ffc87a"
RED = "#ff7189"


def local_time(value: float) -> str:
    # Windows can expand %Z to "Pacific Standard Time", which can push the
    # entire sidebar off-screen. Times here use the PC's local clock.
    return datetime.fromtimestamp(value).astimezone().strftime("%I:%M:%S %p").lstrip("0")


class ReviewWorker(threading.Thread):
    def __init__(self, cfg: Settings, events: queue.Queue, commands: queue.Queue,
                 stop: threading.Event, paused: threading.Event, signer: DraftSigner, config_path: Path | None = None):
        super().__init__(daemon=True, name="btc15-monitor")
        self.cfg, self.events, self.commands = cfg, events, commands
        self.stop, self.paused, self.signer = stop, paused, signer
        self.model = None
        self.refresh_at = 0.0
        self.pending = {}
        self.refresh_results = queue.Queue()
        self.refresher = None
        self.last_forecast = None
        self.data_notice = False
        self.config_path = config_path or ROOT / "config.json"
        self.quote_monitor = None
        self.quote_stop = threading.Event()
        self.alerts = None

    def emit(self, kind, value):
        self.events.put((kind, value))

    def refresh(self, force=False):
        """Runs on a separate thread; never touches the monitor's SQLite connections."""
        self.emit("connection", "Updating history and checking new settled-market count…")
        history = History(ROOT / "data/history.sqlite3")
        client = PublicClient(timeout=10)
        try:
            sync_history(history, client, self.cfg.training_history_days,
                         lambda s: self.emit("connection", s))
            markets = history.markets(int(time.time()) - self.cfg.training_history_days * 86400, int(time.time()))
            sync_bitstamp(ROOT / "data/bitstamp.sqlite3", markets, lambda s: self.emit("connection", s))
            sync_bitfinex(ROOT / "data/bitfinex.sqlite3", markets, lambda s: self.emit("connection", s))
        finally:
            history.db.close()
            client.session.close()
        path = ROOT / "artifacts/retraining_progress.json"
        status = retrain_progress(markets, self.model["latest_data_end"] if self.model else 0,
                                  time.time(), self.cfg.retrain_min_new_markets, read_progress(path))
        if self.model is not None and not force and not status["training_due"]:
            return {"data_only": True, "progress": status}
        model = train_cached(self.cfg.training_history_days, self.cfg, publish=False)
        record_training(path,status,model,time.time())
        return {"candidate_only": True, "model": model}

    def start_refresh(self, force=False):
        if self.refresher is not None and self.refresher.is_alive():
            return
        self.refresh_at = float("inf")

        def task():
            try:
                self.refresh_results.put((True, self.refresh(force=True) if force else self.refresh()))
            except Exception as exc:
                self.refresh_results.put((False, str(exc)))
                logging.exception("Model refresh failed")

        self.refresher = threading.Thread(target=task, daemon=True, name="btc15-pretraining")
        self.refresher.start()

    def accept_refresh(self):
        try:
            success, value = self.refresh_results.get_nowait()
        except queue.Empty:
            return
        if not success:
            self.refresh_at = time.time() + 900
            self.emit("connection", f"Model refresh failed; retrying later: {value}")
            return
        if value.get("data_only"):
            self.refresh_at = time.time() + self.cfg.model_refresh_hours * 3600
            p = value["progress"]
            self.emit("connection", f"Data updated: {p['new_settled_markets']}/{p['required_new_markets']} new settled markets; frozen model retained.")
            return
        if value.get("candidate_only"):
            self.refresh_at = time.time() + self.cfg.model_refresh_hours * 3600
            candidate = value["model"]
            self.emit("connection", f"Candidate {candidate['model_id']} trained; active model remains frozen pending validation.")
            return
        # Older refresh producers may return a model directly. They must not
        # regain the former automatic replacement behavior.
        self.emit("connection", f"Candidate {value.get('model_id', 'unknown')} trained; active weights remain frozen.")
        self.refresh_at = time.time() + self.cfg.model_refresh_hours * 3600

    def on_market(self, market):
        self.emit("market", market)
        if self.alerts is not None:
            self.alerts.market(market)
        if self.quote_monitor is not None:
            self.quote_monitor.set_market(market)
        if self.cfg.forecast_schedule == "every_minute":
            return  # Forecast/paper timing must not wait for broker-page discovery.
        try:
            self.reader.warm(market)
        except Exception as exc:
            self.emit("connection", f"Robinhood discovery: {exc}")

    def on_decision(self, decision, market):
        if self.alerts is not None:
            self.alerts.observe(decision, market, self.cfg)
        if self.quote_monitor is not None:
            self.quote_monitor.set_forecast(decision)
        token = (market["ticker"], decision.get("forecast_cutoff"))
        if self.last_forecast is not None and token != self.last_forecast:
            self.pending.clear()
            self.store.cancel_ready("A newer minute forecast is available")
        self.last_forecast = token
        self.emit("forecast", decision)
        if self.data_notice:
            self.emit('connection','Completed price data recovered; quote freshness is checked separately above.')
            self.data_notice = False
        if decision["action"] != "PAPER_BUY" or self.paused.is_set():
            return
        if market.get("provider") == "polymarket_us":
            return  # Temporary Polymarket is paper-only; no Robinhood handoff.
        self.pending[market["ticker"]] = (decision, market)

    def change_budget(self, value):
        cfg = save_budget(self.config_path, self.cfg, value)
        self.cfg = cfg
        self.paper.settings = cfg
        self.pending.clear()
        self.store.cancel_ready("Entry budget changed; wait for a new forecast")
        self.emit("settings", cfg)

    def offer_pending(self):
        for ticker, (decision, market) in list(self.pending.items()):
            _, end, _ = market_window(market)
            seconds = decision.get("decision_seconds_before_close", self.cfg.remaining_seconds)
            if time.time() >= end - seconds + self.cfg.entry_grace_seconds:
                self.pending.pop(ticker, None)
                continue
            try:
                rh = self.reader.read(market)
                ticket = build_ticket(decision, market, rh, self.cfg, time.time())
                if self.paused.is_set():
                    return
                if self.store.put(ticket):
                    self.emit("draft", ticket)
                self.pending.pop(ticker, None)
            except Exception as exc:
                self.emit("connection", f"No Robinhood draft: {exc}")
                logging.info("Robinhood draft skipped: %s", exc)

    def handoff(self, draft_id):
        if not self.cfg.trade_alerts_enabled or not self.cfg.paper_entries_enabled:
            raise ValueError("Research mode: trade handoffs disabled pending strategy validation")
        if self.paused.is_set():
            raise ValueError("Monitoring is paused")
        record = self.store.get(draft_id)
        if record["state"] != "ready":
            raise ValueError("This draft has already been handled")
        ticket = record["ticket"]
        if time.time() >= ticket["expires_at"]:
            raise ValueError("Draft expired; wait for the next signal")
        seconds = ticket["decision_seconds_before_close"]
        active_model = load_model(model_path(ROOT / "artifacts", seconds, self.cfg.forecast_schedule), seconds)
        if (active_model["synthetic"] or active_model["model_id"] != ticket["model_id"]
                or (active_model.get("decision_seconds_before_close") != seconds
                    and seconds not in active_model.get("supported_horizons_seconds", []))
                or time.time() - active_model["latest_data_end"] > self.cfg.max_model_age_days * 86400):
            raise ValueError("Model changed or is stale; wait for a fresh draft")
        reference = self.client.market(ticket["ticker"])
        if reference.get("status") not in ("active", "open"):
            raise ValueError("Reference contract has closed")
        self.reader.urls[ticket["ticker"]] = ticket["url"]
        rh = self.reader.read(reference)
        ticket = recheck_ticket(ticket, rh, self.cfg, time.time())
        if self.paused.is_set() or self.stop.is_set():
            raise ValueError("Monitoring was paused before handoff")
        self.store.reserve_handoff(ticket, self.cfg, time.time())
        try:
            url = self.signer.handoff_url(ticket, time.time())
            if not webbrowser.open(url, new=2):
                raise RuntimeError("Default browser could not be opened")
        except Exception as exc:
            self.store.handoff_failed(draft_id, str(exc))
            raise
        self.emit("handoff", ticket)

    def run(self):
        self.client = PublicClient(retries=1, timeout=5, history_path=ROOT / "data/history.sqlite3",
                                   provider_schedule_path=ROOT / "data/temporary_provider.json")
        self.client.secondary = BitstampClient(retries=1, timeout=5, history_path=ROOT / "data/bitstamp.sqlite3")
        self.client.third = BitfinexClient(retries=1, timeout=5, history_path=ROOT / "data/bitfinex.sqlite3")
        self.reader = RobinhoodReader()
        self.paper = PaperLedger(ROOT / "data/paper.sqlite3", self.cfg)
        self.store = ReviewStore(ROOT / "data/review.sqlite3")
        self.client.learning_runtime = LearningRuntime(ROOT, self.quote_stop, self.cfg)
        self.client.learning_runtime.start()
        self.quote_monitor = QuoteMonitor(self.cfg, self.events, self.quote_stop, ROOT / "data/quote_audit.sqlite3")
        self.client.paper_robinhood_quote = self.quote_monitor.entry_quote
        self.quote_monitor.start()
        try:
            try:
                self.model = load_model(model_path(ROOT / "artifacts", self.cfg.remaining_seconds, self.cfg.forecast_schedule),
                                        self.cfg.remaining_seconds)
                if self.model["synthetic"]:
                    self.model = None
                else:
                    self.emit("model", self.model)
                    # Keep cached parameters loaded while the next bank trains.
                    self.refresh_at = time.time() + self.cfg.model_refresh_hours * 3600
            except (ValueError, OSError):
                self.model = None
            self.store.cancel_ready("Monitor restarted; wait for a fresh forecast")
            last_settle = 0.0
            while not self.stop.is_set():
                force_refresh = False
                while True:
                    try:
                        command, value = self.commands.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        if command == "handoff":
                            self.handoff(value)
                        elif command == "dismiss":
                            self.store.dismiss(value)
                        elif command == "pause":
                            self.store.cancel_ready("Paused by you")
                            self.pending.clear()
                        elif command == "refresh":
                            force_refresh = True
                        elif command == "budget":
                            self.change_budget(value)
                    except Exception as exc:
                        self.emit("settings_error" if command == "budget" else "error", str(exc))
                        logging.info("Review command blocked: %s", exc)
                try:
                    now = time.time()
                    self.accept_refresh()
                    self.store.expire(now)
                    if now - last_settle >= 60:
                        settle_pending(self.paper, self.client, now)
                        last_settle = time.time()
                    if not self.paused.is_set():
                        if force_refresh or now >= self.refresh_at:
                            self.start_refresh(force=force_refresh)
                        if self.model is not None:
                            self.client.market_availability = None
                            status = watch_cycle(self.model, self.cfg, self.paper, self.client,
                                                 self.on_market, self.on_decision,
                                                 is_active=lambda: not self.paused.is_set() and not self.stop.is_set())
                            self.emit("status", status)
                            availability = self.client.market_availability
                            self.emit("market_availability", availability)
                            if availability is not None:
                                self.quote_monitor.set_market(None)
                            self.offer_pending()
                        else:
                            self.emit("status", "Pretraining the requested horizon. Forecasts start when ready.")
                    else:
                        self.emit("status", "Paused. New drafts and handoffs are disabled.")
                    history = self.store.recent(time.time())
                    self.emit("history", history)
                    for row in history:
                        if row["state"] == "ready" and not self.paused.is_set():
                            self.emit("restore", row["ticket"])
                            break
                except CandleDataPending as exc:
                    self.data_notice = True
                    self.emit("connection", f"Data pending: {exc}")
                    logging.info("Completed price data pending: %s", exc)
                except Exception as exc:
                    self.data_notice = True
                    self.emit("connection", f"Data unavailable; this poll was skipped: {exc}")
                    logging.exception("Monitor poll skipped")
                try:
                    self.emit("paper", self.paper.status(time.time()))
                    self.emit("trades", self.paper.recent_orders(limit=250))
                except sqlite3.Error:
                    self.emit("connection", "Paper account display temporarily unavailable; retrying.")
                self.emit("heartbeat", time.time())
                self.stop.wait(self.cfg.poll_seconds)
        finally:
            self.quote_stop.set()
            self.client.learning_runtime.close()
            self.store.db.close()
            self.paper.db.close()
            self.client.session.close()
            self.client.secondary.session.close()
            self.client.third.session.close()
            self.reader.session.close()


class ReviewDesk:
    def __init__(self, root: tk.Tk, cfg: Settings, demo: bool, config_path: Path | None = None):
        self.root, self.cfg, self.demo = root, cfg, demo
        self.worker_failed = False
        self.events, self.commands = queue.Queue(), queue.Queue()
        self.stop, self.paused = threading.Event(), threading.Event()
        self.ticket = None
        self.market = None
        self.market_availability = None
        self.busy = False
        self.last_heartbeat = 0.0
        self.forecast_cutoff = None
        self.latest_forecast = self.latest_quote = None
        self.latest_cadence = None
        self.latest_uncertainty = None
        self.spot_status = {}
        self.last_research_read = 0.
        self.quote_error = None
        self.config_path = config_path or ROOT / "config.json"
        self.signer = DraftSigner(ROOT)
        self.signer.install_public_key(ROOT / "handoff_extension")
        self.alerts = AlertService(ROOT, self.events, self.stop, self.paused)
        self.alert_window = None
        self.build_ui()
        self.alerts.start()
        if demo:
            self.show_demo()
        else:
            self.worker = ReviewWorker(cfg, self.events, self.commands, self.stop, self.paused, self.signer, self.config_path)
            self.worker.alerts = self.alerts
            self.worker.start()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(150, self.pump)

    def label(self, parent, text="", size=11, color=FG, bold=False, **kwargs):
        return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color,
                        font=("Segoe UI", size, "bold" if bold else "normal"), **kwargs)

    def button(self, parent, text, command, primary=False):
        return tk.Button(parent, text=text, command=command, bg=GREEN if primary else "#24374b",
                         fg=BG if primary else FG, activebackground="#80ecd0", relief="flat",
                         padx=15, pady=9, cursor="hand2", font=("Segoe UI", 10, "bold"),
                         disabledforeground="#73869b", borderwidth=0)

    def build_ui(self):
        r = self.root
        r.title("BTC15 Review Desk" + (" — DEMO" if self.demo else ""))
        height = min(940, r.winfo_screenheight() - 90)
        r.geometry(f"1160x{height}")
        r.minsize(1000, min(900, height))
        r.configure(bg=BG)
        style = ttk.Style(r)
        style.theme_use("clam")
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                        rowheight=30, borderwidth=0, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", background="#1f3144", foreground=MUTED,
                        font=("Segoe UI", 10, "bold"), padding=8)
        style.map("Treeview", background=[("selected", "#2c485b")])
        header = tk.Frame(r, bg=BG, padx=26, pady=8)
        header.pack(fill="x")
        self.label(header, "BTC15", 26, GREEN, True).pack(side="left")
        self.label(header, "  /  LIVE FORECAST & PAPER TRADING", 12, MUTED).pack(side="left", pady=8)
        self.mode = self.label(header, "DEMO · NO NETWORK" if self.demo else "MONITOR STARTING", 10, AMBER, True)
        self.mode.pack(side="right")
        if not self.cfg.trade_alerts_enabled or not self.cfg.paper_entries_enabled:
            self.label(r, "RESEARCH ONLY · buy prompts and account entries disabled · collecting fresh validation data",
                       10, AMBER, True).pack(fill="x", padx=26, pady=(0, 4))
        tools = tk.Frame(r, bg=BG, padx=26)
        tools.pack(fill="x")
        self.pause_button = self.button(tools, "Pause", self.toggle_pause)
        self.pause_button.pack(side="left", padx=(0, 8))
        self.refresh_button = self.button(tools, "Train candidate", lambda: self.commands.put(("refresh", None)))
        self.refresh_button.pack(side="left", padx=(0, 8))
        self.button(tools, "Browser helper setup", self.helper_setup).pack(side="left", padx=(0, 8))
        self.button(tools, "Quote audit", self.audit_report).pack(side="left", padx=(0, 8))
        self.button(tools, "Data & learning", self.learning_report).pack(side="left", padx=(0, 8))
        self.button(tools, "Signal timing", self.fast_report).pack(side="left", padx=(0, 8))
        self.button(tools, "Validation", self.validation_report).pack(side="left", padx=(0, 8))
        self.open_button = self.button(tools, "Open Robinhood", lambda: webbrowser.open(HUB))
        self.open_button.pack(side="right")
        pages = ttk.Notebook(r)
        pages.pack(fill="both", expand=True)
        body = tk.Frame(pages, bg=BG, padx=26, pady=8)
        pages.add(body, text='Forecasts')
        from .wallet_ui import WalletTab
        pages.add(WalletTab(pages, ROOT, self.stop, demo=self.demo), text='Profitable traders')
        from .resale_ui import ResaleTab
        pages.add(ResaleTab(pages, ROOT, self.stop, demo=self.demo), text='2 & 3 minute outlook')
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="both", expand=True, padx=(0, 16))
        right = tk.Frame(body, bg=PANEL, width=286, padx=18, pady=18)
        right.pack(side="right", fill="y", before=left)
        right.pack_propagate(False)
        top = tk.Frame(left, bg=PANEL, padx=20, pady=8)
        top.pack(fill="x")
        info = tk.Frame(top, bg=PANEL)
        info.pack(side="left", fill="both", expand=True)
        self.label(info, "CURRENT 15-MINUTE WINDOW", 10, MUTED, True).pack(anchor="w")
        self.window_text = self.label(info, "Connecting…", 16, FG, True)
        self.window_text.pack(anchor="w", pady=(5, 3))
        self.target_text = self.label(info, "Forecast at opening, then each minute.", 9, MUTED)
        self.target_text.pack(anchor="w")
        self.countdown = self.label(top, "—", 26, GREEN, True)
        self.countdown.pack(side="right", padx=(12, 0))
        cards = tk.Frame(left, bg=BG)
        cards.pack(fill="x", pady=10)
        self.cards = {}
        self.card_titles = {}
        self.rh_cards, self.gap_labels = {}, {}
        self.quote_headers = {}
        self.fast_cards = {}
        self.uncertainty_cards = {}
        for i, name in enumerate(("YES", "NO")):
            frame = tk.Frame(cards, bg=PANEL, padx=12, pady=10)
            frame.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            cards.grid_columnconfigure(i, weight=1)
            title = self.label(frame, name, 8, MUTED, True)
            title.pack(anchor="w")
            self.card_titles[name] = title
            values = tk.Frame(frame, bg=PANEL)
            values.pack(fill="x", pady=(6, 0))
            model_col = tk.Frame(values, bg=PANEL)
            model_col.pack(side="left", fill="x", expand=True)
            fast_col = tk.Frame(values, bg=PANEL)
            fast_col.pack(side="left", fill="x", expand=True)
            uncertainty_col = tk.Frame(values, bg=PANEL)
            uncertainty_col.pack(side="left", fill="x", expand=True)
            quote_col = tk.Frame(values, bg=PANEL)
            quote_col.pack(side="right", fill="x", expand=True)
            self.label(model_col, "MINUTE", 8, MUTED).pack(anchor="w")
            self.label(fast_col, "INDEX+QUEUE", 8, AMBER).pack(anchor="w")
            self.label(uncertainty_col, "UNCERTAINTY", 8, AMBER).pack(anchor="w")
            self.quote_headers[name] = self.label(quote_col, "RH ASK", 8, MUTED)
            self.quote_headers[name].pack(anchor="w")
            value = self.label(model_col, "—", 18, FG, True)
            value.pack(anchor="w")
            self.cards[name] = value
            fast = self.label(fast_col, "—", 18, MUTED, True)
            fast.pack(anchor="w")
            self.fast_cards[name] = fast
            uncertain = self.label(uncertainty_col, "—", 18, MUTED, True)
            uncertain.pack(anchor="w")
            self.uncertainty_cards[name] = uncertain
            quoted = self.label(quote_col, "—", 18, MUTED, True)
            quoted.pack(anchor="w")
            self.rh_cards[name] = quoted
            gap = self.label(frame, "Waiting for a matching quote", 9, MUTED, anchor="w")
            gap.pack(fill="x", pady=(4, 0))
            self.gap_labels[name] = gap
        self.quote_status = self.label(left, "Robinhood ask is the break-even probability before fees.", 9, MUTED,
                                       anchor="w", wraplength=770)
        self.quote_status.pack(fill="x", pady=(0, 8))
        self.cadence_status = self.label(left, "Minute and 10-second forecasts predict the same 15-minute settlement.",
                                         9, MUTED, anchor="w", wraplength=770)
        self.cadence_status.pack(fill="x", pady=(0, 4))
        self.spot_link = self.label(left, "1-MINUTE SPOT LAB · collecting price outcomes · click for details",
                                   9, AMBER, anchor="w", wraplength=770, cursor="hand2")
        self.spot_link.pack(fill="x", pady=(0, 8))
        self.spot_link.bind('<Button-1>', lambda event: self.spot_report())
        draft = tk.Frame(left, bg=PANEL, padx=20, pady=8)
        draft.pack(fill="x")
        self.draft_title = self.label(draft, "Waiting for the next forecast", 14, FG, True)
        self.draft_title.pack(anchor="w")
        self.draft_detail = self.label(draft, "YES turns green or NO turns red at 80% estimated probability.",
                                       10, MUTED, justify="left", wraplength=610)
        self.draft_detail.pack(anchor="w", pady=(4, 5))
        row = tk.Frame(draft, bg=PANEL)
        row.pack(fill="x")
        self.approve_button = self.button(row, "Review in Robinhood", self.review, True)
        self.approve_button.pack(side="left", padx=(0, 8))
        self.approve_button.configure(state="disabled")
        self.copy_button = self.button(row, "Copy draft", self.copy)
        self.copy_button.pack(side="left", padx=(0, 8))
        self.button(row, "Dismiss", self.dismiss).pack(side="left")
        self.button(row, "Alerts", self.alert_setup).pack(side="right")
        self.button(row, "Trials", lambda: webbrowser.open((ROOT / "data/reports/uncertainty/live.html"
            if (ROOT / "data/reports/uncertainty/live.html").exists() else ROOT / "data/reports/index-queue/live.html"
            if (ROOT / "artifacts/index_queue_trial.json").exists() else ROOT / "data/reports/profitability/live.html").as_uri())).pack(side="right", padx=6)
        self.label(draft, "Draft handoff only. You confirm the actual purchase inside Robinhood.",
                   9, AMBER, wraplength=610, justify="left").pack(anchor="w", pady=(6, 0))
        trade_header = tk.Frame(left, bg=BG)
        trade_header.pack(fill="x", pady=(10, 6))
        self.label(trade_header, "SIMULATED TRADES", 10, MUTED, True).pack(side="left")
        self.trade_count = self.label(trade_header, "Newest first · scroll for older trades", 9, MUTED)
        self.trade_count.pack(side="right")
        trade_frame = tk.Frame(left, bg=BG)
        trade_frame.pack(fill="both", expand=True)
        self.history = ttk.Treeview(trade_frame, columns=("time", "side", "qty", "limit", "state"),
                                    show="headings", height=4)
        for name, title, width in (("time", "Opened", 140), ("side", "Side", 70), ("qty", "Qty", 45),
                                    ("limit", "Cost", 70), ("state", "Paper result", 200)):
            self.history.heading(name, text=title)
            self.history.column(name, width=width, stretch=name == "state")
        trade_scroll = ttk.Scrollbar(trade_frame, orient="vertical", command=self.history.yview)
        self.history.configure(yscrollcommand=trade_scroll.set)
        trade_scroll.pack(side="right", fill="y")
        self.history.pack(side="left", fill="both", expand=True)
        self._trade_rows = {}
        self.label(right, "YOUR SETTINGS", 11, GREEN, True).pack(anchor="w")
        settings = ("Opening + every minute\n"
                    f"Minute entry window: {self.cfg.entry_grace_seconds}s\n"
                    f"Model probability ≥ {self.cfg.confidence_threshold:.0%}\n"
                    + (f"Selected ask < {self.cfg.max_entry_ask * 100:g}¢\n" if self.cfg.max_entry_ask < 1 else "")
                    + (f"Net edge after costs ≥ ${self.cfg.minimum_edge:.2f}\n" if self.cfg.paper_entry_policy == "value" else "")
                    + "One paper entry per market")
        if not self.cfg.paper_entries_enabled:
            settings += "\nAccount entries: OFF · shadow trials only"
        self.label(right, settings, 10, FG, justify="left").pack(anchor="w", pady=(10, 10))
        self.label(right, "ENTRY BUDGET ($)", 9, MUTED, True).pack(anchor="w")
        amount_row = tk.Frame(right, bg=PANEL)
        amount_row.pack(fill="x", pady=(6, 5))
        self.budget_value = tk.StringVar(value=f"{self.cfg.max_spend_per_trade:.2f}")
        self.budget_entry = tk.Entry(amount_row, textvariable=self.budget_value, width=11,
                                      font=("Segoe UI", 12), bg=BG, fg=FG, insertbackground=FG,
                                      relief="flat", borderwidth=6)
        self.budget_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.budget_entry.bind("<Return>", lambda e: self.apply_budget())
        self.budget_button = self.button(amount_row, "Apply", self.apply_budget)
        self.budget_button.pack(side="right")
        self.budget_status = self.label(right, "Applies to future entries · costs included", 8, MUTED, wraplength=246, justify="left")
        self.budget_status.pack(anchor="w", pady=(0, 12))
        self.label(right, "PAPER ACCOUNT", 10, MUTED, True).pack(anchor="w")
        self.paper_text = self.label(right, "$1,000.00 simulated", 11, FG, justify="left")
        self.paper_text.pack(anchor="w", pady=(10, 18))
        position_row = tk.Frame(right, bg=PANEL)
        position_row.pack(fill="x", pady=(0, 14))
        self.cards["PAPER POSITION"] = self.label(position_row, "No entry", 11, FG, True)
        self.cards["PAPER POSITION"].pack(side="left")
        self.cards["PAPER COST"] = self.label(position_row, "—", 11, MUTED)
        self.cards["PAPER COST"].pack(side="right")
        self.label(right, "MODEL VALIDATION", 10, MUTED, True).pack(anchor="w")
        self.model_text = self.label(right, "Loading report…", 10, MUTED, justify="left", wraplength=246)
        self.model_text.pack(anchor="w", pady=(10, 12))
        self.label(right, "No proven trading advantage.\nProbabilities and fees are estimates.\nEntry budget uses simulated cash.",
                   9, AMBER, justify="left", wraplength=246).pack(anchor="w", pady=(8, 0))
        footer = tk.Frame(r, bg="#101d2a", padx=26, pady=12)
        footer.pack(fill="x", side="bottom", before=pages)
        self.status = self.label(footer, "Starting…", 10, FG, anchor="w", justify="left", wraplength=1080)
        self.status.pack(fill="x")
        self.connection = self.label(footer, "Times are local to this PC · Public data only · No broker login or purchase API", 9, MUTED,
                                      anchor="w", justify="left", wraplength=1080)
        self.connection.pack(fill="x", pady=(6, 0))

    def update_trades(self, rows):
        """Keep row identities and the visible trade stable across background polls."""
        rows = sorted(rows, key=lambda r: (r["opened_at"], r["ticker"]), reverse=True)
        values = {}
        for row in rows:
            result = ("Pending settlement" if row["status"] == "open" else
                      f"{'Won' if row['payout'] else 'Lost'} · P&L ${(row['payout'] - row['cost']) / 10000:+.2f}")
            values[row["ticker"]] = (local_time(row["opened_at"]), row["side"].upper(),
                                    row["quantity"], f"${row['cost'] / 10000:.2f}", result)
        current = list(self.history.get_children())
        wanted = list(values)
        if current == wanted and self._trade_rows == values:
            return
        fraction = self.history.yview()[0]
        top = min(int(fraction * len(current)), len(current)-1) if current else 0
        anchor = current[top] if current else None
        offset = fraction * len(current) - top
        for key in current:
            if key not in values:
                self.history.delete(key)
        existing = set(current)
        for key, cells in values.items():
            if key not in existing:
                self.history.insert("", "end", iid=key, values=cells)
            elif self._trade_rows.get(key) != cells:
                self.history.item(key, values=cells)
        if current != wanted:
            for index, key in enumerate(wanted):
                self.history.move(key, "", index)
            if fraction <= 1e-9:
                self.history.yview_moveto(0)
            elif anchor in values:
                self.history.yview_moveto((wanted.index(anchor) + offset) / len(wanted))
        self._trade_rows = values
        self.trade_count.configure(text=f"{len(values)} recent · newest first · scroll for older")

    def show_demo(self):
        now = time.time()
        self.ticket = {"id": "demo", "synthetic": True, "side": "yes", "confidence": .86,
                       "observed_ask": .70, "limit_price": .71, "quantity": 13,
                       "estimated_total": 9.49, "target": 60000.0, "ticker": "SYNTHETIC EXAMPLE",
                       "expires_at": now + 3600, "close_time": now + self.cfg.remaining_seconds}
        self.window_text.configure(text="DEMO · Sample BTC window")
        self.target_text.configure(text="Synthetic target $60,000.00 · no real contract or quote")
        self.set_ticket(self.ticket)
        self.mode.configure(text="DEMO · NO NETWORK")
        self.model_text.configure(text="Synthetic interface preview.\nThese values are not live market data.")
        self.status.configure(text="Demo is ready. Review opens a local preview; it cannot open an order.")
        self.approve_button.configure(text="Review demo draft")
        self.pause_button.configure(state="disabled")
        self.refresh_button.configure(state="disabled")
        self.open_button.configure(state="disabled")

    def set_ticket(self, ticket):
        self.ticket, self.busy = ticket, False
        if self.demo:
            p = ticket["confidence"] if ticket["side"] == "yes" else 1 - ticket["confidence"]
            self.show_probabilities(p)
            self.cards["PAPER POSITION"].configure(text=f"{ticket['quantity']} {ticket['side'].upper()}")
            self.cards["PAPER COST"].configure(text=f"${ticket['estimated_total']:.2f}")
        self.draft_title.configure(text=f"{ticket['side'].upper()} · {ticket['quantity']} contracts · estimated ${ticket['estimated_total']:.2f}")
        self.draft_detail.configure(text="Review refreshes the Robinhood quote, opens the exact contract, and passes a signed draft to the optional browser helper.")
        self.approve_button.configure(state="normal")

    def show_probabilities(self, p):
        active = signal_side(p, self.cfg.confidence_threshold)
        for name, probability in (("YES", p), ("NO", 1 - p)):
            color = (GREEN if active == "yes" else RED) if name.lower() == active else MUTED
            self.cards[name].configure(text=f"{probability:.1%}", fg=color)
            self.card_titles[name].configure(fg=color)

    def update_comparison(self):
        if self.demo:
            for name, ask, p in (("YES", .70, .86), ("NO", .31, .14)):
                net = p - ask - self.cfg.fee_per_contract - self.cfg.slippage_per_contract
                self.rh_cards[name].configure(text=f"{ask:.1%}", fg=MUTED)
                self.gap_labels[name].configure(text=f"Minute gap {(p - ask) * 100:+.1f} pp · net {net * 100:+.1f} pp", fg=MUTED)
            self.quote_status.configure(text="SYNTHETIC PREVIEW · Sample Robinhood asks; no live quotes.", fg=AMBER)
            return
        result = comparison(self.latest_forecast, self.latest_quote, self.cfg, time.time())
        if not result["available"]:
            for name in ("YES", "NO"):
                self.rh_cards[name].configure(text="—", fg=MUTED)
                self.gap_labels[name].configure(text="Waiting for a matching quote", fg=MUTED)
            self.quote_status.configure(text=(self.market_availability["message"] if self.market_availability else
                "Selected venue unavailable: " + self.quote_error if self.quote_error else
                "Selected ask = break-even probability before fees. Quotes are loading."), fg=MUTED)
            return
        fresh = result["fresh"] and self.quote_error is None
        for name in ("YES", "NO"):
            side = result["sides"][name.lower()]
            self.rh_cards[name].configure(text=f"{side['ask_implied_probability']:.1%}" if side else "—",
                                          fg=FG if fresh else MUTED)
            if side is None:
                self.gap_labels[name].configure(text="No usable two-sided quote", fg=MUTED)
            else:
                color = (GREEN if side["net_gap"] > 0 else RED if side["net_gap"] < 0 else MUTED) if fresh and result['actionable'] else MUTED
                self.gap_labels[name].configure(
                    text=f"Minute gap {side['gross_gap'] * 100:+.1f} pp · net {side['net_gap'] * 100:+.1f} pp", fg=color)
        age = result["quote_age_seconds"]
        label = "Fresh" if fresh else "Delayed / unverified refresh"
        timing = '' if result['actionable'] else ' · forecast entry window expired'
        self.quote_status.configure(text=f"{label} · quote age {max(0, age):.0f}s{timing} · {result['source']} · Ask is before fees.",
                                    fg=MUTED if fresh else AMBER)

    def update_research(self, now):
        if self.demo:
            self.cadence_status.configure(text='SYNTHETIC PREVIEW · Ten-second research does not control entries.')
            return
        if now-self.last_research_read >= 1:
            self.last_research_read = now
            try:
                self.latest_cadence = latest_index_queue(ROOT/'artifacts/index_queue/status.json', now)
                self.latest_uncertainty = latest_uncertainty(ROOT/'artifacts/uncertainty/status.json', now)
                path = ROOT/'artifacts/spot_minute/status.json'
                if path.exists():
                    self.spot_status = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                self.latest_cadence = None
                self.latest_uncertainty = None
        p = aligned_ten_second(self.latest_forecast, self.latest_cadence, now)
        u = aligned_ten_second(self.latest_forecast, self.latest_uncertainty, now)
        if self.paused.is_set():
            p = None
            u = None
        for name in ('YES', 'NO'):
            self.fast_cards[name].configure(text=f"{(p if name=='YES' else 1-p):.1%}" if p is not None else '—',
                                            fg=AMBER if p is not None else MUTED)
            self.uncertainty_cards[name].configure(text=f"{(u if name=='YES' else 1-u):.1%}" if u is not None else '—',
                                                   fg=AMBER if u is not None else MUTED)
        if p is not None:
            self.cadence_status.configure(text=f"Index+queue {local_time(self.latest_cadence['created_at'])} · independent 10s model · Trials for results · research only")
        else:
            self.cadence_status.configure(text='Index+queue model waiting for fresh matching inputs · research only; no account entries.')
        if u is not None:
            self.cadence_status.configure(text=f"Uncertainty {local_time(self.latest_uncertainty['created_at'])} · 10s research models · Trials: reliability, costs and entry delays")
        latest = self.spot_status.get('latest')
        if latest and latest['created_at'] <= now < min(latest['close_time'], latest['created_at']+20):
            sp = latest.get('p_up')
            estimate = f"{'UP' if sp>=.5 else 'DOWN'} {max(sp,1-sp):.1%}" if sp is not None else 'model warming up'
            self.spot_link.configure(text=f"1-MINUTE SPOT LAB · {estimate} · ${latest['price']:,.2f} vs start ${latest['reference_price']:,.2f} · ends {local_time(latest['close_time'])} · details")
        else:
            self.spot_link.configure(text=f"1-MINUTE SPOT LAB · {self.spot_status.get('labeled_windows',0)} observed outcomes · collecting · click for details")

    def spot_report(self):
        status = self.spot_status
        fit = status.get('research_fit', {})
        future = status.get('prospective', {})
        lines = ['Target: Coinbase midpoint at the end of each minute versus its start.',
                 'Separate from the 15-minute CF Benchmarks contract.', '',
                 f"Observed minute outcomes: {status.get('labeled_windows',0)}; flat: {status.get('flat_windows',0)}",
                 f"Missing boundary prices: {status.get('unobserved_windows',0)} (excluded)",
                 f"Live snapshots: {status.get('live_snapshots',0)} across {status.get('live_windows',0)} minutes",
                 'Six ten-second updates share one minute outcome.', '',
                 f"Model: {'frozen research fit' if status.get('model_id') else 'collecting at least 500 labeled minutes'}"]
        opening = fit.get('validation', {}).get('opening', {})
        if opening.get('accuracy') is not None:
            lines.append(f"Retrospective opening accuracy: {opening['accuracy']:.1%} on {opening['count']} minutes")
        current = future.get('opening', {})
        lines += [f"New opening predictions scored: {current.get('count',0)}",
                  f"Opening accuracy so far: {current['accuracy']:.1%}" if current.get('accuracy') is not None else 'Waiting for new opening outcomes.',
                  '', 'Backfilled inputs do not count as live predictions.',
                  'A better one-minute score does not establish a 15-minute advantage.',
                  'No purchases or account changes come from this experiment.']
        messagebox.showinfo('One-minute spot lab', '\n'.join(lines), parent=self.root)

    def apply_budget(self):
        try:
            amount = entry_budget(self.budget_value.get())
        except ValueError as exc:
            self.budget_status.configure(text=str(exc), fg=AMBER)
            return
        if self.demo:
            self.budget_status.configure(text="Preview does not change live settings.", fg=AMBER)
            return
        self.budget_button.configure(state="disabled")
        self.budget_status.configure(text="Applying to future entries…", fg=MUTED)
        self.commands.put(("budget", amount))

    def audit_report(self):
        path = ROOT / "data/quote_audit.sqlite3"
        if self.demo or not path.exists():
            messagebox.showinfo("Quote audit", "No live observations yet. Keep the monitor running to collect fresh paired quotes.", parent=self.root)
            return
        audit = QuoteAudit(path)
        try:
            report = audit.report(self.cfg.confidence_threshold, self.cfg.minimum_edge)
        finally:
            audit.db.close()
        lines = [f"Recorded forecast/quote pairs: {report['observed_forecasts']}",
                 f"Research filter: model ≥ {self.cfg.confidence_threshold:.0%}, estimated net edge ≥ ${self.cfg.minimum_edge:.2f}"]
        for horizon, sample in report["followups"].items():
            if sample["count"]:
                lines.append(f"\nAfter {horizon}s: {sample['count']} forecasts / {sample['contracts']} markets\n"
                    f"Bid above entry ask: {sample['bid_above_entry_ask_fraction']:.1%}\n"
                    f"Mean change after assumed costs: ${sample['mean_change_after_assumed_round_trip_costs']:+.4f} / contract")
            else:
                lines.append(f"\nAfter {horizon}s: no qualifying fresh follow-ups yet")
        lines.append("\nProspective observations only. These are not actual fills or proven trading returns.")
        messagebox.showinfo("Does the quote follow the forecast?", "\n".join(lines), parent=self.root)

    def validation_report(self):
        path = ROOT / "artifacts/forecast_validation/status.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            messagebox.showinfo("Forecast validation", "The validation report is warming up. It refreshes every minute.", parent=self.root)
            return
        def percent(value):
            return "n/a" if value is None else f"{value:.1%}"
        overall, full = report["all_available_trajectories"], report["complete_trajectories"]
        lines = [f"Updated: {local_time(report['generated_at'])} (refreshes every minute)",
                 f"Experiment policy: {report['rules']['paper_entry_policy']}; ask < {report['rules']['max_entry_ask_exclusive'] * 100:g}¢",
                 f"Scored forecasts: {report['labeled_forecasts']}; settled markets: {overall['markets']}",
                 f"Overall wrong majority: {overall['majority_wrong']} / {overall['majority_calls']} markets",
                 f"Complete 15-minute histories: {full['markets']}; majority wrong {full['majority_wrong']} / {full['majority_calls']}",
                 "", "All logged model versions — first call per market per band:"]
        for band in report["confidence_bands"]:
            lines.append(f"{band['band']}: {band['markets']} markets; expected {percent(band['mean_confidence'])}, correct {percent(band['accuracy'])}")
        lines += ["", "Quote-based entry experiments — winners AND losers:"]
        for threshold, policy in report["policy_experiments"].items():
            net = policy["mean_quote_based_settlement_net_per_contract"]
            net_text = "n/a" if net is None else f"${net:+.4f}"
            lines.append(f"{threshold}: {policy['winning_calls']} wins / {policy['losing_calls']} losses; mean net {net_text} per contract")
        lower = report["lower_confidence_no_prior_paper_order"]
        lines += [f"Lower-confidence entries without an earlier paper order: {lower['winning_calls']} wins / {lower['losing_calls']} losses",
                  "", "Quote counterfactuals assume costs; fills and account limits are not simulated.",
                  "Model versions and remaining-minute scores are separated in the full report.",
                  "Live confidence threshold is unchanged. This report never activates a model.",
                  "", str(ROOT / "data/reports/forecast-validation/latest/report.html")]
        messagebox.showinfo("Every-prediction validation", "\n".join(lines), parent=self.root)

    def learning_report(self):
        lines = ["Feedback uses verified final outcomes from all forecasts, including untraded markets."]
        status_path = ROOT / "artifacts/feedback/status.json"
        if status_path.exists():
            status = json.loads(status_path.read_text(encoding="utf-8"))
            learned = status.get("learning", {})
            lines += [f"Resolved markets: {status['resolved_contracts']}; labeled minute forecasts: {status['labeled_minute_forecasts']}",
                      f"Learning: {learned.get('state', 'collecting')}",
                      f"Active feedback model: {status.get('active_feedback_model_id') or 'base model; feedback not validated yet'}",
                      f"Eligible markets: {learned.get('eligible_contracts', learned.get('prospective_contracts', 0))} / "
                      f"{learned.get('required_contracts', 500)}"]
        lines += ["", "New feedback weights start in shadow mode.",
                  "Activation needs at least 100 later markets across 3 UTC days and better Brier scores."]
        lead_path=ROOT/'artifacts/lead/status.json'
        if lead_path.exists():
            lead=json.loads(lead_path.read_text(encoding='utf-8'))
            lines += ['', 'Five-second signal timing:',lead['mode'],
                      f"Training markets: {lead.get('eligible_contracts',0)} / 500",
                      f"Paired quote samples: {lead.get('quote_paired_snapshots',0)}",
                      'Release needs 100 earlier, cheaper signals across 7 UTC days,',
                      'with no accepted accuracy loss and better observed entry prices.']
        lines += ['', 'Data feeds:']
        database = ROOT / "data/research.sqlite3"
        if database.exists():
            db = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                for source, checked, state in db.execute("SELECT source,checked_at,state FROM feed_status ORDER BY source"):
                    age = max(0, int(time.time() - checked))
                    lines.append(f"{source}: {state} (checked {age}s ago)")
            finally:
                db.close()
        lines += ["", "BRTI and IEX stocks need local credentials/entitlements.",
                  "News topics are collected for testing; no direction is assumed.",
                  "Macro calendar covers BEA releases; coverage is partial.", "Setup: FEED_SETUP.md in the project folder."]
        messagebox.showinfo("Data and feedback learning", "\n".join(lines), parent=self.root)

    def fast_report(self):
        path=ROOT/'artifacts/lead/status.json'
        if not path.exists():
            messagebox.showinfo('Signal timing research','The five-second collector is warming up.',parent=self.root)
            return
        status=json.loads(path.read_text(encoding='utf-8'))
        gate=status.get('validation',{})
        lines=[status['mode'],'',f"Labeled markets: {status.get('eligible_contracts',0)} / 500 for a release-eligible fit",
               f"Live snapshots: {status.get('live_snapshots',0)}; paired fresh quotes: {status.get('quote_paired_snapshots',0)}",
               f"Later early/cheap signals: {gate.get('early_cheap_contracts',0)} / 100",
               f"Days with those signals: {gate.get('early_cheap_days',0)} / 7"]
        latest=status.get('latest_live')
        if latest and latest.get('shadow_p') is not None:
            p=latest['shadow_p'];side='yes' if p>=.5 else 'no'
            label='Validated fast' if status.get('active_model_id')==latest.get('shadow_id') else 'Experimental'
            ask=latest.get(side+'_ask')
            lines += ['',f"Recorded {local_time(latest['created_at'])} (research sample)",
                      f"{label} {side.upper()}: {max(p,1-p):.1%}; incumbent same side: {(latest['baseline_p'] if side=='yes' else 1-latest['baseline_p']):.1%}",
                      f"Robinhood ask: {ask:.1%}" if ask is not None else 'Waiting for a fresh quote after that prediction.']
        crossing=status.get('price_threshold_crossings',{})
        refresh_path=ROOT/'artifacts/lead_refresh/status.json'
        if refresh_path.exists():
            refresh=json.loads(refresh_path.read_text(encoding='utf-8'))
            refreshed=refresh.get('latest_live') or {}
            lines += ['', 'Fresh-price trial: confidence can rise or fall.',
                      f"Live samples: {refresh.get('live_snapshots',0)}; labeled markets: {refresh.get('eligible_contracts',0)} / 500"]
            if refresh.get('correction_strength') == 0:
                lines.append('Calibration selected zero correction; retaining incumbent.')
            if refreshed.get('shadow_p') is not None:
                rp=refreshed['shadow_p'];rs='YES' if rp>=.5 else 'NO'
                lines.append(f"Experimental {rs}: {max(rp,1-rp):.1%} at {local_time(refreshed['created_at'])}")
            lines.append('Separate prospective trial; does not change entries.')
        lines += ['',f"Cheap experimental 80% signals: {crossing.get('markets',0)} distinct markets",
                  f"Later Robinhood 80-cent ask observed: {crossing.get('later_80pct_ask_observed',0)}",
                  '', 'Release requires preserved first-signal and overall accuracy,',
                  'probability quality, coverage and cheaper observed entries.',
                  'Experimental readings do not control trades. Public quotes are not fills.',
                  'More details: python main.py fast-report']
        messagebox.showinfo('Signal timing research','\n'.join(lines),parent=self.root)

    def review(self):
        if not self.ticket or self.busy or self.paused.is_set():
            return
        if self.demo:
            messagebox.showinfo("Demo review only", "Sample draft: YES · 13 contracts · $0.710 limit.\n\n"
                                "In normal use the app opens the matching Robinhood contract.\n"
                                "The helper can fill quantity and highlight the side.\n"
                                "You review and confirm the purchase in Robinhood.\n\n"
                                "No browser or real-money action occurred.", parent=self.root)
            return
        if time.time() >= self.ticket["expires_at"]:
            self.status.configure(text="Draft expired. Wait for a new verified signal.")
            return
        self.busy = True
        self.approve_button.configure(state="disabled")
        self.status.configure(text="Rechecking the exact Robinhood contract and quote before opening…")
        self.commands.put(("handoff", self.ticket["id"]))

    def copy(self):
        if not self.ticket:
            return
        t = self.ticket
        text = (f"DRAFT ONLY — {'DEMO' if self.demo else t['ticker']}\n{t['side'].upper()} · {t['quantity']} contracts\n"
                f"Limit: ${t['limit_price']:.3f}\nEstimated total incl. assumed fees: ${t['estimated_total']:.2f}\n"
                f"Target: ${t['target']:,.2f}\nExpires: {local_time(t['expires_at'])}\n"
                "Review Robinhood's actual price and fees; purchase manually.")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status.configure(text="Draft copied. This does not place an order.")

    def dismiss(self):
        if self.ticket and not self.demo:
            self.commands.put(("dismiss", self.ticket["id"]))
        self.ticket = None
        self.approve_button.configure(state="disabled")
        self.draft_title.configure(text="Draft dismissed")

    def toggle_pause(self):
        if self.paused.is_set():
            self.paused.clear()
            self.pause_button.configure(text="Pause")
            self.refresh_button.configure(state="normal")
        else:
            self.paused.set()
            self.commands.put(("pause", None))
            self.pause_button.configure(text="Resume")
            self.refresh_button.configure(state="disabled")
            self.ticket = None
            self.approve_button.configure(state="disabled")

    def helper_setup(self):
        path = ROOT / "handoff_extension/SETUP.html"
        webbrowser.open(path.as_uri())

    def pump(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "market":
                    alternate = value.get("provider") == "polymarket_us"
                    self.open_button.configure(text="Open Polymarket" if alternate else "Open Robinhood",
                        command=lambda url="https://polymarket.us/live/crypto" if alternate else HUB: webbrowser.open(url))
                    for label in self.quote_headers.values():
                        label.configure(text="PM US ASK" if alternate else "RH ASK")
                    if not self.market or self.market["ticker"] != value["ticker"]:
                        self.ticket = None
                        self.busy = False
                        for label in self.cards.values():
                            label.configure(text="—", fg=MUTED)
                        for label in self.card_titles.values():
                            label.configure(fg=MUTED)
                        self.forecast_cutoff = None
                        self.latest_forecast = self.latest_quote = None
                        self.quote_error = None
                        self.approve_button.configure(state="disabled", text="Polymarket · paper only" if alternate else "Review in Robinhood")
                        self.draft_title.configure(text="Waiting for the minute forecast")
                        self.draft_detail.configure(text="No draft is ready for this window yet.")
                    self.market = value
                    start, end, target = market_window(value)
                    self.window_text.configure(text=f"{local_time(start)} – {local_time(end)}")
                    self.target_text.configure(text=f"{'Polymarket US · paper until 2 AM' if alternate else 'Robinhood / Kalshi'} · target ${target:,.2f}")
                elif kind == "market_availability":
                    self.market_availability = value
                    if value is not None:
                        self.market = self.latest_forecast = self.latest_quote = self.forecast_cutoff = None
                        self.latest_cadence = self.ticket = None
                        self.window_text.configure(text=value["title"])
                        self.target_text.configure(text="Public data connected · waiting for a tradable contract")
                        self.countdown.configure(text="—")
                        self.draft_title.configure(text="Waiting for trading to resume" if value["state"] == "exchange_paused" else "Waiting for the next BTC market")
                        self.draft_detail.configure(text=value["message"])
                        self.approve_button.configure(state="disabled")
                        for name in ("YES", "NO"):
                            self.cards[name].configure(text="—", fg=MUTED)
                            self.card_titles[name].configure(fg=MUTED)
                elif kind == "signal_alert":
                    show_signal_popup(self.root, self.alerts, value)
                elif kind == "alert_status":
                    if self.alert_window and self.alert_window.window.winfo_exists():
                        self.alert_window.status.set(value)
                    logging.info("Notifications: %s", value)
                elif kind == "draft":
                    self.set_ticket(value)
                    self.connection.configure(text="Exact Robinhood exchange symbol, target, window and quote checked.")
                    self.root.deiconify()
                    self.root.lift()
                elif kind == "forecast":
                    self.latest_forecast = value
                    self.forecast_cutoff = value.get("forecast_cutoff")
                    self.show_probabilities(value["p_yes"])
                    position = value.get("paper_position")
                    if position:
                        self.cards["PAPER POSITION"].configure(text=f"{position['quantity']} {position['side'].upper()}")
                        self.cards["PAPER COST"].configure(text=f"${position['cost']:.2f}")
                    if self.ticket and self.forecast_cutoff is not None and self.ticket["close_time"] - self.ticket["decision_seconds_before_close"] != self.forecast_cutoff:
                        self.ticket = None
                        self.approve_button.configure(state="disabled")
                    if not self.ticket:
                        self.draft_title.configure(text=("Simulated entry opened · forecasts keep updating" if value["action"] == "PAPER_BUY"
                            else "Simulated position held · forecasts keep updating" if position
                            else f"Updated {local_time(value.get('forecast_created_at',self.forecast_cutoff) or time.time())} · {value['side'].upper()} {value['confidence']:.1%} estimated"))
                        self.draft_detail.configure(text=value["reason"])
                        context = value.get("pattern_context", {})
                        if context:
                            self.draft_detail.configure(text=f"Regime: {value.get('regime', 'unknown')} · " + value["reason"] + "\nBTC returns: " + " · ".join(
                                f"{label} {context[key]:+.2f}%" for label, key in
                                (("15m", "15m_return_pct"), ("1h", "60m_return_pct"),
                                 ("3h", "180m_return_pct"), ("24h", "1440m_return_pct"))))
                elif kind == "quote":
                    if self.market and value["ticker"] == self.market["ticker"]:
                        self.latest_quote = value
                        self.quote_error = None
                elif kind == "quote_error":
                    self.quote_error = value
                elif kind == "settings":
                    self.cfg = value
                    self.budget_value.set(f"{value.max_spend_per_trade:.2f}")
                    self.budget_button.configure(state="normal")
                    self.budget_status.configure(text=f"Next eligible entry: up to ${value.max_spend_per_trade:.2f}", fg=GREEN)
                    self.ticket = None
                    self.approve_button.configure(state="disabled")
                elif kind == "settings_error":
                    self.budget_button.configure(state="normal")
                    self.budget_status.configure(text=str(value), fg=AMBER)
                elif kind in ("status", "connection"):
                    getattr(self, kind).configure(text=str(value))
                    if kind == "status" and not self.ticket and "missed the " in str(value):
                        self.draft_title.configure(text="Decision point missed · waiting for the next window")
                        self.draft_detail.configure(text=f"The model evaluates near {self.cfg.decision_minutes_before_close} minutes remaining. Late entries are skipped.")
                    elif (kind == "status" and not self.ticket and "already evaluated;" in str(value)
                          and self.cards["YES"].cget("text") == "—"):
                        self.draft_title.configure(text="Window already evaluated · monitoring continues")
                        self.draft_detail.configure(text=f"The next forecast is at {self.cfg.decision_minutes_before_close} minutes remaining in the next window.")
                elif kind == "error":
                    self.busy = False
                    self.status.configure(text="Review blocked: " + value)
                elif kind == "handoff":
                    self.ticket = None
                    self.busy = False
                    self.approve_button.configure(state="disabled")
                    self.draft_title.configure(text="Opened for manual review · no order assumed")
                    self.draft_detail.configure(text="Choose the highlighted side and verify the limit price, quantity and fees in Robinhood. Its purchase button is your final approval.")
                elif kind == "heartbeat":
                    self.last_heartbeat = value
                elif kind == "paper":
                    self.paper_text.configure(text=f"${value['cash']:,.2f} simulated cash\n"
                        f"P&L ${value['realized_pnl']:+.2f}\n{value['open_positions']} unresolved")
                elif kind == "model":
                    report = value["report"]["held_out"]
                    per = value["report"].get("per_horizon", {})
                    opening = per.get("900", report)
                    venues = 3 if value.get("uses_third_feed") else 2 if value.get("requires_secondary_feed") else 1
                    self.model_text.configure(text=f"Research opening accuracy {opening['accuracy']:.1%}\n"
                        f"{venues} price feeds · per-minute calibration\nContext: 15m / 1h / 3h / 24h\n"
                        f"Frozen model · data check {self.cfg.model_refresh_hours:g}h\n"
                        f"Candidate refit after {self.cfg.retrain_min_new_markets} new markets")
                elif kind == "history":
                    continue
                elif kind == "trades":
                    self.update_trades(value)
                elif kind == "restore":
                    if not self.ticket or self.ticket["id"] != value["id"]:
                        self.set_ticket(value)
        except queue.Empty:
            pass
        now = time.time()
        self.update_comparison()
        self.update_research(now)
        expiry = entry_timing(self.forecast_cutoff,self.cfg.entry_grace_seconds,self.latest_forecast)[1] if self.forecast_cutoff is not None else 0
        if not self.demo and (self.paused.is_set() or self.forecast_cutoff is None or now >= expiry):
            for name in ("YES", "NO"):
                self.cards[name].configure(fg=MUTED)
                self.card_titles[name].configure(fg=MUTED)
        if self.market:
            _, end, _ = market_window(self.market)
            seconds = max(0, int(end - now))
            self.countdown.configure(text=f"{seconds // 60:02d}:{seconds % 60:02d}  to close")
        elif self.demo:
            self.countdown.configure(text=f"{self.cfg.decision_minutes_before_close:02d}:00 · demo")
        if self.ticket and not self.demo:
            seconds = self.ticket["expires_at"] - now
            if seconds <= 0:
                self.approve_button.configure(state="disabled")
                self.draft_title.configure(text="Manual draft expired · forecasts continue")
                self.ticket = None
                self.busy = False
            elif not self.busy and not self.paused.is_set():
                self.approve_button.configure(state="normal", text=f"Review in Robinhood · {math.ceil(seconds)}s")
        if not self.demo:
            age = now - self.last_heartbeat if self.last_heartbeat else None
            text = "PAUSED" if self.paused.is_set() else (
                "MONITORING" if age is not None and age < 30 else "CONNECTING / REFRESHING")
            if text == "MONITORING" and self.market_availability:
                text = "EXCHANGE PAUSED" if self.market_availability["state"] == "exchange_paused" else "WAITING FOR MARKET"
            self.mode.configure(text=text, fg=GREEN if text == "MONITORING" else AMBER)
            if not self.worker.is_alive() and not self.stop.is_set():
                logging.error('Monitor worker stopped unexpectedly; exiting for recovery')
                self.worker_failed = True
                self.close()
                return
        if not self.stop.is_set():
            self.root.after(200, self.pump)

    def alert_setup(self):
        if self.alert_window and self.alert_window.window.winfo_exists():
            self.alert_window.window.lift()
            return
        self.alert_window = AlertsWindow(self.root, self.alerts)

    def close(self):
        self.stop.set()
        self.paused.set()
        self.root.destroy()


def launch(cfg: Settings, demo: bool = False, config_path: Path | None = None):
    logdir = ROOT / "data/logs"
    logdir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(logdir / "review.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    root = tk.Tk()
    desk = ReviewDesk(root, cfg, demo, config_path)
    root.mainloop()
    if desk.worker_failed:
        raise RuntimeError('Monitor worker stopped unexpectedly')
