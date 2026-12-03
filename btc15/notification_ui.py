"""Local alert setup; bot tokens stay out of chat, logs, and URLs opened by the UI."""
import base64
from dataclasses import replace
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk
import webbrowser

from .notifications import PhonePairing, TelegramError, _dpapi, clock_text

BG, FG, MUTED, GREEN, AMBER = "#142130", "#eff5fc", "#9bb0c7", "#58e1bb", "#ffc87a"


class AlertsWindow:
    def __init__(self, parent, service):
        self.service = service
        self.window = w = tk.Toplevel(parent)
        w.title("BTC15 — PC & free phone alerts")
        height = min(900, parent.winfo_screenheight()-90)
        w.geometry(f"660x{height}")
        w.minsize(630, min(760, height))
        w.configure(bg=BG, padx=22, pady=18)
        self.results = queue.Queue()
        self.pairing = None
        self.busy = False
        self.pc = tk.BooleanVar(value=service.settings.pc_enabled)
        self.sound = tk.BooleanVar(value=service.settings.sound)
        self.phone = tk.BooleanVar(value=service.settings.phone_enabled)
        self.text("DECISION ALERTS", 18, GREEN, True)
        self.text("First fresh ≥80% signal per market, with RH ask below 90¢.\n"
                  "Uses your current entry settings. No alert for stale or unmatched quotes.", color=MUTED)
        for text, var in (("PC banner + app popup", self.pc), ("Three short PC sounds", self.sound),
                          ("Telegram phone alerts (requires linking below)", self.phone)):
            tk.Checkbutton(w, text=text, variable=var, bg=BG, fg=FG, selectcolor="#24374b",
                           activebackground=BG, activeforeground=FG, font=("Segoe UI", 10)).pack(anchor="w")
        row = tk.Frame(w, bg=BG)
        row.pack(fill="x", pady=(7, 14))
        self.button(row, "Save alert settings", self.save).pack(side="left")
        self.button(row, "Test PC", lambda: service.test("pc")).pack(side="left", padx=8)
        self.button(row, "Test phone", self.test_phone).pack(side="left")
        ttk.Separator(w).pack(fill="x", pady=(0, 10))
        self.text("FREE PHONE SETUP · TELEGRAM", 12, GREEN, True)
        self.text("1. Install Telegram on your phone and allow notifications.\n"
                  "2. Open @BotFather (verified), send /newbot and create a dedicated bot.\n"
                  "3. Paste its token here, then press Connect bot. Keep the token private.", color=MUTED)
        self.token = tk.StringVar()
        self.entry = tk.Entry(w, textvariable=self.token, show="•", bg="#0b131d", fg=FG,
                              insertbackground=FG, relief="flat", font=("Segoe UI", 11), borderwidth=8)
        self.entry.pack(fill="x", pady=(6, 8))
        self.connect = self.button(w, "Connect bot", self.begin)
        self.connect.pack(anchor="w")
        self.pair_text = tk.StringVar(value="After connecting, open your bot on the phone and send its pairing command.")
        tk.Label(w, textvariable=self.pair_text, bg=BG, fg=FG, justify="left", anchor="w",
                 wraplength=580, font=("Segoe UI", 10)).pack(fill="x", pady=(10, 4))
        self.command = tk.StringVar()
        tk.Entry(w, textvariable=self.command, state="readonly", readonlybackground="#0b131d", fg=FG,
                 relief="flat", font=("Consolas", 11)).pack(fill="x", ipady=6)
        row = tk.Frame(w, bg=BG)
        row.pack(fill="x", pady=8)
        self.button(row, "Copy command", self.copy_command).pack(side="left")
        self.button(row, "Open bot", self.open_bot).pack(side="left", padx=8)
        self.link_button = self.button(row, "Link & test phone", self.link)
        self.link_button.pack(side="left")
        self.linked = tk.StringVar()
        tk.Label(w, textvariable=self.linked, bg=BG, fg=GREEN, anchor="w", font=("Segoe UI", 10)).pack(fill="x")
        self.button(w, "Unlink phone", self.unlink).pack(anchor="w", pady=(6, 4))
        self.status = tk.StringVar(value="Ready. Phone is not linked yet." if not service.settings.chat_id else "Ready.")
        tk.Label(w, textvariable=self.status, bg=BG, fg=AMBER, wraplength=580, justify="left",
                 anchor="w", font=("Segoe UI", 10)).pack(fill="x", pady=8)
        self.text("Keep this app running and the PC awake. Phone delivery needs internet and\n"
                  "Telegram notifications enabled. Alerts expire quickly; recheck the live price.\n"
                  "The bot token is encrypted for your Windows user. No brokerage login needed.", 9, MUTED)
        self.refresh_link()
        w.after(150, self.pump)

    def text(self, text, size=10, color=FG, bold=False):
        tk.Label(self.window, text=text, bg=BG, fg=color, justify="left", anchor="w", wraplength=588,
                 font=("Segoe UI", size, "bold" if bold else "normal")).pack(fill="x", pady=(0, 7))

    def button(self, parent, text, command):
        return tk.Button(parent, text=text, command=command, bg="#24374b", fg=FG, relief="flat",
                         activebackground=GREEN, padx=12, pady=7, font=("Segoe UI", 10), cursor="hand2")

    def save(self):
        if self.busy:
            return
        settings = self.service.settings
        if self.phone.get() and not settings.chat_id:
            self.status.set("Link your private Telegram chat before enabling phone alerts.")
            return
        try:
            self.service.configure(replace(settings, pc_enabled=self.pc.get(), sound=self.sound.get(),
                                           phone_enabled=self.phone.get()))
            self.status.set("Alert settings saved. Tests are clearly labelled and do not place orders.")
        except OSError:
            self.status.set("Could not save alert settings. Check access to the data folder.")

    def task(self, fn, done):
        if self.busy:
            return
        self.busy = True
        self.connect.configure(state="disabled")
        self.link_button.configure(state="disabled")
        self.status.set("Connecting to Telegram…")

        def run():
            try:
                self.results.put((True, fn(), done))
            except TelegramError as exc:
                self.results.put((False, str(exc), done))
            except Exception:
                self.results.put((False, "Could not complete phone setup. Check token, internet and local file access.", done))
        threading.Thread(target=run, daemon=True, name="btc15-phone-setup").start()

    def begin(self):
        token = self.token.get().strip()
        def run():
            pairing = PhonePairing(token)
            url = pairing.begin()
            return pairing, url
        def done(value):
            self.pairing, self.pair_url = value
            self.token.set("")
            self.command.set("/start "+self.pairing.nonce)
            self.pair_text.set(f"4. On your phone, open @{self.pairing.username} and send this exact command.\n"
                               "5. Return here and press Link & test phone (within 10 minutes).")
            self.status.set("Bot verified. Waiting for your private pairing message.")
        self.task(run, done)

    def copy_command(self):
        if self.command.get():
            self.window.clipboard_clear()
            self.window.clipboard_append(self.command.get())

    def open_bot(self):
        if self.pairing:
            webbrowser.open(self.pair_url)

    def link(self):
        pairing = self.pairing
        if not pairing:
            self.status.set("Connect your dedicated bot first.")
            return
        def run():
            chat = pairing.check()
            if not chat:
                return False
            encrypted = base64.b64encode(_dpapi(pairing.api.token.encode())).decode()
            self.service.configure(replace(self.service.settings, token_encrypted=encrypted,
                chat_id=chat, bot_username=pairing.username, phone_enabled=True))
            return True
        def done(linked):
            if not linked:
                self.status.set("No matching private message yet. Send the command to your bot, then try again.")
                return
            self.phone.set(True)
            self.refresh_link()
            self.service.test("phone")
            self.status.set("Private phone chat linked. Sending one TEST message; check Telegram on your phone.")
            self.pairing = None
            self.command.set("")
        self.task(run, done)

    def refresh_link(self):
        settings = self.service.settings
        self.linked.set(f"Linked privately to @{settings.bot_username}" if settings.chat_id else "Phone not linked")

    def unlink(self):
        if self.busy:
            return
        try:
            self.service.configure(replace(self.service.settings, phone_enabled=False,
                token_encrypted="", chat_id=0, bot_username=""))
            self.phone.set(False)
            self.refresh_link()
            self.status.set("Phone unlinked; saved token removed.")
        except OSError:
            self.status.set("Could not save the unlink. Check access to the data folder.")

    def test_phone(self):
        if not self.service.settings.chat_id:
            self.status.set("Link your private Telegram chat first.")
        else:
            self.service.test("phone")

    def pump(self):
        if not self.window.winfo_exists():
            return
        try:
            while True:
                success, value, done = self.results.get_nowait()
                self.busy = False
                self.connect.configure(state="normal")
                self.link_button.configure(state="normal")
                if success:
                    done(value)
                else:
                    self.status.set(value)
        except queue.Empty:
            pass
        self.window.after(150, self.pump)


def show_signal_popup(parent, service, alert):
    if not service.live(alert, check_quote=False):
        return
    w = tk.Toplevel(parent)
    w.title(alert.title)
    w.configure(bg=BG, padx=20, pady=16)
    w.geometry(f"480x390+{max(0, parent.winfo_screenwidth()-510)}+{max(0, parent.winfo_screenheight()-470)}")
    w.attributes("-topmost", True)
    title = tk.Label(w, text=alert.title, bg=BG, fg=GREEN, font=("Segoe UI", 18, "bold"))
    title.pack(anchor="w")
    tk.Label(w, text=alert.text(), bg=BG, fg=FG, justify="left", anchor="w", wraplength=440,
             font=("Segoe UI", 10)).pack(fill="x", pady=12)
    row = tk.Frame(w, bg=BG)
    row.pack(fill="x")
    def open_contract():
        if service.live(alert, check_quote=False) and alert.url:
            webbrowser.open(alert.url)
    button = tk.Button(row, text="Open contract · recheck price", command=open_contract,
                       bg=GREEN, fg=BG, padx=10, pady=8, relief="flat", state="normal" if alert.url else "disabled")
    button.pack(side="left")
    tk.Button(row, text="Dismiss", command=w.destroy, padx=12, pady=8).pack(side="right")
    def expire():
        if not w.winfo_exists():
            return
        if not service.live(alert, check_quote=False):
            title.configure(text="EXPIRED — DO NOT ACT", fg=AMBER)
            button.configure(state="disabled")
            w.attributes("-topmost", False)
            w.after(8000, w.destroy)
        else:
            w.after(250, expire)
    expire()
