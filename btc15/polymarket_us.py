"""Public GET-only Polymarket US adapter for the temporary paper-trading lane."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

import requests

from .data import PublicReply, iso, timestamp

BASE = "https://gateway.polymarket.us"
PREFIX = "PMUS:"
SOURCE = "Polymarket US public book"
ROOT = Path(__file__).resolve().parents[1]
SCHEDULE = ROOT / "data/temporary_provider.json"


def temporary_schedule(path, now):
    if path is None or not Path(path).exists():
        return None
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    start, end = timestamp(raw["starts_at"]), timestamp(raw["ends_at"])
    if raw.get("provider") != "polymarket_us" or not 0 < end-start <= 8*3600:
        raise ValueError("Invalid temporary provider schedule")
    return {**raw, "deadline": end} if start <= now < end else None


def validated_window(raw):
    terms = raw.get("assetPriceTerms") or {}
    slug = raw.get("slug", "")
    if (not re.fullmatch(r"[a-zA-Z0-9-]+", slug) or terms.get("marketType") != "ASSET_PRICE_MARKET_TYPE_UP_DOWN"
            or terms.get("horizon") != "15m" or (terms.get("asset") or {}).get("symbol") != "btc"
            or terms.get("indexSymbol") != "BRTI"):
        raise ValueError("Not a verified Polymarket US BTC 15-minute BRTI contract")
    rules = raw.get("description", "")
    if not all(s in rules for s in ("CF Benchmarks", "60 BRTI prices", "simple average", "greater than or equal")):
        raise ValueError("Polymarket settlement rules changed; inspect before using the model")
    start, end = timestamp(terms["windowStart"]), timestamp(terms["windowEnd"])
    target = terms.get("priceToBeat") or {}
    strike = float(target.get("value", 0))
    if (end-start != 900 or start % 900 or target.get("currency") != "USD"
            or not math.isfinite(strike) or strike <= 0):
        raise ValueError("Polymarket window or published opening target is unavailable")
    return start, end, strike


def normalized_market(raw):
    start, end, strike = validated_window(raw)
    return {"provider": "polymarket_us", "ticker": PREFIX+raw["slug"],
            "open_time": iso(start), "close_time": iso(end), "floor_strike": strike,
            "strike_type": "greater_or_equal", "rules_primary": raw["description"],
            "status": "closed" if raw.get("closed") else "active" if raw.get("active") else "inactive",
            "result": "", "is_provisional": True, "raw_market": raw}


class PolymarketUS:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "btc15-public-paper-research/0.1"
        self.cache = {}

    def get(self, path, params=None):
        if not (path == "/v1/markets" or re.fullmatch(r"/v1/market/slug/[a-zA-Z0-9-]+", path)
                or re.fullmatch(r"/v1/markets/[a-zA-Z0-9-]+/(book|settlement)", path)):
            raise ValueError("Only allowlisted public market-data GET routes are supported")
        if path.endswith("/book"):
            params = {**(params or {}), "_btc15_snapshot": time.time_ns()}
        with self.session.get(BASE+path, params=params, headers={"Cache-Control": "no-cache"}, timeout=5, allow_redirects=False) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Unexpected public market-data response")
            data, received = response.json(), time.time()
            date = parsedate_to_datetime(response.headers["Date"]).timestamp()
            age = float(response.headers.get("Age", 0))
            if not math.isfinite(age) or age < 0:
                raise ValueError("Invalid public snapshot cache age")
            self.session.cookies.clear()
            return PublicReply(data, received, min(date, received-age))

    def open_markets(self, now):
        rows, offset, result = [], 0, []
        while True:
            reply = self.get("/v1/markets", {"limit": 500, "offset": offset, "categories": "crypto",
                "active": "true", "closed": "false", "endDateMin": iso(now-3600), "endDateMax": iso(now+3600)})
            page = reply.payload["markets"]
            rows.extend(page)
            if len(page) < 500:
                break
            offset += 500
            if offset > 5000:
                raise ValueError("Too many crypto markets; refine provider discovery")
        for raw in rows:
            try:
                start, end, _ = validated_window(raw)
                if start <= now < end and raw.get("active") is True and not raw.get("closed"):
                    market = normalized_market(raw)
                    self.cache[market["ticker"]] = raw
                    result.append(market)
            except (ValueError, KeyError, TypeError):
                continue
        if len(result) > 1:
            raise ValueError("Multiple matching BTC 15-minute markets; do not guess")
        return result

    def market(self, ticker):
        slug = self.slug(ticker)
        raw = self.get("/v1/market/slug/"+slug).payload["market"]
        market = normalized_market(raw)
        if market["ticker"] != ticker:
            raise ValueError("Polymarket contract identity mismatch")
        self.cache[ticker] = raw
        terms = raw["assetPriceTerms"]
        if raw.get("closed") is True and terms.get("settlementPrice") is not None and time.time() >= timestamp(market["close_time"]):
            settlement = self.get("/v1/markets/"+slug+"/settlement").payload
            value = settlement.get("settlement")
            terminal = terms["settlementPrice"]
            expected = int(float(terminal["value"]) >= market["floor_strike"])
            if (settlement.get("slug") != slug or terminal.get("currency") != "USD"
                    or value is None or float(value) not in (0., 1.) or float(value) != expected):
                raise ValueError("Final Polymarket payout and official index settlement disagree")
            market.update(status="settled", result="yes" if expected else "no", is_provisional=False,
                          official_settlement=settlement)
        return market

    @staticmethod
    def slug(ticker):
        if not isinstance(ticker, str) or not ticker.startswith(PREFIX) or not re.fullmatch(r"[a-zA-Z0-9-]+", ticker[len(PREFIX):]):
            raise ValueError("Invalid Polymarket US contract identifier")
        return quote(ticker[len(PREFIX):], safe="")

    def book(self, ticker):
        slug = self.slug(ticker)
        if ticker not in self.cache:
            self.market(ticker)
        raw = self.cache[ticker]
        start, end, strike = validated_window(raw)
        reply = self.get("/v1/markets/"+slug+"/book")
        book = reply.payload["marketData"]
        if book.get("marketSlug") != slug or book.get("state") != "MARKET_STATE_OPEN" or not start <= reply.received_at < end:
            raise ValueError("Polymarket book is not open for this exact window")
        def levels(name):
            result = []
            for row in book[name]:
                px, qty = float(row["px"]["value"]), float(row["qty"])
                if (row["px"].get("currency") != "USD" or not all(map(math.isfinite, (px, qty)))
                        or not 0 < px < 1 or qty < 0):
                    raise ValueError("Invalid Polymarket book level")
                if qty:
                    result.append((px, qty))
            if not result:
                raise ValueError("No two-sided Polymarket liquidity")
            return result
        bids, offers = levels("bids"), levels("offers")
        yb, ybs = max(bids)
        ya, yas = min(offers)
        if yb > ya:
            raise ValueError("Crossed Polymarket book")
        coefficient = float(raw["feeCoefficient"])
        if not math.isfinite(coefficient) or not 0 <= coefficient < 1:
            raise ValueError("Invalid market fee coefficient")
        provenance = {"source": SOURCE, "ticker": ticker, "quote_at": reply.server_time,
            "received_at": reply.received_at, "book_last_changed_at": book.get("transactTime"),
            "fee_coefficient": coefficient, "fee_method": "coefficient * price * (1-price); rebates excluded",
            "liquidity_assumption": "Whole contracts at displayed best level only; hypothetical fills"}
        return PublicReply({"orderbook_fp": {"yes_dollars": [[str(p), str(q)] for p,q in bids],
            "no_dollars": [[str(1-p), str(q)] for p,q in offers]}, "quote_provenance": provenance}, reply.received_at, reply.server_time)

    def quote(self, market, cfg):
        from .paper import parse_book
        ticker = market["ticker"]
        self.cache[ticker] = market["raw_market"]
        reply = self.book(ticker)
        book = parse_book(reply)
        coefficient = reply.payload["quote_provenance"]["fee_coefficient"]
        q = {"ticker": ticker, "quote_at": reply.server_time, "received_at": reply.received_at,
             "yes_bid": book.yes_bid, "yes_ask": book.yes_ask, "no_bid": book.no_bid, "no_ask": book.no_ask,
             "source": SOURCE, "url": "https://polymarket.us/live/crypto",
             "yes_fee_per_contract": coefficient*book.yes_ask*(1-book.yes_ask),
             "no_fee_per_contract": coefficient*book.no_ask*(1-book.no_ask), "slippage": cfg.slippage_per_contract}
        q["fee"] = max(q["yes_fee_per_contract"], q["no_fee_per_contract"])
        path = self.root/"data/polymarket_us.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=2)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS quotes(ticker,quote_at,received_at,yes_bid,yes_ask,no_bid,no_ask,fee,slippage,PRIMARY KEY(ticker,quote_at))")
                db.execute("INSERT OR IGNORE INTO quotes VALUES (?,?,?,?,?,?,?,?,?)", tuple(q[k] for k in
                    ("ticker","quote_at","received_at","yes_bid","yes_ask","no_bid","no_ask","fee","slippage")))
        finally:
            db.close()
        return q
