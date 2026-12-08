from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
import unittest

from btc15.terminal_backtest import build_10s_bars_from_ticks
from btc15.terminal_chart import (
    LiveTradeFeed,
    compute_terminal_chart_state,
    compute_contract_analytics,
    utc_session_info,
)
from btc15.research_store import ResearchStore


def _buckets_from_ticks(ticks):
    buckets = {}
    for ts, px, sz, side in ticks:
        b5 = int(ts // 5) * 5
        notional = px * sz
        bkt = buckets.get(b5)
        if bkt is None:
            buckets[b5] = [
                px, px, px, px,
                notional if side == "buy" else 0.0,
                notional if side == "sell" else 0.0,
                1,
            ]
        else:
            bkt[1] = max(bkt[1], px)
            bkt[2] = min(bkt[2], px)
            bkt[3] = px
            if side == "buy":
                bkt[4] += notional
            else:
                bkt[5] += notional
            bkt[6] += 1
    return buckets


class TerminalChartTests(unittest.TestCase):
    def test_zones_weaken_on_retest_and_oracle_computes_4tf(self):
        base = 1796000000
        ticks = []
        for i in range(98):
            t = base + i * 10 + 2.0
            px = 60000.0 + i * 0.4
            sz = 0.05
            if i == 80:
                px = 60050.0  # creates supply zone at 60050
            elif i == 81:
                px = 60025.0
            elif i == 84:
                px = 60048.0  # tests supply zone within $5 without breaking -> weakens!
            elif i == 85:
                px = 60025.0
            elif i == 96:
                px = 60065.0  # breaks supply with strong buy flow
                sz = 0.8
            elif i == 97:
                px = 60080.0  # continuation bar
                sz = 0.2
            ticks.append((t, px, sz, "buy"))
        buckets = _buckets_from_ticks(ticks)
        state = compute_terminal_chart_state(buckets, tf_seconds=10, show_c_signals=True)
        self.assertEqual(state["tf_seconds"], 10)
        self.assertGreater(len(state["bars"]), 0)
        self.assertIn("15s", state["oracle"]["tf"])
        self.assertIn("15m", state["oracle"]["tf"])
        self.assertTrue(len(state["signals"]) >= 1)
        sig = state["signals"][-1]
        self.assertEqual(sig["side"], "YES")
        self.assertTrue(sig["weakened"])
        self.assertIn(sig["grade"], ("A", "B", "C"))

    def test_zone_weakening_persists_on_unbroken_zone(self):
        base = 1796000000
        ticks = []
        for i in range(96):
            t = base + i * 10 + 2.0
            px = 60000.0
            if i == 88:
                px = 60040.0  # supply zone 60040
            elif i == 89:
                px = 60010.0
            elif i == 92:
                px = 60037.0  # test within $5 without breaking
            elif i == 93:
                px = 60015.0
            ticks.append((t, px, 0.1, "buy"))
        state = compute_terminal_chart_state(_buckets_from_ticks(ticks), tf_seconds=10)
        weakened_supply = [z for z in state["supply_zones"] if z["level"] == 60040.0]
        self.assertEqual(len(weakened_supply), 1)
        self.assertGreaterEqual(weakened_supply[0]["touches"], 1)
        self.assertTrue(weakened_supply[0]["weakened"])

    def test_overlapping_zones_merge_and_stale_or_broken_zones_remove(self):
        base = 1796000000
        ticks = []
        # Create two nearby supply swings ($60040 and $60045 -> within $12 min_gap -> merge to $60045)
        # plus one earlier zone at $60080 that goes untouched >1800s (stale) or distant
        for i in range(250):
            t = base + i * 10 + 2.0
            px = 60000.0
            if i == 10:
                px = 60080.0  # stale zone (confirmed at i=11 -> >1800s old by i=249)
            elif i == 235:
                px = 60040.0  # supply swing 1
            elif i == 236:
                px = 60015.0
            elif i == 239:
                px = 60045.0  # within $12 of 60040 -> replaces/merges instead of overlapping
            elif i == 240:
                px = 60015.0
            ticks.append((t, px, 0.1, "buy"))
        state = compute_terminal_chart_state(_buckets_from_ticks(ticks), tf_seconds=10)
        levels = [z["level"] for z in state["supply_zones"]]
        self.assertNotIn(60080.0, levels)  # pruned as stale (>1800s untouched)
        self.assertNotIn(60040.0, levels)  # merged into stronger 60045.0
        self.assertIn(60045.0, levels)
        self.assertLessEqual(len(state["supply_zones"]), 4)
        # Verify no two active supply zones overlap vertically
        sorted_sz = sorted(state["supply_zones"], key=lambda z: z["low"])
        for a, b in zip(sorted_sz, sorted_sz[1:]):
            self.assertLess(a["high"], b["low"])

    def test_5s_timeframe_and_wick_rejection_zones(self):
        base = 1796000000
        ticks = []
        for i in range(195):
            t = base + i * 5 + 1.0
            if i == 190:
                # Pivot candle: open=60010, close=60012 (body=2), high=60024 (wick=12 >= 2x body!)
                ticks.append((t, 60010.0, 0.1, "buy"))
                ticks.append((t + 1.0, 60024.0, 0.1, "sell"))
                ticks.append((t + 2.0, 60012.0, 0.1, "sell"))
            else:
                ticks.append((t, 60000.0 + (i % 3), 0.1, "buy"))
        state = compute_terminal_chart_state(_buckets_from_ticks(ticks), tf_seconds=5)
        self.assertEqual(state["tf_seconds"], 5)
        self.assertEqual(state["bars"][1]["ts"] - state["bars"][0]["ts"], 5)
        rej = [z for z in state["supply_zones"] if z["level"] == 60024.0]
        self.assertEqual(len(rej), 1)
        self.assertTrue(rej[0]["rejection"])
        self.assertEqual(rej[0]["tag"], "SR")

    def test_fresh_zone_blocks_ab_signal_into_c(self):
        base = 1796000000
        ticks = []
        for i in range(99):
            t = base + i * 10 + 2.0
            px = 60000.0 + i * 0.4
            sz = 0.05
            if i == 72:
                px = 60075.0  # fresh solid (t=0) overhead supply at 60075
            elif i == 73:
                px = 60030.0
            elif i == 80:
                px = 60050.0  # lower supply at 60050
            elif i == 81:
                px = 60025.0
            elif i == 84:
                px = 60048.0  # weakens 60050
            elif i == 85:
                px = 60025.0
            elif i == 96:
                px = 60062.0  # breaks 60050 with strong buy flow, but faces fresh 60075 ($13 above)
                sz = 0.8
            elif i == 97:
                px = 60068.0  # continuation (stays >$5 below 60075 so 60075 remains t=0)
                sz = 0.2
            ticks.append((t, px, sz, "buy"))
        buckets = _buckets_from_ticks(ticks)
        # Hidden when show_c_signals=False; visible & marked fresh_zone_blocked when True
        state_no_c = compute_terminal_chart_state(buckets, tf_seconds=10, show_c_signals=False)
        self.assertEqual([s for s in state_no_c["signals"] if s["grade"] in ("A", "B")], [])
        state_c = compute_terminal_chart_state(buckets, tf_seconds=10, show_c_signals=True)
        self.assertTrue(len(state_c["signals"]) >= 1)
        last_sig = state_c["signals"][-1]
        self.assertEqual(last_sig["grade"], "C")
        self.assertTrue(last_sig["fresh_zone_blocked"])

    def test_contract_analytics_theta_fair_value_price_cap_and_guide(self):
        closes = [60000.0 + (i % 2) * 10.0 - 5.0 for i in range(20)]
        a = compute_contract_analytics(
            spot=60060.0,
            spot_source="BRTI",
            strike=60000.0,
            remaining_s=180.0,  # 3m < 6m left
            range_60s=25.0,     # |gap|=60 > 1.5*25=37.5 -> HIGH THETA / STRETCH
            recent_closes=closes,
            tf_seconds=10,
            lean_side="YES",
            yes_ask=0.88,
            no_ask=0.14,
        )
        self.assertEqual(a["gap"], 60.0)
        self.assertEqual(a["dollars_per_min"], 20.0)
        self.assertTrue(a["high_theta_stretch"])
        self.assertEqual(a["theta_severity"], "yellow")
        self.assertIn("fair_yes_c", a)
        self.assertGreater(a["fair_yes_c"], 50)
        self.assertTrue(a["yes_expensive"])
        self.assertFalse(a["no_expensive"])
        self.assertEqual(a["guide_ask_c"], 88)
        self.assertEqual(a["guide_tp10_c"], 98)
        self.assertEqual(a["guide_tp15_c"], 99)  # capped at 99c

    def test_utc_session_and_preopen_warnings(self):
        t_asia_warn = datetime(2026, 12, 3, 7, 50, tzinfo=timezone.utc).timestamp()
        s1 = utc_session_info(t_asia_warn)
        self.assertEqual(s1["session"], "Asia")
        self.assertEqual(s1["open_warning"], "London Open in 10m")

        t_lon_warn = datetime(2026, 12, 3, 13, 20, tzinfo=timezone.utc).timestamp()
        s2 = utc_session_info(t_lon_warn)
        self.assertEqual(s2["session"], "London")
        self.assertEqual(s2["open_warning"], "NY Open in 10m")

        t_overlap = datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(utc_session_info(t_overlap)["session"], "Overlap")
        self.assertIsNone(utc_session_info(t_overlap)["open_warning"])

        t_ny = datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(utc_session_info(t_ny)["session"], "NY")

    def test_stale_brti_and_stale_bars_withhold_fake_fair_value(self):
        base = 1796000000
        ticks = [(base + i * 10 + 1.0, 60000.0 + (i % 3), 0.1, "buy") for i in range(96)]
        buckets = _buckets_from_ticks(ticks)
        now = base + 10_000.0  # >100m stale
        st = compute_terminal_chart_state(
            buckets,
            tf_seconds=10,
            now_ts=now,
            market_context={
                "strike": 59950.0,
                "remaining_s": 240.0,
                "brti_at": now - 600.0,
                "brti_age_s": 600.0,
                "brti_stale": True,
                "brti_last": 60100.0,
                "yes_ask": 0.43,
                "no_ask": 0.58,
            },
        )
        self.assertTrue(st["feed_health"]["brti_stale"])
        self.assertTrue(st["feed_health"]["bars_stale"])
        self.assertTrue(st["analytics"]["stale_spot"])
        self.assertNotIn("fair_yes_c", st["analytics"])

        # With fresh micro_spot (fallback), analytics computes fair_yes_c without using stale BRTI
        st_fb = compute_terminal_chart_state(
            buckets,
            tf_seconds=10,
            now_ts=now,
            market_context={
                "strike": 59950.0,
                "remaining_s": 240.0,
                "brti_at": now - 600.0,
                "brti_age_s": 600.0,
                "brti_stale": True,
                "micro_spot": 60010.0,
                "yes_ask": 0.60,
                "no_ask": 0.41,
            },
        )
        self.assertEqual(st_fb["analytics"]["spot_source"], "Coinbase L2 fallback")
        self.assertEqual(st_fb["analytics"]["spot"], 60010.0)
        self.assertIn("fair_yes_c", st_fb["analytics"])

    def test_live_trade_feed_loads_initial_trades_and_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ResearchStore(root / "data" / "research.sqlite3")
            try:
                now = time.time()
                with store.db:
                    for i in range(200):
                        t = now - (200 - i) * 5.0
                        store.db.execute(
                            "INSERT INTO trades VALUES (?,?,?,?,?,?,?)",
                            ("coinbase", f"t{i}", t, t, 50000.0 + i, 0.05, "buy"),
                        )
                    store.sample("brti", "1", now - 1.0, now, {"value": 50199.5})
            finally:
                store.close()
            feed = LiveTradeFeed(root, enable_rest_fallback=False)
            snap = feed.snapshot(tf_seconds=10)
            self.assertGreater(len(snap["bars"]), 0)
            self.assertEqual(snap["analytics"]["spot_source"], "BRTI")
            self.assertFalse(snap["feed_health"]["brti_stale"])


if __name__ == "__main__":
    unittest.main()
