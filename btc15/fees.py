"""Explicit simulation fees, verified against RH's June 2026 published schedule.

Exchange cost uses the documented one-cent upper bound; account order reviews
remain authoritative. Legacy ledger costs are never retroactively changed.
"""
from decimal import Decimal, ROUND_CEILING
import math

SOURCE = "https://robinhood.com/us/en/support/articles/robinhood-event-contracts/"
GOLD = "robinhood_gold_2026"


def fee_total(price, quantity, profile="fixed", fixed_per_contract=.02):
    if (not isinstance(price, (int, float)) or not math.isfinite(price) or not 0 < price < 1
            or type(quantity) is not int or quantity < 0):
        raise ValueError("A valid price and whole-contract quantity are required")
    if profile == "fixed":
        return float(Decimal(str(fixed_per_contract))*quantity)
    if profile not in (GOLD, "robinhood_standard_2026"):
        raise ValueError("Unknown fee profile")
    p, cent = Decimal(str(price)), Decimal(".01")
    k = Decimal(".05") if profile == GOLD else Decimal(".10")
    commission = min((k*p*(1-p)*quantity).quantize(cent, rounding=ROUND_CEILING), cent*quantity)
    exchange = cent*quantity
    return float(commission+exchange)


def sized_order(price, budget, profile="fixed", fixed_per_contract=.02):
    if not isinstance(budget, (int,float)) or not math.isfinite(budget) or budget <= 0:
        raise ValueError("Budget must be positive")
    fee_total(price, 0, profile, fixed_per_contract)
    def cost(quantity):
        total = Decimal(str(price))*quantity+Decimal(str(fee_total(price, quantity, profile, fixed_per_contract)))
        return float(total.quantize(Decimal(".01"), rounding=ROUND_CEILING))
    low, high = 0, math.floor(budget/price)
    while low < high:
        mid = (low+high+1)//2
        if cost(mid) <= budget:
            low = mid
        else:
            high = mid-1
    return low, cost(low)
