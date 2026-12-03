"""Read-only public BTC15 activity for the previously screened Polymarket wallets."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk
import webbrowser

import requests

from .polymarket_wallet_scan import candidate_wallet, classify


REPORT = 'data/reports/polymarket-btc15-wallets-2026-11-30/report.json'


def fetch_wallet(wallet):
    response = requests.get('https://data-api.polymarket.com/v2/trades',
                            params={'user': wallet['wallet'], 'limit': 500}, timeout=8)
    response.raise_for_status()
    body = response.json()
    if not isinstance(body.get('data'), list):
        raise ValueError('Unexpected public trade response')
    trades = []
    for row in body['data']:
        if candidate_wallet(row) != wallet['wallet']:
            raise ValueError('Public response wallet mismatch')
        if classify(row) != 'btc15':
            continue
        at, price, size = (float(row[key]) for key in ('timestamp', 'price', 'size'))
        if at > 1e12:
            at /= 1000
        if not all(math.isfinite(value) for value in (at, price, size)) or not 0<=price<=1 or size<=0:
            continue
        trades.append(dict(row, timestamp=at, price=price, size=size, trader=wallet['name'], wallet=wallet['wallet']))
    oldest = min((float(row['timestamp']) for row in body['data']), default=0)
    if oldest > 1e12:
        oldest /= 1000
    partial = bool(body.get('pagination', {}).get('has_more') and oldest > time.time()-300)
    return trades, partial


def buyer_counts(trades, now):
    buyers = defaultdict(set)
    for row in trades:
        if row['side'].upper() == 'BUY' and 0<=now-row['timestamp']<=300:
            buyers[(row['condition_id'], row['outcome'].lower())].add(row['wallet'])
    return buyers


class WalletTab(tk.Frame):
    def __init__(self, parent, root, stop, *, demo=False):
        super().__init__(parent, bg='#0b131d', padx=16, pady=12)
        self.stop, self.root_path = stop, root
        self.results = queue.Queue(maxsize=1)
        self.visible = []
        self.trades = []
        self.selected = 'All traders'
        self.cache = {}
        try:
            self.wallets = json.loads((root / REPORT).read_text(encoding='utf-8'))['profitable']
        except (OSError, ValueError, KeyError):
            self.wallets = []
        tk.Label(self, text='Profitable Polymarket traders · BTC 15-minute markets', bg='#0b131d', fg='#eff5fc',
                 font=('Segoe UI', 17, 'bold')).pack(anchor='w')
        tk.Label(self, text='Saved profit-screen shortlist · public fills, not live holdings · refresh ~20s · '
                 'double-click a trade to open the trader', bg='#0b131d', fg='#9bb0c7').pack(anchor='w', pady=6)
        self.names = {'All traders': None}
        self.names.update({f"{wallet['name']} ({wallet['wallet'][:8]})":wallet['wallet'] for wallet in self.wallets})
        selector = ttk.Combobox(self, values=list(self.names), state='readonly', width=60)
        selector.set('All traders')
        selector.pack(anchor='w')
        selector.bind('<<ComboboxSelected>>', lambda event: self.choose(selector.get()))
        self.health = tk.Label(self, text='Connecting…' if self.wallets else 'No saved wallet shortlist found',
                               bg='#0b131d', fg='#ffc87a')
        self.health.pack(anchor='w', pady=8)
        columns = ('time','trader','action','outcome','usd','price','buyers','market')
        self.table = ttk.Treeview(self, columns=columns, show='headings')
        for column, title, width in zip(columns, ['Trade time','Trader','Action','Outcome','USDC','Price','Recent buyers','BTC15 market'],
                                        [130,145,65,65,85,65,120,295]):
            self.table.heading(column, text=title)
            self.table.column(column, width=width, anchor='w')
        self.table.tag_configure('buy', foreground='#58e1bb')
        self.table.tag_configure('sell', foreground='#ff7189')
        scrollbar = ttk.Scrollbar(self, orient='vertical', command=self.table.yview)
        scrollbar.pack(side='right', fill='y')
        self.table.configure(yscrollcommand=scrollbar.set)
        self.table.pack(fill='both', expand=True)
        self.table.bind('<Double-1>', self.open_trader)
        tk.Label(self, text='Recent buyers = unique tracked wallets that bought each outcome in that market in the last 5 min. '
                 'A wallet can buy both. These are not forecast probabilities.', bg='#0b131d', fg='#9bb0c7',
                 wraplength=1000, justify='left').pack(anchor='w', pady=6)
        if not demo and self.wallets:
            threading.Thread(target=self.collect, daemon=True, name='polymarket-wallet-display').start()
            self.after(250, self.render)

    def choose(self, name):
        self.selected = name
        self.draw()

    def collect(self):
        def fetch(wallet):
            try:
                return wallet['wallet'], fetch_wallet(wallet), None
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                return wallet['wallet'], None, type(exc).__name__
        while not self.stop.is_set():
            errors = 0
            with ThreadPoolExecutor(max_workers=4) as workers:
                for wallet, result, error in workers.map(fetch, self.wallets):
                    if result is not None:
                        self.cache[wallet] = result
                    errors += bool(error)
            trades = sorted([row for rows, partial in self.cache.values() for row in rows],
                            key=lambda row:row['timestamp'], reverse=True)
            partial = sum(partial for rows, partial in self.cache.values())
            try:
                self.results.put_nowait((trades, errors, partial, time.time()))
            except queue.Full:
                pass
            self.stop.wait(20)

    def draw(self):
        self.table.delete(*self.table.get_children())
        buyers = buyer_counts(self.trades, time.time())
        address = self.names[self.selected]
        self.visible = [row for row in self.trades if address is None or row['wallet']==address][:150]
        for index, row in enumerate(self.visible):
            condition = row['condition_id']
            counts = f"{len(buyers[(condition, 'up')])} UP / {len(buyers[(condition, 'down')])} DOWN"
            self.table.insert('', 'end', iid=str(index), values=(datetime.fromtimestamp(row['timestamp']).strftime('%m/%d %H:%M:%S'),
                              row['trader'], row['side'], row['outcome'], f"{row['size']*row['price']:,.2f}",
                              f"{row['price']*100:.1f}¢", counts, row.get('title',row['slug'])), tags=(row['side'].lower(),))

    def open_trader(self, event=None):
        selected = self.table.selection()
        if selected:
            webbrowser.open('https://polymarket.com/profile/'+self.visible[int(selected[0])]['wallet'])

    def render(self):
        if self.stop.is_set():
            return
        try:
            self.trades, errors, partial, checked = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.health.configure(text=f"Checked {datetime.fromtimestamp(checked):%H:%M:%S} · {len(self.wallets)} tracked wallets · "
                                  f"{errors} unavailable (older fills retained) · {partial} capped recent histories",
                                  fg='#ffc87a' if errors or partial else '#58e1bb')
            self.draw()
        self.after(250, self.render)
