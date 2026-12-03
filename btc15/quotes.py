"""Public quote polling isolated from forecast and simulated-entry timing."""

from dataclasses import asdict, replace
import threading
import time
import sqlite3

from .data import market_window
from .quote_audit import QuoteAudit
from .robinhood import RobinhoodReader, RobinhoodContract
from .lead_store import LeadStore


def paper_entry_book(client, market, reference_book, cfg):
    """Use verified RH prices with explicitly hypothetical reference-size liquidity."""
    if cfg.paper_quote_source != "robinhood":
        return reference_book, None
    provider = getattr(client, "paper_robinhood_quote", None)
    if callable(provider):
        pair = provider(market)
    else:
        reader = getattr(client, "_paper_robinhood_reader", None)
        if not isinstance(reader, RobinhoodReader):
            reader = client._paper_robinhood_reader = RobinhoodReader()
        pair = (reader.read(market), time.time())
    if not pair:
        raise ValueError("Waiting for a fresh matching Robinhood ask")
    rh, received = pair
    start, end, strike = market_window(market)
    now = time.time()
    if (not isinstance(rh, RobinhoodContract) or rh.source != "Robinhood public quote feed"
            or (rh.symbol, rh.start, rh.close, rh.target) != (market["ticker"], start, end, strike)
            or not rh.quote_at <= received <= now or now-rh.quote_at > cfg.max_quote_age_seconds):
        raise ValueError("Robinhood entry quote is stale, unverified, or for a different contract")
    yb, ya = rh.quote("yes")
    nb, na = rh.quote("no")
    book = replace(reference_book, yes_bid=yb, yes_ask=ya, no_bid=nb, no_ask=na,
                   as_of=min(reference_book.as_of, rh.quote_at))
    return book, {"source": rh.source, "ticker": rh.symbol, "contract_id": rh.contract_id,
                  "url": rh.url, "start": rh.start, "close": rh.close, "target": rh.target,
                  "quote_at": rh.quote_at, "received_at": received,
                  "yes_bid": yb, "yes_ask": ya, "no_bid": nb, "no_ask": na,
                  "liquidity_assumption": "Kalshi reference-book size proxy; Robinhood depth and fills are unknown"}


class QuoteMonitor(threading.Thread):
    def __init__(self, cfg, events, stop, audit_path):
        super().__init__(daemon=True, name="btc15-public-quotes")
        self.cfg, self.events, self.stop, self.audit_path = cfg, events, stop, audit_path
        self.lock = threading.Lock()
        self.market = self.forecast = None
        self.latest_entry_quote = None

    def entry_quote(self, market):
        with self.lock:
            pair = self.latest_entry_quote
            return pair if pair and pair[0].symbol == market["ticker"] else None

    def set_market(self, market):
        with self.lock:
            self.market = dict(market) if market is not None else None
            if market is None:
                self.forecast = self.latest_entry_quote = None

    def set_forecast(self, forecast):
        with self.lock:
            self.forecast = dict(forecast)

    def run(self):
        reader = RobinhoodReader()
        from .polymarket_us import PolymarketUS
        polymarket = PolymarketUS(self.audit_path.parent.parent)
        audit = QuoteAudit(self.audit_path)
        lead=LeadStore(self.audit_path.parent/'lead.sqlite3')
        refresh=LeadStore(self.audit_path.parent/'lead_refresh.sqlite3')
        try:
            while not self.stop.is_set():
                with self.lock:
                    market, forecast = self.market, self.forecast
                if market is not None:
                    try:
                        if not market_window(market)[0] <= time.time() < market_window(market)[1]:
                            raise ValueError("Waiting for the next matching Robinhood contract")
                        if market.get("provider") == "polymarket_us":
                            quote = polymarket.quote(market, self.cfg)
                        else:
                            q = reader.read(market)
                            quote = {**asdict(q), "ticker": q.symbol, "received_at": time.time()}
                            with self.lock:
                                self.latest_entry_quote = (q, quote["received_at"])
                            for research in (lead,refresh):
                                try:
                                    research.observe_quote(quote,self.cfg,quote['received_at'])
                                except (sqlite3.Error,ValueError,KeyError,TypeError):
                                    pass
                            if forecast is not None:
                                audit.observe(forecast, quote, self.cfg, quote["received_at"])
                        self.events.put(("quote", quote))
                    except Exception as exc:
                        self.events.put(("quote_error", str(exc)))
                self.stop.wait(self.cfg.poll_seconds)
        finally:
            reader.session.close()
            polymarket.session.close()
            audit.db.close()
            lead.db.close()
            refresh.db.close()
