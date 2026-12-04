import unittest
import numpy as np

from btc15.profitability_audit_2026_12_03 import (
    evaluate_brti_probability,
    max_drawdown,
)


class ProfitabilityAuditTests(unittest.TestCase):
    def test_max_drawdown_calculation(self):
        self.assertEqual(max_drawdown([2.0, -5.0, -3.0, 10.0, -1.0]), 8.0)
        self.assertEqual(max_drawdown([1.0, 2.0, 3.0]), 0.0)

    def test_brti_avg_vs_naive_spot_variance_collapse(self):
        base = 1796000000.0
        # Build 730 5s-spaced BRTI points (3650s) with gentle oscillation so adaptive_variance > 0
        rows = []
        for i in range(730):
            ev = base + i * 5.0
            px = 60000.0 + (20.0 if i % 2 == 0 else -20.0)
            rows.append([ev, ev + 0.1, px])
        # Anchor spot slightly above strike=60010 at t=close-75
        close_time = int(base + 729 * 5 + 75)
        t = close_time - 75.0
        rows.append([t - 1.0, t - 0.5, 60025.0])
        brti = np.asarray(sorted(rows, key=lambda r: r[0]), dtype=float)

        p_avg = evaluate_brti_probability(brti, {}, t, close_time, 60010.0, mode="brti_avg")
        p_spot = evaluate_brti_probability(brti, {}, t, close_time, 60010.0, mode="naive_spot")
        self.assertIsNotNone(p_avg)
        self.assertIsNotNone(p_spot)
        # Because brti_avg has smaller remaining variance (tau - 2h/3 < tau), ITM probability is higher.
        self.assertGreater(p_avg, p_spot)

    def test_causal_receipt_blocks_future_brti(self):
        base = 1796000000.0
        rows = [[base + i * 5.0, base + i * 5.0 + 0.1, 60000.0 + (i % 2) * 10.0] for i in range(732)]
        t = base + 731 * 5 + 1.0
        # Inject future-received spike at event_at <= t but receipt > t
        rows.append([t - 0.5, t + 5.0, 70000.0])
        brti = np.asarray(sorted(rows, key=lambda r: r[0]), dtype=float)
        p = evaluate_brti_probability(brti, {}, t, int(t + 75), 60005.0, mode="brti_avg")
        self.assertIsNotNone(p)
        self.assertLess(p, 0.99)


if __name__ == "__main__":
    unittest.main()
