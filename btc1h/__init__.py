"""Dedicated 1-hour BTC (`KXBTCD`) directional, multi-asset, and maker-execution package."""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "btc1h"
ARTIFACT_DIR = ROOT / "artifacts" / "btc1h"
CENT = Decimal("0.01")


def kalshi_taker_fee(price: float, qty: int = 1) -> float:
    """Exact Decimal cent-rounded Kalshi taker fee: ceil(0.07 * qty * P * (1 - P))."""
    if qty <= 0 or not (0.0 < price < 1.0) or not math.isfinite(price):
        return 0.0
    p = Decimal(str(round(price, 4)))
    raw = Decimal("0.07") * Decimal(qty) * p * (Decimal("1") - p)
    return float(raw.quantize(CENT, rounding=ROUND_CEILING))


def kalshi_maker_fee(price: float, qty: int = 1) -> float:
    """Exact Decimal cent-rounded KXBTCD maker fee: ceil(0.0175 * qty * P * (1 - P))."""
    if qty <= 0 or not (0.0 < price < 1.0) or not math.isfinite(price):
        return 0.0
    p = Decimal(str(round(price, 4)))
    raw = Decimal("0.0175") * Decimal(qty) * p * (Decimal("1") - p)
    return float(raw.quantize(CENT, rounding=ROUND_CEILING))
