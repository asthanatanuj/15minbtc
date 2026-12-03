"""Presentation state for estimated Yes/No probabilities."""

import math


def signal_side(p_yes: float, threshold: float = .8) -> str | None:
    if not math.isfinite(p_yes) or not 0 <= p_yes <= 1 or not .5 < threshold < 1:
        raise ValueError("Invalid probability or threshold")
    if p_yes >= threshold:
        return "yes"
    if 1 - p_yes >= threshold:
        return "no"
    return None
