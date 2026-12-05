"""Held-out KXBTCD Taker vs Maker Limit Execution backtest (with stress & daily checks)."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path

import joblib
import numpy as np

from . import ARTIFACT_DIR, kalshi_maker_fee, kalshi_taker_fee
from .features import REGIME_NAMES, REGIME_QUIET


def _summarize_trades(trades: list[dict], total_hours: int) -> dict:
    if not trades:
        return {
            "trades": 0,
            "opportunities_hours": total_hours,
            "wins": 0,
            "win_rate": None,
            "net_pnl_dollars": 0.0,
            "avg_cost_cents": None,
            "avg_net_cents_per_share": None,
            "roi_pct": None,
            "net_excl_best_trade": 0.0,
            "utc_days": 0,
            "positive_days": 0,
        }
    nets = [t["net"] for t in trades]
    costs = [t["cost"] for t in trades]
    wins = sum(t["won"] for t in trades)
    by_day = defaultdict(float)
    for t in trades:
        d = datetime.fromtimestamp(t["close_time"], tz=timezone.utc).strftime("%Y-%m-%d")
        by_day[d] += t["net"]
    tot_net = float(sum(nets))
    tot_cost = float(sum(costs))
    yt = [t for t in trades if t["side"] == "yes"]
    nt = [t for t in trades if t["side"] == "no"]
    return {
        "trades": len(trades),
        "opportunities_hours": total_hours,
        "wins": wins,
        "win_rate": round(wins / len(trades), 4),
        "yes_trades": len(yt),
        "yes_wins": sum(t["won"] for t in yt),
        "no_trades": len(nt),
        "no_wins": sum(t["won"] for t in nt),
        "net_pnl_dollars": round(tot_net, 4),
        "avg_cost_cents": round(float(np.mean(costs)) * 100.0, 2),
        "avg_net_cents_per_share": round((tot_net / len(trades)) * 100.0, 2),
        "roi_pct": round((tot_net / tot_cost) * 100.0, 2) if tot_cost > 0 else None,
        "net_excl_best_trade": round(tot_net - max(nets), 4),
        "utc_days": len(by_day),
        "positive_days": sum(v > 0 for v in by_day.values()),
    }


def simulate_policy(
    ev: dict,
    *,
    prob_key: str = "p_settle",
    mode: str = "taker",
    min_edge: float = 0.03,
    exclude_quiet_chop: bool = False,
    one_per_hour: bool = True,
    adverse_cents: float = 0.0,
    min_ask: float = 0.12,
    max_ask: float = 0.85,
    max_spread: float = 0.05,
) -> dict:
    """Replay held-out KXBTCD trades strictly one causal step ahead."""
    meta = ev["meta"]
    probs = ev[prob_key]
    regs = ev["regimes"]
    total_hours = len({m["close_time"] for m in meta})

    candidates = []
    for i, m in enumerate(meta):
        p_yes = float(probs[i])
        yb, ya = m["yb"], m["ya"]
        if not math.isfinite(p_yes) or yb is None or ya is None:
            continue
        if exclude_quiet_chop and int(regs[i]) == REGIME_QUIET:
            continue
        spread = ya - yb
        if spread < 0 or spread > max_spread:
            continue
        ay = int(m["actual_yes"])
        no_bid = round(1.0 - ya, 4)
        no_ask = round(1.0 - yb, 4)

        for side in ("yes", "no"):
            p_side = p_yes if side == "yes" else (1.0 - p_yes)
            bid = yb if side == "yes" else no_bid
            ask = ya if side == "yes" else no_ask
            if not (min_ask <= ask <= max_ask):
                continue

            if mode == "taker":
                fill_px = round(ask + adverse_cents, 4)
                if fill_px >= 0.99:
                    continue
                fee = kalshi_taker_fee(fill_px, 1)
                edge = p_side - fill_px - fee
                if edge < min_edge:
                    continue
                filled = True
            elif mode == "maker":
                # Post passive limit inside or at best bid: require min_edge after maker fee
                target_px = math.floor((p_side - min_edge - kalshi_maker_fee(bid, 1)) * 100.0) / 100.0
                limit_px = max(bid, min(round(ask - 0.01, 2), target_px))
                limit_px = round(limit_px + adverse_cents, 2)
                if limit_px < min_ask or limit_px > max_ask or limit_px >= ask:
                    continue
                fee = kalshi_maker_fee(limit_px, 1)
                if p_side - limit_px - fee < min_edge:
                    continue
                # Conservative passive fill check over next 1..5m bars
                filled = False
                for _, f_yb, f_ya, f_yl, f_yh in m.get("future_bars", []):
                    if side == "yes":
                        if f_ya <= limit_px + 1e-6 or f_yl < limit_px - 1e-6:
                            filled = True
                            break
                    else:
                        f_na = 1.0 - f_yb
                        f_nl = 1.0 - f_yh
                        if f_na <= limit_px + 1e-6 or f_nl < limit_px - 1e-6:
                            filled = True
                            break
                fill_px = limit_px
            else:
                raise ValueError(f"Unknown execution mode: {mode}")

            if not filled:
                continue
            won = int(ay == 1 if side == "yes" else ay == 0)
            net = (1.0 - fill_px if won else -fill_px) - fee
            candidates.append(
                {
                    "ticker": m["ticker"],
                    "close_time": m["close_time"],
                    "decision_at": m["decision_at"],
                    "rem": m["remaining_min"],
                    "side": side,
                    "regime": int(regs[i]),
                    "cost": fill_px + fee,
                    "net": net,
                    "won": won,
                    "edge": p_side - fill_px - fee,
                }
            )

    candidates.sort(key=lambda t: (t["decision_at"], -t["edge"]))
    if one_per_hour:
        picked = []
        seen_hours = set()
        for t in candidates:
            if t["close_time"] in seen_hours:
                continue
            seen_hours.add(t["close_time"])
            picked.append(t)
    else:
        picked = candidates

    return _summarize_trades(picked, total_hours)


def run_backtest(artifact_dir: Path = ARTIFACT_DIR) -> dict:
    ev = joblib.load(artifact_dir / "held_out_eval.joblib")
    grid = {}
    # Naive bear/bull baselines so any apparent profit is compared transparently against market drift
    meta = ev["meta"]
    total_hours = len({m["close_time"] for m in meta})
    for bname, want_side in [("BASELINE_always_no_59m", "no"), ("BASELINE_always_yes_59m", "yes")]:
        b_trades, seen_h = [], set()
        for m in meta:
            if m["remaining_min"] != 59 or m["yb"] is None or m["ya"] is None or m["close_time"] in seen_h:
                continue
            ask = m["ya"] if want_side == "yes" else round(1.0 - m["yb"], 4)
            if m["ya"] - m["yb"] <= 0.05 and 0.45 <= ask <= 0.72:
                seen_h.add(m["close_time"])
                fee = kalshi_taker_fee(ask, 1)
                won = int(m["actual_yes"] == 1 if want_side == "yes" else m["actual_yes"] == 0)
                b_trades.append({"close_time": m["close_time"], "side": want_side, "cost": ask + fee, "net": ((1.0 - ask if won else -ask) - fee), "won": won})
        grid[bname] = _summarize_trades(b_trades, total_hours)

    for label, kwargs in [
        ("taker_settle_3c_all", dict(prob_key="p_settle", mode="taker", min_edge=0.03, exclude_quiet_chop=False)),
        ("taker_settle_3c_active", dict(prob_key="p_settle", mode="taker", min_edge=0.03, exclude_quiet_chop=True)),
        ("taker_settle_5c_active", dict(prob_key="p_settle", mode="taker", min_edge=0.05, exclude_quiet_chop=True)),
        ("taker_residual_2c_all", dict(prob_key="p_residual", mode="taker", min_edge=0.02, exclude_quiet_chop=False)),
        ("taker_residual_3c_active", dict(prob_key="p_residual", mode="taker", min_edge=0.03, exclude_quiet_chop=True)),
        ("maker_settle_3c_all", dict(prob_key="p_settle", mode="maker", min_edge=0.03, exclude_quiet_chop=False)),
        ("maker_settle_3c_active", dict(prob_key="p_settle", mode="maker", min_edge=0.03, exclude_quiet_chop=True)),
        ("maker_settle_5c_active", dict(prob_key="p_settle", mode="maker", min_edge=0.05, exclude_quiet_chop=True)),
        ("maker_residual_2c_all", dict(prob_key="p_residual", mode="maker", min_edge=0.02, exclude_quiet_chop=False)),
        ("maker_residual_3c_active", dict(prob_key="p_residual", mode="maker", min_edge=0.03, exclude_quiet_chop=True)),
        ("maker_residual_3c_stress1c", dict(prob_key="p_residual", mode="maker", min_edge=0.03, exclude_quiet_chop=True, adverse_cents=0.01)),
    ]:
        grid[label] = simulate_policy(ev, **kwargs)

    out = {"held_out_backtest": grid}
    (artifact_dir / "backtest_report.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2), flush=True)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, default=ARTIFACT_DIR)
    args = parser.parse_args()
    run_backtest(artifact_dir=args.artifact_dir)


if __name__ == "__main__":
    main()
