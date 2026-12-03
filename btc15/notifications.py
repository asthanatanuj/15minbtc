"""Fresh, once-per-market review alerts. No brokerage order operations."""
from __future__ import annotations

import base64
import ctypes
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

import requests

from .data import market_window
from .paper import entry_timing
from .robinhood import validate_event_url


def clock_text(value):
    return datetime.fromtimestamp(value).astimezone().strftime("%H:%M:%S %Z")


@dataclass(frozen=True)
class SignalAlert:
    ticker: str
    model_id: str
    cutoff: float
    side: str
    confidence: float
    ask: float
    quote_at: float
    quote_as_of: float
    created_at: float
    expires_at: float
    close: float
    target: float
    budget: float
    price_cap: float
    max_quote_age: float
    url: str
    test: bool = False

    @property
    def key(self):
        return (self.ticker, self.model_id, self.cutoff, self.side, True)

    @property
    def title(self):
        return "BTC15 TEST — no trade" if self.test else f"BTC15 — REVIEW {self.side.upper()}"

    def text(self, expired=False):
        if self.test:
            return "TEST ONLY. This device received a BTC15 test alert. This is not a trading signal."
        prefix = "EXPIRED — DO NOT ACT\n" if expired else ""
        return (prefix +
                f"Review {self.side.upper()} · BTC 15-minute market\n"
                f"Model: {self.confidence:.1%} estimated probability\n"
                f"RH ask observed: {self.ask*100:g}¢ at {clock_text(self.quote_at)}\n"
                f"Budget: up to ${self.budget:,.2f}; recheck live ask < {self.price_cap*100:g}¢\n"
                f"Target: ${self.target:,.2f} · closes {clock_text(self.close)}\n"
                f"Forecast expires {clock_text(self.expires_at)}\n"
                f"{self.ticker}\nManual review and purchase required. Prices can move; fees are additional.")


def decision_key(decision, market, cfg):
    p = decision.get("p_yes", .5)
    valid = isinstance(p, (int, float)) and math.isfinite(p) and 0 <= p <= 1
    side = "yes" if valid and p >= .5 else "no"
    qualified = valid and max(p, 1-p) >= cfg.confidence_threshold
    return (market.get("ticker"), decision.get("model_id"), decision.get("forecast_cutoff"), side, qualified)


def signal_alert(decision, market, cfg, now):
    """Recheck signal and exact RH provenance, independently of paper cash/drafts."""
    try:
        if (not cfg.trade_alerts_enabled or cfg.paper_entry_policy != "confidence" or cfg.paper_quote_source != "robinhood"
                or market.get("provider") == "polymarket_us" or decision.get("action") == "HOLD"):
            return None
        ticker, model, cutoff, side, qualified = decision_key(decision, market, cfg)
        if not qualified or not model or decision.get("ticker") != ticker:
            return None
        start, close, target = market_window(market)
        proof = decision["quote_provenance"]
        if (proof["source"] != "Robinhood public quote feed" or proof["ticker"] != ticker
                or (proof["start"], proof["close"], proof["target"]) != (start, close, target)
                or not proof["contract_id"]):
            return None
        url = validate_event_url(proof["url"])
        data_as_of, deadline = entry_timing(cutoff, cfg.entry_grace_seconds,
                                            decision.get("probability_provenance"))
        deadline = min(deadline, close)
        ask, bid = proof[f"{side}_ask"], proof[f"{side}_bid"]
        quote_at, received = proof["quote_at"], proof["received_at"]
        book_at = decision["quote_as_of"]
        values = (now, cutoff, data_as_of, deadline, close, target, ask, bid, quote_at, received, book_at)
        if not all(isinstance(v, (float, int)) and math.isfinite(v) for v in values):
            return None
        if (not start <= cutoff < close or not cutoff <= data_as_of <= now < deadline
                or not 0 < bid <= ask < cfg.max_entry_ask
                or decision["ask"] != ask or decision["side"] != side
                or not quote_at <= received <= now or not book_at <= now
                or now-min(quote_at, book_at) > cfg.max_quote_age_seconds):
            return None
        p = decision["p_yes"]
        return SignalAlert(ticker, model, cutoff, side, max(p, 1-p), ask, quote_at, book_at,
                           now, deadline, close, target, cfg.max_spend_per_trade,
                           cfg.max_entry_ask, cfg.max_quote_age_seconds, url)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def test_alert():
    now = time.time()
    return SignalAlert("TEST", "test", now, "yes", .8, .75, now, now, now, now+60,
                       now+900, 0, 0, .9, 60, "", test=True)


def _dpapi(data: bytes, decrypt=False) -> bytes:
    if os.name != "nt":
        raise ValueError("Secure phone credential storage currently requires Windows")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    # CRYPTPROTECT_UI_FORBIDDEN; DPAPI binds the ciphertext to the current Windows user.
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        ok = crypt.CryptProtectData(ctypes.byref(source), "BTC15 Telegram", None, None, None, 1, ctypes.byref(output))
    if not ok:
        raise ValueError("Windows could not unlock/save the phone token for this user")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


@dataclass(frozen=True)
class AlertSettings:
    pc_enabled: bool = True
    sound: bool = True
    phone_enabled: bool = False
    token_encrypted: str = ""
    chat_id: int = 0
    bot_username: str = ""

    def token(self):
        if not self.token_encrypted:
            return ""
        return _dpapi(base64.b64decode(self.token_encrypted), decrypt=True).decode("utf-8")


def load_settings(path):
    if not Path(path).exists():
        return AlertSettings()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    settings = AlertSettings(**raw)
    if (any(type(getattr(settings, key)) is not bool for key in ("pc_enabled", "sound", "phone_enabled"))
            or type(settings.chat_id) is not int or settings.chat_id < 0):
        raise ValueError("Invalid alert settings")
    return settings


def save_settings(path, settings):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(settings), indent=2)+"\n", encoding="utf-8")
    os.replace(tmp, path)


class TelegramError(ValueError):
    pass


class Telegram:
    """Fixed official endpoint. Never expose requests exceptions containing bot URLs."""
    def __init__(self, token, session=None):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
            raise TelegramError("Enter the bot token from BotFather in the masked field")
        self.token = token
        self.session = session or requests.Session()

    def call(self, method, payload=None):
        if method not in {"getMe", "getWebhookInfo", "getUpdates", "sendMessage", "editMessageText"}:
            raise TelegramError("Unsupported phone operation")
        try:
            response = self.session.post(f"https://api.telegram.org/bot{self.token}/{method}",
                json=payload or {}, timeout=(2, 3), allow_redirects=False)
            body = response.json()
        except (requests.RequestException, ValueError):
            raise TelegramError("Telegram connection failed/timed out; check internet. Delivery is unconfirmed.") from None
        if response.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            code = response.status_code
            reason = {401: "Token rejected. Check BotFather.", 403: "Bot blocked or private chat unavailable.",
                      409: "Bot already has another updates reader/webhook. Create a dedicated bot.",
                      429: "Telegram rate limit. No delayed trade alert will be retried."}.get(code, "Telegram rejected the request.")
            raise TelegramError(reason)
        if "result" not in body:
            raise TelegramError("Telegram returned an incomplete response")
        return body["result"]

    def send(self, chat_id, alert):
        payload = {"chat_id": chat_id, "text": alert.title+"\n"+alert.text(),
                   "disable_notification": False, "protect_content": True,
                   "link_preview_options": {"is_disabled": True}}
        if alert.url:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": "Open contract — recheck price", "url": alert.url}]]}
        result = self.call("sendMessage", payload)
        return result["message_id"]

    def expire(self, chat_id, message_id, alert):
        self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id,
            "text": alert.title+"\n"+alert.text(expired=True), "reply_markup": {"inline_keyboard": []},
            "link_preview_options": {"is_disabled": True}})


class PhonePairing:
    def __init__(self, token):
        self.api = Telegram(token)
        self.nonce = secrets.token_urlsafe(12)
        self.created_at = time.time()
        self.offset = 0
        self.username = ""

    def begin(self):
        me = self.api.call("getMe")
        username = me.get("username", "")
        if not me.get("is_bot") or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            raise TelegramError("Telegram did not return a valid bot")
        if self.api.call("getWebhookInfo").get("url"):
            raise TelegramError("This bot has an existing webhook. Create a dedicated BTC15 bot.")
        self.username = username
        return f"https://t.me/{username}?start={self.nonce}"

    def check(self):
        if time.time()-self.created_at > 600:
            raise TelegramError("Pairing expired. Press Connect bot again.")
        updates = self.api.call("getUpdates", {"offset": self.offset, "limit": 100,
                                                "timeout": 0, "allowed_updates": ["message"]})
        for update in updates:
            self.offset = max(self.offset, int(update["update_id"])+1)
            msg = update.get("message", {})
            chat, sender = msg.get("chat", {}), msg.get("from", {})
            if (msg.get("text", "").strip() == "/start "+self.nonce
                    and chat.get("type") == "private" and type(chat.get("id")) is int
                    and chat["id"] > 0 and sender.get("id") == chat["id"] and not sender.get("is_bot")
                    and msg.get("date", 0) >= self.created_at-2):
                return chat["id"]
        return None


def toast_xml(alert):
    attrs = {"duration": "long"}
    if alert.url:
        attrs.update(activationType="protocol", launch=alert.url)
    root = ET.Element("toast", attrs)
    binding = ET.SubElement(ET.SubElement(root, "visual"), "binding", template="ToastGeneric")
    ET.SubElement(binding, "text").text = alert.title
    ET.SubElement(binding, "text").text = (alert.text() if alert.test else
        f"Model {alert.confidence:.1%} · ask observed {alert.ask*100:g}¢ · up to ${alert.budget:g}\n"
        f"Expires {clock_text(alert.expires_at)}. Recheck live price before buying.")
    ET.SubElement(root, "audio", silent="true")
    return ET.tostring(root, encoding="unicode")


def windows_toast(alert):
    """Native WinRT toast, XML data encoded separately from fixed PowerShell code."""
    if os.name != "nt":
        return "App popup only: native Windows banners unavailable on this OS"
    import winreg
    appid = "BTC15.ReviewDesk"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\AppUserModelId\\"+appid) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "BTC15 Review Desk")
        winreg.SetValueEx(key, "ShowInSettings", 0, winreg.REG_DWORD, 1)
    payload = base64.b64encode(json.dumps({"xml": toast_xml(alert), "expiry": alert.expires_at}).encode()).decode()
    script = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$p = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PAYLOAD')) | ConvertFrom-Json
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$expiry = [DateTimeOffset]::FromUnixTimeMilliseconds([long]($p.expiry*1000))
if ([DateTimeOffset]::Now -ge $expiry) { Write-Output 'Expired before banner'; exit 0 }
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($p.xml)
$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
$toast.ExpirationTime = $expiry
$toast.Tag = 'decision'
$toast.Group = 'btc15'
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('BTC15.ReviewDesk')
$notifier.Show($toast)
Write-Output 'Banner submitted to Windows (system notification settings apply)'
""".replace("PAYLOAD", payload)
    encoded = base64.b64encode(script.encode("utf-16le")).decode()
    result = subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                             "-EncodedCommand", encoded], capture_output=True, timeout=5,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        logging.warning("Windows banner error %s: %s", result.returncode,
                        result.stderr.decode(errors="replace")[-2200:])
        raise ValueError("Windows banner unavailable; app popup remains enabled")
    return result.stdout.decode(errors="replace").strip()


class AlertStore:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=1)
        self.db.execute("""CREATE TABLE IF NOT EXISTS alerts (
            ticker TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL, payload TEXT NOT NULL,
            pc TEXT DEFAULT 'not requested', phone TEXT DEFAULT 'not linked', message_id INTEGER)""")
        self.db.commit()

    def claim(self, alert):
        with self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO alerts(ticker,created,expires,payload) VALUES(?,?,?,?)",
                                  (alert.ticker, alert.created_at, alert.expires_at, json.dumps(asdict(alert))))
        return cur.rowcount == 1

    def record(self, alert, channel, status, message_id=None):
        if channel not in ("pc", "phone"):
            raise ValueError("Unknown alert channel")
        with self.db:
            self.db.execute(f"UPDATE alerts SET {channel}=?, message_id=COALESCE(?,message_id) WHERE ticker=?",
                            (status, message_id, alert.ticker))


class AlertService:
    """Bounded queues and separate delivery workers keep forecasts free of network I/O."""
    def __init__(self, root, events, stop, paused):
        self.path = Path(root)/"data/notification_settings.json"
        self.dbpath = Path(root)/"data/notifications.sqlite3"
        self.events, self.stop, self.paused = events, stop, paused
        self.lock = threading.Lock()
        self.latest_key = None
        self.inbox = queue.Queue(maxsize=8)
        self.threads = []
        self.queues = {name: queue.Queue(maxsize=8) for name in ("pc", "phone")}
        try:
            self.settings = load_settings(self.path)
        except (OSError, TypeError, ValueError):
            self.settings = AlertSettings(pc_enabled=False)
            self.status("Alert settings could not be read. Open Alerts and save settings.")

    def status(self, text):
        self.events.put(("alert_status", text))

    def configure(self, settings):
        save_settings(self.path, settings)
        with self.lock:
            self.settings = settings

    def start(self):
        self.threads.append(threading.Thread(target=self._dispatch, daemon=True, name="btc15-alerts"))
        for name in self.queues:
            self.threads.append(threading.Thread(target=self._deliver, args=(name,), daemon=True, name="btc15-alert-"+name))
        for thread in self.threads:
            thread.start()

    def market(self, market):
        with self.lock:
            if self.latest_key and (not market or self.latest_key[0] != market.get("ticker")):
                self.latest_key = None

    def observe(self, decision, market, cfg):
        with self.lock:
            self.latest_key = decision_key(decision, market, cfg)
        if self.stop.is_set() or self.paused.is_set():
            return
        alert = signal_alert(decision, market, cfg, time.time())
        if alert:
            try:
                self.inbox.put_nowait(alert)
            except queue.Full:
                self.status("Alert queue busy; skipped a signal rather than delivering it late.")

    def live(self, alert, *, check_quote=True):
        now = time.time()
        if self.stop.is_set() or now >= alert.expires_at:
            return False
        if alert.test:
            return True
        with self.lock:
            current = self.latest_key
        return (not self.paused.is_set() and current == alert.key
                and (not check_quote or 0 <= now-min(alert.quote_at, alert.quote_as_of) <= alert.max_quote_age))

    def test(self, channel):
        self.queues[channel].put_nowait(test_alert())

    def _dispatch(self):
        store = AlertStore(self.dbpath)
        try:
            while not self.stop.is_set():
                try:
                    alert = self.inbox.get(timeout=.25)
                except queue.Empty:
                    continue
                settings = self.settings
                if not self.live(alert) or not (settings.pc_enabled or settings.phone_enabled and settings.chat_id):
                    continue
                if store.claim(alert):
                    for name in self.queues:
                        enabled = settings.pc_enabled if name == "pc" else settings.phone_enabled and settings.chat_id
                        if enabled:
                            try:
                                self.queues[name].put_nowait(alert)
                            except queue.Full:
                                store.record(alert, name, "skipped: queue busy")
        except Exception:
            self.status("Alert dispatcher stopped; restart the app. See Alerts setup.")
        finally:
            store.db.close()

    def _deliver(self, channel):
        store = AlertStore(self.dbpath)
        expirations = []
        try:
            while not self.stop.is_set():
                # Edits are best effort; expiry is always printed in the original message.
                for item in list(expirations):
                    api, chat, mid, old = item
                    if time.time() >= old.expires_at or not self.live(old, check_quote=False):
                        expirations.remove(item)
                        try:
                            api.expire(chat, mid, old)
                            store.record(old, "phone", "accepted by Telegram; marked expired", mid)
                        except TelegramError:
                            store.record(old, "phone", "accepted by Telegram; expiry edit failed", mid)
                try:
                    alert = self.queues[channel].get(timeout=.25)
                except queue.Empty:
                    continue
                settings = self.settings
                enabled = settings.pc_enabled if channel == "pc" else settings.phone_enabled and settings.chat_id
                if not self.live(alert) or (not enabled and not alert.test):
                    if not alert.test:
                        store.record(alert, channel, "skipped: expired, muted or superseded")
                    continue
                try:
                    mid = None
                    if channel == "pc":
                        self.events.put(("signal_alert", alert))
                        if settings.sound:
                            threading.Thread(target=self._sound, args=(alert,), daemon=True).start()
                        status = windows_toast(alert)
                    else:
                        if not settings.chat_id:
                            raise TelegramError("Phone is not linked. Open Alerts to connect Telegram.")
                        api = Telegram(settings.token())
                        if not self.live(alert):
                            continue
                        mid = api.send(settings.chat_id, alert)
                        status = "accepted by Telegram (phone receipt is not confirmed)"
                        if not alert.test:
                            expirations.append((api, settings.chat_id, mid, alert))
                    self.status(f"{'TEST · ' if alert.test else ''}{channel.upper()}: {status}")
                    if not alert.test:
                        store.record(alert, channel, status, mid)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    if channel == "pc":
                        logging.warning("Windows banner backend: %s", type(exc).__name__)
                    status = ("PC banner unavailable; app popup is active" if channel == "pc" else
                              "Phone delivery unconfirmed. Check bot/token and internet in Alerts; not retried to avoid duplicates.")
                    self.status(status)
                    if not alert.test:
                        store.record(alert, channel, status)
        except Exception:
            self.status(f"{channel.upper()} alerts stopped; restart the app.")
        finally:
            store.db.close()

    def _sound(self, alert):
        if os.name == "nt":
            import winsound
            for _ in range(3):
                if not self.live(alert, check_quote=False) or not self.settings.sound:
                    break
                try:
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                except RuntimeError:
                    break
                if self.stop.wait(.65):
                    break
