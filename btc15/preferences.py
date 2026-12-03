"""Validated local preferences; changes affect future simulated entries."""

from dataclasses import asdict, replace
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from .model import write_json
from .paper import Settings


def entry_budget(value) -> float:
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
        if not amount.is_finite() or not Decimal(".01") <= amount <= Decimal("1000000"):
            raise ValueError("Entry budget must be $0.01–$1,000,000")
        if amount != amount.quantize(Decimal(".01")):
            raise ValueError("Entry budget can have at most two decimal places")
        return float(amount)
    except (InvalidOperation, TypeError):
        raise ValueError("Enter a valid dollar amount") from None


def save_budget(path: Path, current: Settings, value) -> Settings:
    amount = entry_budget(value)
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else asdict(current)
    raw["max_spend_per_trade"] = amount
    Settings(**raw)
    write_json(path, raw)
    return replace(current, max_spend_per_trade=amount)
