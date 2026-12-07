"""Public cross-venue prices, first-seen headlines, BEA calendar, optional IEX bars."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from html import unescape
from html.parser import HTMLParser
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests

from .brti import local_credentials
from .data import Candle, iso
from .microstructure import seconds
from .research_store import ResearchStore

EQUITIES = ("QQQ", "SPY", "NVDA", "AMD", "COIN", "MSTR", "TLT", "UUP")
TOPICS = {"macro": ("inflation", "interest rate", "federal reserve", "payroll", "gdp", "pce", " cpi"),
          "regulation": (" sec ", "regulat", "lawsuit", "legislation"),
          "security": ("hack", "exploit", "breach", "outage"),
          "etf": (" etf", "exchange-traded"),
          "corporate": ("treasury", "strategy", "coinbase", "nvidia", "earnings"),
          "liquidation": ("liquidat", "leverage", "funding rate")}
NEWS = {"news_fed": "https://www.federalreserve.gov/feeds/press_monetary.xml",
        "news_coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss"}
BEA = "https://www.bea.gov/news/schedule"


def parse_headlines(xml):
    records = []
    for item in ET.fromstring(xml).findall(".//item"):
        title, url, published = item.findtext("title"), item.findtext("link"), item.findtext("pubDate")
        if not title or not url or not published or not url.startswith("https://"):
            continue
        at = parsedate_to_datetime(published)
        if at.tzinfo is None:
            continue
        title = " ".join(unescape(title).split())[:500]
        records.append({"at": at.timestamp(), "title": title, "url": url,
                        "topics": [topic for topic, words in TOPICS.items() if any(w in " " + title.lower() + " " for w in words)]})
    return records


class ScheduleTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell, self.capture = [], [], [], False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag == "td":
            self.cell, self.capture = [], True

    def handle_data(self, data):
        if self.capture:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "td":
            self.row.append(" ".join(" ".join(self.cell).split()))
            self.capture = False
        elif tag == "tr" and len(self.row) >= 3:
            self.rows.append(self.row)


def parse_bea_schedule(document):
    year = re.search(r">\s*Year\s+(20\d{2})\s*<", document)
    if not year:
        raise ValueError("BEA calendar year is missing")
    parser = ScheduleTable()
    parser.feed(document)
    result = []
    for row in parser.rows:
        try:
            at = datetime.strptime(f"{row[0]} {year[1]}", "%B %d %I:%M %p %Y").replace(tzinfo=ZoneInfo("America/New_York"))
        except ValueError:
            continue
        # National data releases only; county/state reports are recorded but
        # identified by title so future training can distinguish their effect.
        result.append((at.timestamp(), row[2]))
    if not result:
        raise ValueError("No recognizable BEA release rows")
    return result


class ExternalRecorder(threading.Thread):
    def __init__(self, root, path, stop):
        super().__init__(daemon=True, name="btc15-external-context")
        self.root, self.path, self.stop = root, path, stop

    def run(self):
        store, session = ResearchStore(self.path), requests.Session()
        session.headers.update({"User-Agent": "BTC15-local-research/0.4"})
        now0 = time.time()
        next_news = next_calendar = next_stocks = 0.
        next_prune = now0 + 300.

        def get(url, **kwargs):
            response = session.get(url, timeout=5, allow_redirects=False, **kwargs)
            response.raise_for_status()
            if response.status_code != 200 or len(response.content) > 3 * 1024 * 1024:
                raise ValueError("Unexpected public feed response")
            session.cookies.clear()
            return response

        def attempt(source, operation):
            try:
                detail = operation()
                store.try_status(source, time.time(), "collecting", detail)
            except Exception as exc:
                store.try_status(source, time.time(), "unavailable", type(exc).__name__ + ": data unavailable; retrying")

        def quote(source, url, parser):
            response = get(url)
            now = time.time()
            at, value = parser(response, now)
            if not math.isfinite(at + value["mid"]) or value["mid"] <= 0 or now - at > 10:
                raise ValueError("Public venue snapshot is old or invalid")
            with store.db:
                store.sample(source, int(now), at, now, value)
            return "Public snapshot, timestamp and observation time saved"

        def stamp(response, now):
            date = parsedate_to_datetime(response.headers["Date"]).timestamp()
            age = float(response.headers.get("Age", 0))
            if not math.isfinite(age) or age < 0:
                raise ValueError("Invalid cache age")
            return min(date, now - age)

        def kraken(response, now):
            body = response.json()
            if body.get("error"):
                raise ValueError("Kraken market-data error")
            book = next(iter(body["result"].values()))
            bid, ask = float(book["bids"][0][0]), float(book["asks"][0][0])
            if not 0 < bid < ask:
                raise ValueError("Crossed Kraken book")
            buy = sum(float(p) * float(q) for p, q, _ in book["bids"])
            sell = sum(float(p) * float(q) for p, q, _ in book["asks"])
            return stamp(response, now), {"mid": (bid + ask) / 2, "spread_bps": (ask - bid) / ((bid + ask) / 2) * 10000,
                                         "book_imbalance_10": (buy - sell) / (buy + sell)}

        def bitstamp(response, now):
            raw = response.json()
            bid, ask = float(raw["bid"]), float(raw["ask"])
            if not 0 < bid <= ask:
                raise ValueError("Crossed Bitstamp quote")
            return min(float(raw["timestamp"]), stamp(response, now)), {"mid": (bid + ask) / 2}

        def bitfinex(response, now):
            raw = response.json()
            bid, ask = float(raw[0]), float(raw[2])
            if not 0 < bid < ask:
                raise ValueError("Crossed Bitfinex quote")
            return stamp(response, now), {"mid": (bid + ask) / 2}

        def news(source, url):
            now, count = time.time(), 0
            for record in parse_headlines(get(url).content):
                if record["at"] > now:
                    continue
                key = hashlib.sha256((record["url"] + record["title"]).encode()).hexdigest()
                with store.db:
                    store.sample(source, key, record["at"], now, record)
                count += 1
            return f"{count} headlines checked; first-seen times preserved, no direction inferred from keywords"

        def calendar():
            now = time.time()
            rows = parse_bea_schedule(get(BEA).text)
            with store.db:
                for at, title in rows:
                    key = hashlib.sha256((BEA + title).encode()).hexdigest()
                    old = store.db.execute("SELECT starts_at FROM calendar_events WHERE event_id=? ORDER BY known_at DESC LIMIT 1", (key,)).fetchone()
                    if old is None or old[0] != at:
                        store.db.execute("INSERT INTO calendar_events VALUES (?,?,?,?,?)", (key, now, at, title, BEA))
            return f"{len(rows)} official BEA GDP/PCE and other releases; calendar coverage is partial"

        def equities():
            credentials = local_credentials(self.root)
            key = os.environ.get("APCA_API_KEY_ID") or credentials.get("alpaca_api_key_id")
            secret = os.environ.get("APCA_API_SECRET_KEY") or credentials.get("alpaca_api_secret_key")
            if not key or not secret:
                store.try_status("equities", time.time(), "not_configured", "Optional IEX stock feed needs local Alpaca data credentials; see FEED_SETUP.md")
                return
            cutoff = int(time.time()) // 60 * 60
            response = get("https://data.alpaca.markets/v2/stocks/bars", params={"symbols": ",".join(EQUITIES),
                "timeframe": "1Min", "start": iso(cutoff - 2 * 3600), "end": iso(cutoff - 1),
                "feed": "iex", "adjustment": "raw", "limit": 10000, "sort": "asc"},
                headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
            now = time.time()
            body, count, fresh = response.json(), 0, 0
            if body.get("next_page_token"):
                raise ValueError("Equity response unexpectedly truncated")
            with store.db:
                for symbol, bars in (body["bars"] or {}).items():
                    if symbol not in EQUITIES:
                        raise ValueError("Unexpected equity symbol")
                    for bar in bars:
                        at = seconds(bar["t"])
                        candle = Candle(int(at), float(bar["o"]), float(bar["h"]), float(bar["l"]), float(bar["c"]), float(bar["v"]))
                        candle.validate()
                        if at + 60 > cutoff:
                            continue
                        store.sample("equity_" + symbol, int(at), at + 60, now, {"close": candle.close, "volume": candle.volume, "feed": "IEX"})
                        count += 1
                        fresh += at + 60 >= now - 120
            store.try_status("equities", now, "collecting" if fresh else "no_recent_bars", f"{fresh} fresh completed IEX bars ({count} cached); old/closed-session bars are excluded")

        try:
            while not self.stop.is_set():
                began = time.time()
                for source, url, parser in (
                    ("kraken_quote", "https://api.kraken.com/0/public/Depth?pair=XBTUSD&count=10", kraken),
                    ("bitstamp_quote", "https://www.bitstamp.net/api/v2/ticker/btcusd/", bitstamp),
                    ("bitfinex_quote", "https://api-pub.bitfinex.com/v2/ticker/tBTCUSD", bitfinex)):
                    attempt(source, lambda s=source, u=url, p=parser: quote(s, u, p))
                if began >= next_news:
                    for source, url in NEWS.items():
                        attempt(source, lambda s=source, u=url: news(s, u))
                    next_news = began + 120
                if began >= next_calendar:
                    attempt("calendar_bea", calendar)
                    next_calendar = began + 3600
                if began >= next_stocks:
                    try:
                        equities()
                    except Exception:
                        store.try_status("equities", time.time(), "unavailable", "Verify IEX credentials, entitlement, and connection")
                    next_stocks = began + 60
                if began >= next_prune:
                    try:
                        store.prune(began)
                    except Exception:
                        pass
                    next_prune = began + 3600
                self.stop.wait(max(.1, 5 - (time.time() - began)))
        finally:
            session.close()
            store.close()
