from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from btc15.terminal_backtest import (
    _causal_brti_integral,
    audit_legacy_ledger,
    build_10s_bars_from_ticks,
    detect_terminal_signals,
    entry_fee,
    exit_fee,
    replay_limit_scalp,
    size_contracts,
)
from btc15.fees import GOLD, fee_total
import numpy as np


class TerminalBacktestTests(unittest.TestCase):
    def test_fee_schedules_and_decimal_cent_rounding(self):
        self.assertEqual(entry_fee(Decimal("0.50"), 100, "kalshi_direct"), Decimal("1.75"))
        self.assertEqual(entry_fee(Decimal("0.50"), 1, "kalshi_direct"), Decimal("0.02"))
        self.assertEqual(exit_fee(Decimal("0.60"), 10, "kalshi_direct", True), Decimal("0.00"))
        self.assertEqual(exit_fee(Decimal("0.60"), 10, "polymarket_us_api_promo", True), Decimal("0.00"))
        self.assertEqual(exit_fee(Decimal("0.60"), 10, "polymarket_us_api_base", True), Decimal("0.00"))

        rh_fee = entry_fee(Decimal("0.50"), 10, "robinhood_gold")
        self.assertAlmostEqual(float(rh_fee), fee_total(0.50, 10, profile=GOLD), places=4)
        self.assertEqual(exit_fee(Decimal("0.50"), 10, "robinhood_gold", True), rh_fee)

        qty = size_contracts(Decimal("0.50"), "kalshi_direct", budget=Decimal("10.00"))
        self.assertGreater(qty, 0)
        self.assertLessEqual(Decimal(qty) * Decimal("0.50") + entry_fee(Decimal("0.50"), qty, "kalshi_direct"), Decimal("10.00"))

    def _synthetic_breakout_bars(self):
        base_ts = 1796000000
        ticks = []
        # 92 bars of gentle uptrend so MTF 1m/3m/15m are positive, with a swing high at bar 88.
        for i in range(95):
            t = base_ts + i * 10 + 2.0
            px = 60000.0 + i * 0.5
            side = "buy"
            sz = 0.05
            if i == 87:
                px = 60030.0
            elif i == 88:
                px = 60060.0  # swing high supply zone at 60060
            elif i == 89:
                px = 60035.0
            elif i == 90:
                px = 60045.0  # stays below 60060
            elif i == 91:
                # Breakout bar: range_60s >= 25, heavy buy flow >= $30k in 30s, close > 60060
                px = 60070.0
                sz = 0.8
            elif i == 92:
                # Continuation bar: close > 60070
                px = 60080.0
                sz = 0.2
            ticks.append((t, px, sz, side))
            if i in (90, 91):
                ticks.append((t + 1.0, px, 0.1, "sell"))
        return build_10s_bars_from_ticks(ticks)

    def test_signal_causality_no_future_leakage(self):
        bars10, bars15 = self._synthetic_breakout_bars()
        sigs_before = detect_terminal_signals(bars10, bars15)
        self.assertEqual(len(sigs_before), 1)
        sig_ts = sigs_before[0]["ts"]
        self.assertEqual(sigs_before[0]["side"], "YES")

        # Mutate bar strictly after sig_ts; emitted signal at sig_ts must be unchanged.
        mutated10 = [dict(b) for b in bars10]
        for b in mutated10:
            if b["close_ts"] > sig_ts:
                b["close"] = 50000.0
                b["low"] = 49000.0
        sigs_after = detect_terminal_signals(mutated10, bars15)
        self.assertEqual([s for s in sigs_after if s["ts"] <= sig_ts], sigs_before)

    def test_continuation_and_room_gates_block_bad_entries(self):
        bars10, bars15 = self._synthetic_breakout_bars()
        # Break continuation gate: bar 92 reverses below bar 91 close.
        no_cont = [dict(b) for b in bars10]
        no_cont[92]["close"] = 60065.0
        self.assertEqual(detect_terminal_signals(no_cont, bars15), [])

        # Add tight overhead supply zone within $10 above breakout close -> room gate blocks.
        trapped = [dict(b) for b in bars10]
        trapped[84]["high"] = 60078.0
        trapped[83]["high"] = 60040.0
        trapped[85]["high"] = 60040.0
        self.assertEqual(detect_terminal_signals(trapped, bars15, min_room_usd=15.0), [])

    def test_replay_uses_official_settlement_and_maker_zero_fee(self):
        base = 1796000000.0
        signals = [{"ts": base + 60.0, "side": "YES"}]
        quotes = {
            "T_FILL": [
                {"ts": base + 10, "quote_at": base + 9, "yes_bid": 0.49, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.51},
                {"ts": base + 66, "quote_at": base + 65, "yes_bid": 0.49, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.51},
                {"ts": base + 120, "quote_at": base + 119, "yes_bid": 0.58, "yes_ask": 0.59, "no_bid": 0.41, "no_ask": 0.42},
                {"ts": base + 180, "quote_at": base + 179, "yes_bid": 0.55, "yes_ask": 0.56, "no_bid": 0.44, "no_ask": 0.45},
                {"ts": base + 240, "quote_at": base + 239, "yes_bid": 0.52, "yes_ask": 0.53, "no_bid": 0.47, "no_ask": 0.48},
            ],
            "T_UNSETTLED": [
                {"ts": base + 10, "quote_at": base + 9, "yes_bid": 0.49, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.51},
                {"ts": base + 66, "quote_at": base + 65, "yes_bid": 0.49, "yes_ask": 0.50, "no_bid": 0.50, "no_ask": 0.51},
                {"ts": base + 120, "quote_at": base + 119, "yes_bid": 0.58, "yes_ask": 0.59, "no_bid": 0.41, "no_ask": 0.42},
                {"ts": base + 180, "quote_at": base + 179, "yes_bid": 0.58, "yes_ask": 0.59, "no_bid": 0.41, "no_ask": 0.42},
                {"ts": base + 240, "quote_at": base + 239, "yes_bid": 0.58, "yes_ask": 0.59, "no_bid": 0.41, "no_ask": 0.42},
            ],
        }
        official = {"T_FILL": {"close_time": int(base + 900), "actual_yes": 0}}
        res = replay_limit_scalp(signals, quotes, official, tp_cents=8, venue="kalshi_direct")
        self.assertEqual(res["trades"], 1)
        self.assertEqual(res["skipped_unsettled_tickers"], 1)
        self.assertEqual(res["limit_fill_rate"], 1.0)
        self.assertGreater(res["net_pnl"], 0.0)

    def test_legacy_ledger_audit_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            db = root / "data" / "paper.sqlite3"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE paper_orders (ticker TEXT, model_id TEXT, side TEXT, quantity INTEGER, "
                "cost INTEGER, entry_price REAL, fee_per_contract REAL, confidence REAL, edge REAL, "
                "opened_at REAL, close_time INTEGER, status TEXT, outcome TEXT, payout INTEGER, settled_at REAL)"
            )
            # 10 contracts @ 0.85 + 0.02 fee = 87000 cost units; won -> 100000 payout units
            conn.execute(
                "INSERT INTO paper_orders VALUES ('T1','m','yes',10,87000,0.85,0.02,0.9,0.03,1,2,'settled','yes',100000,3)"
            )
            # 10 contracts @ 0.70 + 0.02 fee = 72000 cost units; lost -> 0 payout units
            conn.execute(
                "INSERT INTO paper_orders VALUES ('T2','m','no',10,72000,0.70,0.02,0.9,0.03,1,2,'settled','yes',0,3)"
            )
            conn.commit()
            conn.close()

            rep = audit_legacy_ledger(root)
            self.assertEqual(rep["status"], "ok")
            self.assertEqual(rep["all"]["trades"], 2)
            self.assertAlmostEqual(rep["all"]["total_fees"], 0.40, places=4)
            self.assertAlmostEqual(rep["all"]["gross_pnl_before_fees"], -5.50, places=4)
            self.assertAlmostEqual(rep["all"]["net_pnl"], -5.90, places=4)
            self.assertAlmostEqual(rep["entry_ge_80c"]["net_pnl"], 1.30, places=4)
            self.assertAlmostEqual(rep["entry_lt_80c"]["net_pnl"], -7.20, places=4)

    def test_causal_brti_integral_rejects_future_receipt(self):
        events = np.array([100.0, 101.0, 102.0])
        receipts = np.array([100.1, 101.1, 105.0])  # last point arrives late at 105.0
        values = np.array([50000.0, 50000.0, 51000.0])
        self.assertIsNone(_causal_brti_integral(events, receipts, values, 100.0, 103.5))
        receipts_ok = np.array([100.1, 101.1, 102.1])
        integ = _causal_brti_integral(events, receipts_ok, values, 100.0, 103.0)
        self.assertIsNotNone(integ)
        self.assertAlmostEqual(integ, 50000.0 * 2.0 + 51000.0 * 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
