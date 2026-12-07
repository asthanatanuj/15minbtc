"""Public Coinbase L2 and taker-flow recorder. No private channels or orders."""

from collections import deque
from datetime import datetime
import json
import math
import threading
import time

import websocket

from .research_store import ResearchStore
from .order_flow import BatchedBookFlow


def seconds(value):
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("A feed timestamp needs its timezone")
        return parsed.timestamp()
    raise ValueError("Unexpected feed timestamp")


class CoinbaseBook:
    def __init__(self):
        self.bids, self.asks = {}, {}
        self.trades, self.mids = deque(), deque()
        self.started = self.heartbeat = self.book_at = 0.
        self.last_trade_id = None
        self.bbo_flow = BatchedBookFlow()

    def top(self):
        if not self.bids or not self.asks:
            raise ValueError("Empty Coinbase book")
        bid, ask = max(self.bids), min(self.asks)
        return bid, self.bids[bid], ask, self.asks[ask]

    def consume(self, message, received_at):
        if message.get("product_id") != "BTC-USD":
            return None
        kind = message.get("type")
        if kind == "snapshot":
            def side(rows):
                result = {}
                for p, q in rows:
                    p, q = float(p), float(q)
                    if not math.isfinite(p + q) or p <= 0 or q < 0:
                        raise ValueError("Invalid L2 snapshot")
                    if q:
                        result[p] = q
                return result
            self.bids, self.asks = side(message["bids"]), side(message["asks"])
            self.book_at = received_at
            self.started = received_at
            self.bbo_flow.reset(self.top(), received_at)
        elif kind == "l2update":
            event_at = seconds(message["time"])
            if event_at > received_at + 2 or not self.bids or not self.asks:
                raise ValueError("Future update or snapshot missing")
            for direction, price, size in message["changes"]:
                price, size = float(price), float(size)
                if direction not in ("buy", "sell") or not math.isfinite(price + size) or price <= 0 or size < 0:
                    raise ValueError("Invalid L2 update")
                book = self.bids if direction == "buy" else self.asks
                if size == 0:
                    book.pop(price, None)
                else:
                    book[price] = size  # The feed sends absolute size, not a delta.
            self.book_at = event_at
            self.bbo_flow.update(self.top(), event_at, received_at)
        elif kind == "heartbeat":
            self.heartbeat = seconds(message["time"])
            if self.heartbeat > received_at + 2:
                raise ValueError("Future heartbeat")
        elif kind in ("match", "last_match"):
            if kind == "last_match":
                return None  # Subscription replay is not a newly observed trade.
            trade_id, at = int(message["trade_id"]), seconds(message["time"])
            price, size = float(message["price"]), float(message["size"])
            if at > received_at + 2 or not math.isfinite(price + size) or min(price, size) <= 0:
                raise ValueError("Invalid trade")
            if self.last_trade_id is not None:
                if trade_id <= self.last_trade_id:
                    return None
                if trade_id != self.last_trade_id + 1:
                    self.started = received_at  # Restart coverage after a dropped trade.
            self.last_trade_id = trade_id
            if message["side"] not in ("buy", "sell"):
                raise ValueError("Unknown maker side")
            # Coinbase's 'side' is the maker. A resting sell means an aggressive buy.
            taker = "buy" if message["side"] == "sell" else "sell"
            self.trades.append((at, received_at, price, size, taker))
            return ("coinbase", str(trade_id), at, received_at, price, size, taker)

    def summary(self, now):
        if not self.bids or not self.asks or now - self.heartbeat > 5 or now - self.book_at > 5:
            return None
        bids = sorted(self.bids.items(), reverse=True)[:10]
        asks = sorted(self.asks.items())[:10]
        bid, ask = bids[0][0], asks[0][0]
        if not 0 < bid < ask:
            raise ValueError("Crossed or invalid Coinbase L2 book")
        mid = (bid + ask) / 2
        self.mids.append((now, mid))
        while self.mids and self.mids[0][0] < now - 125:
            self.mids.popleft()
        while self.trades and self.trades[0][0] < now - 125:
            self.trades.popleft()
        buy_depth = sum(p * q for p, q in bids)
        sell_depth = sum(p * q for p, q in asks)
        result = {"mid": mid, "spread_bps": (ask - bid) / mid * 10000,
                  "bid_depth_10_usd": buy_depth, "ask_depth_10_usd": sell_depth,
                  "book_imbalance_10": (buy_depth - sell_depth) / (buy_depth + sell_depth),
                  "microprice_offset_bps": ((ask * bids[0][1] + bid * asks[0][1]) /
                     (bids[0][1] + asks[0][1]) / mid - 1) * 10000}
        # Append-only research payload. Existing feature schemas deliberately
        # ignore these fields so the frozen trial models do not change.
        result.update(best_bid_size_btc=bids[0][1], best_ask_size_btc=asks[0][1])
        result.update(self.bbo_flow.summary(now))
        for window in (10, 30, 60):
            valid = now - self.started >= window
            trades = [x for x in self.trades if now - window <= x[0] <= now and x[1] <= now]
            buy = sum(x[3] for x in trades if x[4] == "buy")
            sell = sum(x[3] for x in trades if x[4] == "sell")
            previous = next((p for at, p in reversed(self.mids) if at <= now - window), None)
            result.update({f"coverage_{window}s": float(valid), f"trade_count_{window}s": len(trades) if valid else 0,
                f"flow_imbalance_{window}s": (buy - sell) / (buy + sell) if valid and buy + sell else 0.,
                f"return_{window}s_bps": math.log(mid / previous) * 10000 if valid and previous else 0.})
        return result


class CoinbaseRecorder(threading.Thread):
    def __init__(self, path, stop):
        super().__init__(daemon=True, name="btc15-coinbase-L2")
        self.path, self.stop = path, stop

    def run(self):
        store = ResearchStore(self.path)
        try:
            while not self.stop.is_set():
                connection = None
                try:
                    connection = websocket.create_connection("wss://ws-feed.exchange.coinbase.com", timeout=10)
                    connection.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"],
                                                "channels": ["level2_batch", "matches", "heartbeat"]}))
                    book, last_flush, pending = CoinbaseBook(), 0, []
                    while not self.stop.is_set():
                        message = json.loads(connection.recv())
                        if message.get("type") == "error":
                            raise ValueError("Coinbase public subscription was rejected")
                        now = time.time()
                        trade = book.consume(message, now)
                        if trade:
                            pending.append(trade)
                        if now - last_flush >= 1:
                            snapshot = book.summary(now)
                            with store.db:
                                store.db.executemany("INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?,?)", pending)
                                if snapshot:
                                    store.sample("coinbase_micro", int(now), book.book_at, now, snapshot)
                            pending.clear()
                            if snapshot:
                                store.try_status("coinbase_micro", now, "collecting", "Public L2 depth, trades and batched BBO flow; 10/30/60s coverage")
                            last_flush = now
                except Exception as exc:
                    store.try_status("coinbase_micro", time.time(), "unavailable", type(exc).__name__ + ": " + str(exc)[:160])
                    self.stop.wait(5)
                finally:
                    if connection:
                        try:
                            connection.close()
                        except Exception:
                            pass
        finally:
            store.close()
