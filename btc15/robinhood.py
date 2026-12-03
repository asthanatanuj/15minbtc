"""Read public Robinhood prediction pages. No login, cookies, or order API."""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING
from html.parser import HTMLParser
from urllib.parse import urlsplit

import requests

from .data import market_window, timestamp

HUB = "https://robinhood.com/us/en/prediction-markets/crypto/"
EVENT_PATH = "/us/en/prediction-markets/crypto/events/"
QUOTE_URL = "https://api.robinhood.com/marketdata/event/contract/quotes/v1/"


def event_url(event_id: str) -> str:
    return "https://robinhood.com" + EVENT_PATH + str(uuid.UUID(event_id)) + "/"


def validate_event_url(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "robinhood.com" or parsed.port
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not parsed.path.startswith(EVENT_PATH)):
        raise ValueError("Expected a public Robinhood crypto event URL")
    if not re.fullmatch(r"[a-zA-Z0-9-]+/", parsed.path[len(EVENT_PATH):]):
        raise ValueError("Invalid Robinhood event path")
    return url


class NextData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.collect = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            if self.parts:
                raise ValueError("Multiple Robinhood page-data records")
            self.collect = True

    def handle_data(self, data):
        if self.collect:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.collect = False


def page_data(html: str) -> dict:
    parser = NextData()
    parser.feed(html)
    if not parser.parts:
        raise ValueError("Robinhood page data unavailable; sign-in or page format may have changed")
    raw = json.loads("".join(parser.parts))
    props = raw.get("props", {}).get("pageProps")
    if not isinstance(props, dict):
        raise ValueError("Unrecognized Robinhood page schema")
    return props


@dataclass(frozen=True)
class RobinhoodContract:
    event_id: str
    contract_id: str
    symbol: str
    title: str
    target: float
    start: int
    close: int
    url: str
    yes_bid: float | None
    yes_ask: float | None
    no_bid: float | None
    no_ask: float | None
    quote_at: float
    ticks: tuple[tuple[str, str, str], ...]
    source: str = "Robinhood public event page"

    def quote(self, side: str) -> tuple[float, float]:
        if side not in ("yes", "no"):
            raise ValueError("Unknown outcome side")
        bid, ask = ((self.yes_bid, self.yes_ask) if side == "yes" else (self.no_bid, self.no_ask))
        if bid is None or ask is None or not 0 < bid <= ask < 1:
            raise ValueError("Robinhood has no usable two-sided quote for this outcome")
        return bid, ask

    def round_price_up(self, value: float) -> float:
        value = Decimal(str(value))
        for start, end, step in self.ticks:
            low, high, increment = Decimal(start), Decimal(end), Decimal(step)
            if low <= value < high:
                rounded = low + ((value - low) / increment).to_integral_value(rounding=ROUND_CEILING) * increment
                if rounded <= high:
                    return float(rounded)
        raise ValueError("Price cannot be represented on Robinhood's published tick grid")


def parse_contract(props: dict, reference: dict, url: str) -> RobinhoodContract:
    start, close, strike = market_window(reference)
    event = props.get("event", {})
    if event.get("state") != "ARSENAL_EVENT_STATE_ACTIVE":
        raise ValueError("Robinhood event is not active")
    contracts = event.get("eventContracts", {})
    matches = [c for c in contracts.values() if c.get("symbol") == reference["ticker"]]
    if len(matches) != 1:
        raise ValueError("Robinhood event does not contain exactly the expected exchange contract")
    contract = matches[0]
    eid, cid = str(uuid.UUID(event["id"])), str(uuid.UUID(contract["id"]))
    if contract.get("eventId") != eid:
        raise ValueError("Robinhood event and contract IDs disagree")
    if contract.get("exchange") != "EXCHANGE_SOURCE_KALSHI" or contract.get("multiplier") != "1":
        raise ValueError("Robinhood listing uses a different exchange or payout")
    if contract.get("tradability") != "EVENT_CONTRACT_TRADABILITY_TRADABLE":
        raise ValueError("Robinhood contract is not tradable")
    if Decimal(str(contract.get("floorStrikeValue"))) != Decimal(str(strike)):
        raise ValueError("Robinhood and the model have different target prices")
    if timestamp(contract["openDate"]) != start:
        raise ValueError("Robinhood window start differs from the model")
    # expectedExpirationTime is often close+5 minutes; expirationDate may be
    # a week later. The explicit Contract resolves timeline is authoritative.
    entries = event.get("timeline", {}).get("entries", [])
    ends = [timestamp(e["timestamp"]) for e in entries if e.get("title", "").lower() == "contract resolves"]
    if ends != [close]:
        raise ValueError("Robinhood settlement time differs from the model")
    rules = event.get("longDescription", "")
    if not all(term in rules for term in ("CF Benchmarks", "BRTI", "sixty seconds", "at least")):
        raise ValueError("Robinhood settlement rules are not recognized")
    raw = props.get("quotes", {}).get(cid, {})
    if raw.get("instrument_id") != cid or raw.get("symbol") != reference["ticker"]:
        raise ValueError("Robinhood quote is for a different contract")
    dates = [timestamp(raw[k]) for k in ("updated_at", "ask_venue_timestamp", "bid_venue_timestamp")
             if raw.get(k)]
    if len(dates) != 3:
        raise ValueError("Robinhood quote has incomplete timestamps")

    def price(name):
        value = raw.get(name)
        if value is None:
            return None
        value = float(value)
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("Invalid Robinhood quote price")
        return value

    ticks = tuple((r["start"], r["end"], r["step"]) for r in contract.get("tickPriceRanges", []))
    if not ticks:
        raise ValueError("Robinhood price increments are missing")
    previous = Decimal("0")
    for lo, hi, step in ticks:
        lo, hi, step = Decimal(lo), Decimal(hi), Decimal(step)
        if not all(x.is_finite() for x in (lo, hi, step)) or lo != previous or not lo < hi <= 1 or step <= 0:
            raise ValueError("Invalid Robinhood tick grid")
        previous = hi
    if previous != 1:
        raise ValueError("Incomplete Robinhood tick grid")
    return RobinhoodContract(eid, cid, reference["ticker"], event.get("name", "BTC 15 min"),
                             strike, start, close, validate_event_url(url),
                             price("yes_bid_price"), price("yes_ask_price"),
                             price("no_bid_price"), price("no_ask_price"), min(dates), ticks)


class RobinhoodReader:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "BTC15-local-review/0.2", "Cache-Control": "no-cache"})
        self.urls: dict[str, str] = {}
        self.last_discovery = 0.0
        self.contracts: dict[str, RobinhoodContract] = {}

    def get_page(self, url: str) -> tuple[dict, str]:
        if url != HUB:
            validate_event_url(url)
        # The public category is CDN-cached. A bounded refresh query obtains a
        # current discovery page; the verified event URL itself stays canonical.
        params = {"btc15_refresh": int(time.time()) // 20} if url == HUB else None
        with self.session.get(url, params=params, timeout=5, stream=True) as response:
            response.raise_for_status()
            if urlsplit(response.url).hostname != "robinhood.com":
                raise ValueError("Robinhood redirected outside the public site")
            chunks, count = [], 0
            for chunk in response.iter_content(65536):
                count += len(chunk)
                if count > 16 * 1024 * 1024:
                    raise ValueError("Robinhood page exceeds the expected size")
                chunks.append(chunk)
            # Public reads only: never keep cookies or accept credentials.
            self.session.cookies.clear()
            return page_data(b"".join(chunks).decode("utf-8")), response.url

    def warm(self, reference: dict) -> None:
        if reference["ticker"] in self.urls:
            return
        now = time.time()
        if now - self.last_discovery < 20:
            return
        self.last_discovery = now
        props, _ = self.get_page(HUB)
        _, end, _ = market_window(reference)
        candidates = set()
        published_urls = {}
        for event in props.get("events", []):
            contracts = event.get("eventContracts", {})
            if any(c.get("symbol") == reference["ticker"] for c in contracts.values()):
                candidates.add(event["id"])
                slugs = event.get("urlSlugs", [])
                if isinstance(slugs, list):
                    for slug in slugs:
                        if isinstance(slug, str) and re.fullmatch(r"[a-z0-9-]+", slug):
                            published_urls[event["id"]] = validate_event_url("https://robinhood.com" + EVENT_PATH + slug + "/")
                            break
        for eid, state in props.get("eventStates", {}).items():
            if ("BTC 15 min" in state.get("subtitle", "") and state.get("expirationTime")
                    and timestamp(state["expirationTime"]) == end):
                candidates.add(eid)
        if len(candidates) != 1:
            # Public category pages can lag a new quarter-hour contract. The
            # observed canonical slug is only a discovery hint: verify the full
            # symbol, target, times, rules and IDs before accepting any result.
            targets = {f"{float(reference['floor_strike']):,.2f}", format(Decimal(str(reference['floor_strike'])).normalize(), ",f")}
            close_date = datetime.fromtimestamp(end, timezone.utc)
            for target, date in ((target, date) for target in targets for date in (close_date, close_date - timedelta(days=1))):
                target = target.replace(",", "-").replace(".", "")
                suffix = date.strftime("%b-%d-%Y").lower().replace("-0", "-")
                url = "https://robinhood.com" + EVENT_PATH + f"btc-15-min-{target}-target-{suffix}/"
                try:
                    data, final_url = self.get_page(url)
                    contract = parse_contract(data, reference, final_url)
                    self.urls[reference["ticker"]] = final_url
                    self.contracts[reference["ticker"]] = contract
                    return
                except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError):
                    continue
            raise ValueError("Current Robinhood BTC contract is not published unambiguously yet")
        eid = candidates.pop()
        self.urls[reference["ticker"]] = published_urls.get(eid) or event_url(eid)

    def live_quote(self, contract: RobinhoodContract) -> RobinhoodContract:
        # This unauthenticated GET is the public event site's own quote poller
        # (observed in its public JS), separate from cached page HTML. No
        # credentials, cookies, account or order endpoints are used.
        with self.session.get(QUOTE_URL, params={"ids": contract.contract_id}, timeout=5) as response:
            response.raise_for_status()
            if urlsplit(response.url).hostname != "api.robinhood.com":
                raise ValueError("Quote response redirected outside the public data host")
            payload = response.json()
        self.session.cookies.clear()
        entries = [row.get("data") for row in payload.get("data", []) if row.get("status") == "SUCCESS"]
        if payload.get("status") != "SUCCESS" or len(entries) != 1 or not isinstance(entries[0], dict):
            raise ValueError("Robinhood public quote response is unavailable")
        raw = entries[0]
        if raw.get("instrument_id") != contract.contract_id or raw.get("symbol") != contract.symbol:
            raise ValueError("Public quote identity differs from the verified contract")
        dates = [timestamp(raw[k]) for k in ("updated_at", "ask_venue_timestamp", "bid_venue_timestamp")]
        prices = {}
        for field in ("yes_bid", "yes_ask", "no_bid", "no_ask"):
            value = raw.get(field + "_price")
            if value is not None:
                value = float(value)
                if not math.isfinite(value) or not 0 <= value <= 1:
                    raise ValueError("Invalid public quote price")
            prices[field] = value
        return replace(contract, **prices, quote_at=min(dates), source="Robinhood public quote feed")

    def read(self, reference: dict, refresh_metadata: bool = False) -> RobinhoodContract:
        self.warm(reference)
        url = self.urls.get(reference["ticker"])
        if not url:
            raise ValueError("Waiting for a verified Robinhood contract link")
        contract = self.contracts.get(reference["ticker"])
        if contract is None or refresh_metadata:
            props, final_url = self.get_page(url)
            contract = parse_contract(props, reference, final_url)
            self.contracts[reference["ticker"]] = contract
        # Keep the snapshot's real timestamps if the public feed fails. Callers
        # can display it as delayed, while draft checks still reject stale data.
        try:
            current = self.live_quote(contract)
            self.contracts[reference["ticker"]] = current
            return current
        except (requests.RequestException, RuntimeError):
            return replace(contract, source="Robinhood last known snapshot")
