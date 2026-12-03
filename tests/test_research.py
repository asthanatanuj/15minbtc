from __future__ import annotations

import csv
import json
import math
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from btc15.data import Candle, iso, market_window
from btc15.features import FEATURE_NAMES, LOOKBACK_SECONDS, Dataset, build_dataset, make_features
from btc15.model import chronological_split, load_model, predict, train


def candles_before(cutoff: int) -> dict[int, Candle]:
    result = {}
    for i, t in enumerate(range(cutoff - LOOKBACK_SECONDS, cutoff, 60)):
        price = 60000 + i * 2 + math.sin(i) * 3
        result[t] = Candle(t, price - 1, price + 3, price - 3, price, i + 1)
    return result


def reference_market(end: int, result: str = "yes") -> dict:
    return {"ticker": f"KXBTC15M-TEST-{end}", "open_time": iso(end - 900),
            "close_time": iso(end), "floor_strike": 60000,
            "expected_expiration_time": iso(end + 300),
            "strike_type": "greater_or_equal", "result": result,
            "status": "finalized",
            "rules_primary": "CF Benchmarks BRTI simple average of the sixty seconds"}


class CausalFeaturesTests(unittest.TestCase):
    def test_future_and_open_candle_cannot_change_features(self):
        cutoff = 7200
        bars = candles_before(cutoff)
        expected = make_features(bars, cutoff, 60000)
        for t in range(cutoff, cutoff + 3600, 60):
            bars[t] = Candle(t, 1000000, 1000001, 999999, 1000000, 1000000)
        np.testing.assert_array_equal(expected, make_features(bars, cutoff, 60000))
        self.assertAlmostEqual(expected[0], math.log(bars[cutoff - 60].close / 60000) * 10000)

    def test_missing_minutes_are_rejected(self):
        bars = candles_before(7200)
        del bars[7140]
        with self.assertRaisesRegex(ValueError, "Missing"):
            make_features(bars, 7200, 60000)

    def test_uses_official_outcome_instead_of_candle_direction(self):
        end = 7500
        market = reference_market(end, "no")
        ds = build_dataset([market], candles_before(end - 300), 300)
        self.assertEqual(ds.y.tolist(), [0])
        self.assertGreater(ds.X[0, 0], 0)

    def test_close_time_is_distinct_from_payout_time(self):
        market = reference_market(7500)
        self.assertEqual(market_window(market)[1], 7500)
        market["strike_type"] = "greater"
        with self.assertRaises(ValueError):
            market_window(market)

    def test_unrecognized_settlement_rule_is_rejected(self):
        market = reference_market(7500)
        market["rules_primary"] = "Use another source"
        with self.assertRaisesRegex(ValueError, "settlement"):
            market_window(market)

    def test_provisional_and_duplicate_outcomes_are_excluded(self):
        end = 7500
        final = reference_market(end)
        provisional = {**final, "is_provisional": True}
        ds = build_dataset([provisional, final, final], candles_before(end - 300), 300)
        self.assertEqual(len(ds.y), 1)
        self.assertEqual(ds.skipped, 2)


class TrainingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rng = np.random.default_rng(17)
        X = rng.normal(size=(1000, len(FEATURE_NAMES)))
        p = 1 / (1 + np.exp(-2 * X[:, 0]))
        y = (rng.random(1000) < p).astype(int)
        cutoffs = 1767225600 + np.arange(1000) * 900
        cls.dataset = Dataset(X, y, cutoffs, cutoffs + 300, [str(i) for i in range(1000)], remaining_seconds=300)

    def test_purged_chronological_partitions(self):
        tr, ca, te = chronological_split(self.dataset)
        self.assertLess(self.dataset.ends[tr[-1]], self.dataset.cutoffs[ca[0]] - LOOKBACK_SECONDS)
        self.assertLess(self.dataset.ends[ca[-1]], self.dataset.cutoffs[te[0]] - LOOKBACK_SECONDS)
        self.assertFalse(set(tr) & set(ca))
        self.assertFalse(set(ca) & set(te))

    def test_saved_inference_matches_held_out_predictions(self):
        # Keep temporary artifacts inside a verified, task-owned workspace path.
        root = Path(__file__).resolve().parents[1] / "data/test-temp"
        root.mkdir(parents=True, exist_ok=True)
        temp = Path(tempfile.mkdtemp(prefix="model-", dir=root))
        try:
            model = train(self.dataset, temp, synthetic=True)
            loaded = load_model(temp / "model.json")
            self.assertEqual(loaded["decision_seconds_before_close"], 300)
            with self.assertRaisesRegex(ValueError, "horizon"):
                load_model(temp / "model.json", 480)
            with (temp / "held_out_predictions.csv").open(newline="", encoding="utf-8") as file:
                for row in csv.DictReader(file):
                    index = int(row["ticker"])
                    self.assertAlmostEqual(predict(loaded, self.dataset.X[index]),
                                           float(row["predicted_p_yes"]), places=12)
            self.assertTrue(model["synthetic"])
            payload = json.loads((temp / "model.json").read_text(encoding="utf-8"))
            payload["calibration_intercept"] += 1
            (temp / "model.json").write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "checksum"):
                load_model(temp / "model.json")
        finally:
            if not temp.resolve().is_relative_to(root.resolve()):
                raise RuntimeError("Refusing to clean up outside test workspace")
            shutil.rmtree(temp)


if __name__ == "__main__":
    unittest.main()
