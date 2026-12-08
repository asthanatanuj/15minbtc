"""Unit and integration tests for the 1hbtc directional, regime, and maker execution suite."""

from __future__ import annotations

from pathlib import Path
import pickle
import sqlite3
import tempfile
import unittest

import joblib
import numpy as np

from btc1h import kalshi_maker_fee, kalshi_taker_fee
from btc1h.backtest import simulate_policy
from btc1h.features import BTC_FEATURE_NAMES, SPOT_DIRECTION_INDICES, market_residual_vector
from btc1h.live_advisor import build_live_btc_vector, score_live_opportunity
from btc1h.live_feeds import LiveContextStore, parse_deribit_options_surface
from btc1h.models import _fit_binary_blend, _fit_platt_by_group, _fit_vol_scale, eval_vol_baseline


class TestBtc1hSuite(unittest.TestCase):
    def test_kalshi_exact_taker_and_maker_fees(self) -> None:
        # Taker 0.07 * 10 * 0.5 * 0.5 = 0.175 -> ceil to $0.18; 1 contract -> $0.02
        self.assertAlmostEqual(kalshi_taker_fee(0.50, 10), 0.18, places=6)
        self.assertAlmostEqual(kalshi_taker_fee(0.50, 1), 0.02, places=6)
        # KXBTCD Maker 0.0175 * 10 * 0.5 * 0.5 = 0.04375 -> ceil to $0.05; 1 contract -> $0.01
        self.assertAlmostEqual(kalshi_maker_fee(0.50, 10), 0.05, places=6)
        self.assertAlmostEqual(kalshi_maker_fee(0.50, 1), 0.01, places=6)
        self.assertEqual(kalshi_maker_fee(0.0, 10), 0.0)
        self.assertEqual(kalshi_taker_fee(1.0, 10), 0.0)

    def test_deribit_options_skew_summary(self) -> None:
        summaries = [
            {"instrument_name": "BTC-8DEC26-45000-C", "mark_iv": 80.0, "open_interest": 100.0},
            {"instrument_name": "BTC-8DEC26-45000-P", "mark_iv": 82.0, "open_interest": 120.0},
            {"instrument_name": "BTC-8DEC26-49000-C", "mark_iv": 78.0, "open_interest": 50.0},
            {"instrument_name": "BTC-8DEC26-41000-P", "mark_iv": 95.0, "open_interest": 90.0},
        ]
        surf = parse_deribit_options_surface(summaries, spot=45000.0, now=1796400000.0)
        self.assertIsNotNone(surf)
        assert surf is not None
        self.assertAlmostEqual(surf["atm_iv"], 81.0, places=3)
        self.assertAlmostEqual(surf["skew_25d"], 17.0, places=3)
        self.assertAlmostEqual(surf["put_call_oi_ratio"], 210.0 / 150.0, places=4)

    def test_spot_direction_subset_excludes_strike_distance(self) -> None:
        selected_names = [BTC_FEATURE_NAMES[i] for i in SPOT_DIRECTION_INDICES]
        self.assertNotIn("strike_dist_bps", selected_names)
        self.assertNotIn("dist_vol_1h", selected_names)
        self.assertNotIn("gauss_prob", selected_names)
        self.assertIn("dvol", selected_names)
        self.assertIn("ibit_ret_15m_bps", selected_names)
        self.assertIn("regime_code", selected_names)

    def test_market_residual_vector_ordering_and_logits(self) -> None:
        vec, m_logit = market_residual_vector(0.60, 0.48, 0.52, 0.49, 0.47, 0.45, 100.0, 50.0, 30.0)
        self.assertAlmostEqual(m_logit, 0.0, places=6)
        self.assertEqual(len(vec), 7)
        self.assertGreater(vec[0], 0.0)  # fair_minus_market_logit > 0 when 0.60 > 0.50
        # Verify strict YES/NO anti-symmetry
        vec_flip, m_flip = market_residual_vector(0.40, 0.48, 0.52, 0.51, 0.53, 0.55, 100.0, 50.0, 30.0)
        self.assertAlmostEqual(m_flip, 0.0, places=6)
        self.assertTrue(np.allclose(vec, -vec_flip, atol=1e-9))

    def test_maker_backtest_conservative_fill_vs_unfilled(self) -> None:
        ev = {
            "meta": [
                {
                    "ticker": "KXBTCD-TEST-1",
                    "close_time": 10000,
                    "decision_at": 6400,
                    "remaining_min": 45,
                    "actual_yes": 1,
                    "yb": 0.48,
                    "ya": 0.52,
                    "future_bars": [(6460, 0.48, 0.50, 0.47, 0.51)],  # ask drops to 0.50 -> fills <= 0.51
                },
                {
                    "ticker": "KXBTCD-TEST-2",
                    "close_time": 13600,
                    "decision_at": 10000,
                    "remaining_min": 45,
                    "actual_yes": 0,
                    "yb": 0.48,
                    "ya": 0.52,
                    "future_bars": [(10060, 0.55, 0.58, 0.54, 0.60)],  # runs away -> must NOT fill!
                },
            ],
            "p_settle": np.array([0.60, 0.60]),
            "regimes": np.array([1, 0]),  # TREND, QUIET_CHOP
        }
        # Maker all regimes: only TEST-1 fills (limit ~0.51 -> fills on future ask=0.50 -> wins!)
        res = simulate_policy(ev, prob_key="p_settle", mode="maker", min_edge=0.03, exclude_quiet_chop=False)
        self.assertEqual(res["trades"], 1)
        self.assertEqual(res["wins"], 1)
        self.assertGreater(res["net_pnl_dollars"], 0.0)

        # Regime gate excluding QUIET_CHOP skips second hour in taker mode too
        res_t = simulate_policy(ev, prob_key="p_settle", mode="taker", min_edge=0.03, exclude_quiet_chop=True)
        self.assertEqual(res_t["trades"], 1)
        self.assertEqual(res_t["wins"], 1)

    def test_live_store_causality_and_end_to_end_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = LiveContextStore(tmp_path / "live.sqlite3")
            try:
                cutoff = 1796400000
                with store.db:
                    store.put("okx_perp", "1", cutoff - 10.0, cutoff - 5.0, {"mid": 50010.0, "oi_usd": 1e9, "okx_flow_60s": 0.25})
                    # Future snapshot after cutoff must be invisible at <= cutoff
                    store.put("okx_perp", "2", cutoff + 60.0, cutoff + 60.0, {"mid": 99999.0, "oi_usd": 9e9, "okx_flow_60s": -1.0})
                    store.put("deribit_live", "1", cutoff - 10.0, cutoff - 5.0, {"dvol": 65.0, "funding_1h": 0.0001, "skew_25d": 3.0})
                    store.put("equity_IBIT", "1", cutoff - 100.0, cutoff - 50.0, {"close": 45.0, "ret_15m_bps": 18.0, "ret_60m_bps": 40.0})

                latest_okx = store.latest("okx_perp", float(cutoff), 120.0)
                self.assertIsNotNone(latest_okx)
                assert latest_okx is not None
                self.assertEqual(latest_okx["payload"]["mid"], 50010.0)

                # Build 4500 deterministic 1m candles + tiny synthetic bundle -> verify build_live_btc_vector + score_live_opportunity
                rng = np.random.default_rng(7)
                px = 50000.0
                cb_bars = []
                for i in range(4500):
                    t = cutoff - (4500 - i) * 60
                    ret = float(rng.normal(0.0, 0.0008))
                    nxt = px * np.exp(ret)
                    cb_bars.append((t, px, max(px, nxt) * 1.0002, min(px, nxt) * 0.9998, nxt))
                    px = nxt

                X_syn = rng.normal(0.0, 1.0, size=(300, len(BTC_FEATURE_NAMES)))
                y_syn = (X_syn[:, 0] + rng.normal(0.0, 0.5, size=300) > 0).astype(int)
                w_syn = np.ones(300)
                set_blend = _fit_binary_blend(X_syn, y_syn, w_syn)
                X_dir_syn = X_syn[:, SPOT_DIRECTION_INDICES]
                dir_global = _fit_binary_blend(X_dir_syn, y_syn, w_syn)
                vol_params = _fit_vol_scale(rng.normal(0.0, 1.0, size=300), y_syn, w_syn)
                cal = _fit_platt_by_group(rng.normal(0.0, 1.0, size=200), y_syn[:200], np.full(200, 45), min_n=50)
                bundle = {
                    "vol_params": vol_params,
                    "settle_blend": set_blend,
                    "settle_cal": cal,
                    "dir_global": dir_global,
                    "dir_specialists": {},
                    "spot_dir_cal": cal,
                    "residual_model": {
                        "mean": [0.0] * 7,
                        "scale": [1.0] * 7,
                        "coef": [0.0] * 7,
                        "intercept": 0.0,
                        "strength": 0.5,
                    },
                }
                x_vec = build_live_btc_vector(
                    bundle, cutoff=cutoff, strike=round(px, -2), remaining_min=45.0,
                    cb_bars=cb_bars, live_store=store, research_db=None,
                )
                self.assertEqual(len(x_vec), len(BTC_FEATURE_NAMES))
                self.assertAlmostEqual(x_vec[BTC_FEATURE_NAMES.index("ibit_ret_15m_bps")], 18.0, places=4)
                self.assertAlmostEqual(x_vec[BTC_FEATURE_NAMES.index("dvol")], 65.0, places=4)
                scored = score_live_opportunity(
                    bundle, x_vec, {"ticker": "KXBTCD-SYN", "strike": round(px, -2), "yes_bid": 0.48, "yes_ask": 0.52, "volume": 100.0, "open_interest": 50.0}, 45.0
                )
                self.assertTrue(0.0 < scored["p_fair_yes"] < 1.0)
                self.assertTrue(0.0 < scored["p_spot_up_1h"] < 1.0)
                if scored["maker_available"]:
                    self.assertTrue(0.01 <= scored["maker_limit"] <= 0.99)
                    self.assertGreaterEqual(scored["res_maker_edge_c"], 2.0)
                else:
                    self.assertIsNone(scored["maker_limit"])
                    self.assertIsNone(scored["res_maker_edge_c"])

                # Verify np.clip saturates extreme OOD volatility/dispersion inputs & bundle contains no __main__ refs
                bundle_path = tmp_path / "bundle.joblib"
                joblib.dump(bundle, bundle_path)
                reloaded = joblib.load(bundle_path)
                self.assertNotIn(b"__main__", pickle.dumps(reloaded["settle_blend"]))
                x_mild = np.full((1, len(BTC_FEATURE_NAMES)), 10.0, dtype=float)
                x_extreme = np.full((1, len(BTC_FEATURE_NAMES)), 500.0, dtype=float)
                p_mild = float(reloaded["settle_blend"][0].predict_proba(x_mild)[0, 1])
                p_extreme = float(reloaded["settle_blend"][0].predict_proba(x_extreme)[0, 1])
                self.assertAlmostEqual(p_mild, p_extreme, places=10)

                # Verify stale >300s cross-venue quote in research.sqlite3 is ignored
                res_db = tmp_path / "research.sqlite3"
                rcon = sqlite3.connect(res_db)
                with rcon:
                    rcon.execute("CREATE TABLE samples (source TEXT, available_at REAL, event_at REAL, payload TEXT)")
                    rcon.execute(
                        "INSERT INTO samples VALUES (?, ?, ?, ?)",
                        ("bitstamp_quote", float(cutoff - 10), float(cutoff - 900), '{"mid": 99999.0}'),
                    )
                    rcon.execute(
                        "INSERT INTO samples VALUES (?, ?, ?, ?)",
                        ("bitfinex_quote", float(cutoff - 10), float(cutoff - 60), f'{{"mid": {px}}}'),
                    )
                rcon.close()
                x_res = build_live_btc_vector(
                    reloaded, cutoff=cutoff, strike=round(px, -2), remaining_min=45.0,
                    cb_bars=cb_bars, live_store=store, research_db=res_db,
                )
                self.assertEqual(x_res[BTC_FEATURE_NAMES.index("bs_avail")], 0.0)
                self.assertEqual(x_res[BTC_FEATURE_NAMES.index("bf_avail")], 1.0)
                self.assertAlmostEqual(x_res[BTC_FEATURE_NAMES.index("three_venue_disp_bps")], 0.0, places=4)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
