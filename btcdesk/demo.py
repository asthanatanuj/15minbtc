"""Explicitly synthetic preview; never reads recordings or calls public services."""

import math
import time


def chart(feed, tf, *, show_c_signals=False, require_bias_alignment=False):
    from btc15.terminal_chart import compute_terminal_chart_state
    now = time.time()
    end = int(now // 5) * 5
    buckets = {}
    for i in range(600):
        t = end - (599 - i) * 5
        p = 97320 + i * 0.16 + 31 * math.sin(i / 18) + 9 * math.sin(i / 3.8)
        q = 97320 + (i + 1) * 0.16 + 31 * math.sin((i + 1) / 18) + 9 * math.sin((i + 1) / 3.8)
        buy = 95000 * (1.1 + 0.6 * math.sin(i / 14))
        sell = 75000 * (1.1 + 0.6 * math.cos(i / 11))
        buckets[t] = [p, max(p, q) + 3, min(p, q) - 3, q, buy, sell, 42]
    quote = feed.current_quote()
    return compute_terminal_chart_state(buckets, tf_seconds=tf, now_ts=now,
        show_c_signals=show_c_signals, require_bias_alignment=require_bias_alignment,
        market_context={**quote, "micro_spot": q, "candles_source": "synthetic_demo", "brti_stale": True})


class DemoFeed:
    def __init__(self, ledger):
        self.ledger = ledger
        self.close = (int(time.time()) // 900 + 2) * 900

    def current_quote(self):
        return dict(ticker="DEMO-BTC15", strike=97400, close_time=self.close,
                    remaining_s=max(0, self.close - time.time()), updated_at=time.time(),
                    yes_bid=.61, yes_ask=.64, no_bid=.36, no_ask=.39,
                    yes_bid_size=120, yes_ask_size=85, no_bid_size=85, no_ask_size=120,
                    stale=False, age_ms=0, source="synthetic_demo", ws_connected=False)

    def paper_state(self, *, chart_state=None):
        return dict(server_ts=time.time(), quote=self.current_quote(),
                    **self.ledger.state_snapshot(live_quote=self.current_quote()))

    def stop(self):
        pass


def hourly():
    return dict(state="ready", created_at=time.time(), btc_spot=97426.42, regime="trend",
                p_btc_up_to_close=.673, minutes_remaining=42, event="DEMO-BTC1H",
                strikes=[dict(ticker=f"DEMO-1H-{strike}", strike=strike, yes_bid=bid, yes_ask=bid+.04,
                    p_fair_yes=p, p_res_yes=p-.01, p_spot_up_1h=.673, regime="trend",
                    suggested_side="yes", res_taker_edge_c=round((p-.01-bid-.04-.02)*100, 2),
                    maker_limit=bid+.01, maker_available=True, res_maker_edge_c=4.2)
                    for strike, bid, p in [(97000,.87,.92),(97250,.73,.8),(97500,.4,.48),(97750,.18,.23),(98000,.07,.11)]])
