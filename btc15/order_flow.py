"""Research-only net BBO flow between public 50 ms L2 batches.

This includes changes in resting queues, unlike signed executed-trade volume.
Batching hides intermediate events: this is not a full order-event feed.
"""

from collections import deque
import math


def bbo_flow(previous, current):
    """Cont/Kukanov/Stoikov BBO imbalance, in base-asset units."""
    for bid, bid_size, ask, ask_size in (previous, current):
        if (not all(math.isfinite(v) for v in (bid, bid_size, ask, ask_size))
                or not 0 < bid < ask or min(bid_size, ask_size) <= 0):
            raise ValueError("Invalid BBO for order flow")
    pb, pq, pa, pr = previous
    bid, quantity, ask, size = current
    return ((quantity if bid >= pb else 0.) - (pq if bid <= pb else 0.)
            - (size if ask <= pa else 0.) + (pr if ask >= pa else 0.))


class BatchedBookFlow:
    def __init__(self):
        self.events = deque()
        self.previous = None
        self.started = self.received_at = self.source_at = 0.

    def reset(self, bbo, received_at):
        bbo_flow(bbo, bbo)  # Validate the new snapshot without inventing a flow event.
        self.events.clear()
        self.previous = bbo
        self.started = self.received_at = self.source_at = received_at

    def update(self, bbo, source_at, received_at):
        if self.previous is None:
            self.reset(bbo, received_at)
            return
        if received_at < self.received_at or source_at > received_at + 2:
            raise ValueError("Invalid BBO clock")
        # A reconnect is reset explicitly; a silent gap also restarts coverage.
        if received_at - self.received_at > 5 or received_at - source_at > 5:
            self.reset(bbo, received_at)
            self.source_at = source_at
            return
        if source_at < self.source_at:
            # Snapshot time is local receipt time and may precede the first
            # source event by a small network/clock offset.
            if self.events:
                raise ValueError("Out-of-order BBO update")
        flow = bbo_flow(self.previous, bbo)
        depth = (self.previous[1] + self.previous[3] + bbo[1] + bbo[3]) / 4
        self.events.append((received_at, source_at, flow, depth))
        self.previous, self.received_at, self.source_at = bbo, received_at, source_at
        while self.events and self.events[0][0] < received_at - 125:
            self.events.popleft()

    def summary(self, now):
        result = {"bbo_ofi_schema": 1, "bbo_ofi_batch_ms": 50}
        for window in (10, 30, 60):
            valid = (self.previous is not None and now - self.started >= window
                     and 0 <= now - self.received_at <= 5 and 0 <= now - self.source_at <= 5)
            events = [e for e in self.events if now - window < e[0] <= now
                      and now - window < e[1] <= now] if valid else []
            total = sum(e[2] for e in events)
            mean_depth = sum(e[3] for e in events) / len(events) if events else 0.
            result.update({f"bbo_ofi_coverage_{window}s": float(valid),
                           f"bbo_update_count_{window}s": len(events),
                           f"bbo_ofi_{window}s_btc": total,
                           f"bbo_ofi_{window}s_depth_units": total / mean_depth if mean_depth else 0.})
        return result
