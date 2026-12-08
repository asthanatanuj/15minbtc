from datetime import date, datetime, timezone
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import numpy as np

from btc15 import multisource_pressure as mp
from btc15.tardis_coinbase import numerical_runtime


class MultisourceTests(unittest.TestCase):
    def test_binance_pq_day_is_strictly_causal(self):
        pl = numerical_runtime()
        day = date(2026, 3, 5)
        begin_ms = int(datetime(2026, 3, 5, tzinfo=timezone.utc).timestamp() * 1000)

        with tempfile.TemporaryDirectory() as tmp, patch.object(mp, "MULTI_CACHE", Path(tmp)):
            pq_dir = Path(tmp) / "raw/predict_quant"
            tr_dir = Path(tmp) / "raw/binance_um/aggTrades"
            pq_dir.mkdir(parents=True)
            tr_dir.mkdir(parents=True)

            # Build 200 seconds of 100ms top-20 snapshots & aggTrades
            e_ms = [begin_ms + i * 200 for i in range(1000)]
            bids = [json.dumps([[f"{70000.0 - j:.1f}", "1.5"] for j in range(10)]) for _ in e_ms]
            asks = [json.dumps([[f"{70001.0 + j:.1f}", "2.0"] for j in range(10)]) for _ in e_ms]
            pl.DataFrame({"E": e_ms, "T": e_ms, "bids": bids, "asks": asks}).write_parquet(
                pq_dir / "2026-03-05_BTCUSDT_depth20.parquet"
            )

            rows_csv = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]
            for i in range(400):
                rows_csv.append(f"{i},70000.5,0.25,{i},{i},{begin_ms + i * 500},false")
            zpath = tr_dir / "BTCUSDT-aggTrades-2026-03-05.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("t.csv", "\n".join(rows_csv))

            tr1, bk1 = mp.read_binance_pq_day(day)
            m1 = mp.rebuild_micro(day, tr1, bk1).at(begin_ms // 1000 + 80)

            # Corrupt future prices after +90s and assert snapshot at +80s is bit-for-bit identical
            bids2 = [
                json.dumps([[f"{(90000.0 if t > begin_ms + 90_000 else 70000.0) - j:.1f}", "1.5"] for j in range(10)])
                for t in e_ms
            ]
            asks2 = [
                json.dumps([[f"{(90001.0 if t > begin_ms + 90_000 else 70001.0) + j:.1f}", "2.0"] for j in range(10)])
                for t in e_ms
            ]
            pl.DataFrame({"E": e_ms, "T": e_ms, "bids": bids2, "asks": asks2}).write_parquet(
                pq_dir / "2026-03-05_BTCUSDT_depth20.parquet"
            )
            tr2, bk2 = mp.read_binance_pq_day(day)
            m2 = mp.rebuild_micro(day, tr2, bk2).at(begin_ms // 1000 + 80)
            self.assertEqual(m1, m2)
            self.assertAlmostEqual(m1["payload"]["mid"], 70000.5)

    def test_okx_swap_day_unit_conversion_and_utc_trade_merge(self):
        day = date(2026, 10, 5)
        begin_ms = int(datetime(2026, 10, 5, tzinfo=timezone.utc).timestamp() * 1000)

        with tempfile.TemporaryDirectory() as tmp, patch.object(mp, "MULTI_CACHE", Path(tmp)):
            d0 = Path(tmp) / "raw/okx_swap/2026-10-05"
            d1 = Path(tmp) / "raw/okx_swap/2026-10-06"
            d0.mkdir(parents=True)
            d1.mkdir(parents=True)

            # Snapshot at 00:00Z + updates up to +120s
            lines = [json.dumps({
                "instId": "BTC-USD-SWAP",
                "action": "snapshot",
                "ts": str(begin_ms),
                "bids": [["80000.0", "10", "1"]],
                "asks": [["80010.0", "20", "1"]],
            })]
            for s in range(1, 120):
                lines.append(json.dumps({
                    "instId": "BTC-USD-SWAP",
                    "action": "update",
                    "ts": str(begin_ms + s * 1000),
                    "bids": [["80000.0", "12", "1"]],
                    "asks": [],
                }))
            payload = ("\n".join(lines) + "\n").encode("utf-8")
            with tarfile.open(d0 / "L2orderbook-5000lv.tar.gz", "w:gz") as tf:
                ti = tarfile.TarInfo("ob.data")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))

            # Split UTC trades across D (first 16h) and D+1 (last 8h)
            with zipfile.ZipFile(d0 / "trades.zip", "w") as zf:
                zf.writestr("t0.csv", "instrument_name,trade_id,side,price,size,created_time,source\n"
                                      f"BTC-USD-SWAP,1,buy,80010.0,4.0,{begin_ms + 5000},0\n")
            with zipfile.ZipFile(d1 / "trades.zip", "w") as zf:
                zf.writestr("t1.csv", "instrument_name,trade_id,side,price,size,created_time,source\n"
                                      f"BTC-USD-SWAP,2,sell,80000.0,2.0,{begin_ms + 70_000_000},0\n")

            trades, book = mp.read_okx_day(day)
            self.assertEqual(trades["count"], 2)  # Merged cleanly across D & D+1
            self.assertAlmostEqual(book["bid_depth"][0], 1000.0)  # 10 contracts * $100
            self.assertAlmostEqual(book["ask_depth"][0], 2000.0)  # 20 contracts * $100
            micro = mp.rebuild_micro_multisource(day, trades, book, max_trade_idle_us=120_000_000).at(begin_ms // 1000 + 80)
            self.assertAlmostEqual(micro["payload"]["mid"], 80005.0)
            self.assertAlmostEqual(micro["payload"]["bid_depth_10_usd"], 1200.0)
            self.assertEqual(micro["payload"]["coverage_60s"], 1.0)

    def test_simulate_kalshi_contracts_enforces_spread_fees_and_one_entry_per_market(self):
        rows = [
            # Too wide spread (6c > 5c) -> skipped
            {
                "ticker": "KXBTC15M-1",
                "quote": {"yes_bid": 0.40, "yes_ask": 0.46, "no_bid": 0.54, "no_ask": 0.60},
                "exit_quote": {"yes_bid": 0.60, "no_bid": 0.40},
                "actual_yes": 1,
            },
            # Good spread (2c) + strong predicted YES gain (+0.15) -> filled once
            {
                "ticker": "KXBTC15M-2",
                "quote": {"yes_bid": 0.40, "yes_ask": 0.42, "no_bid": 0.58, "no_ask": 0.60},
                "exit_quote": {"yes_bid": 0.56, "no_bid": 0.43},
                "actual_yes": 1,
            },
            # Same ticker repeated -> must not double-enter
            {
                "ticker": "KXBTC15M-2",
                "quote": {"yes_bid": 0.45, "yes_ask": 0.46, "no_bid": 0.54, "no_ask": 0.55},
                "exit_quote": {"yes_bid": 0.70, "no_bid": 0.30},
                "actual_yes": 1,
            },
        ]
        pred_delta = np.array([[0.20, -0.10], [0.15, -0.10], [0.20, -0.10]])
        res = mp.simulate_kalshi_contracts(rows, pred_delta)
        self.assertEqual(res["entries"], 1)
        self.assertGreater(res["early_exit_total_net"], 0.0)
        self.assertGreater(res["hold_settle_total_net"], 0.0)


if __name__ == "__main__":
    unittest.main()
