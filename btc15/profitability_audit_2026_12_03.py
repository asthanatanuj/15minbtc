"""Reproducible profitability investigation across all local BTC15 strategies.

Run from C:\\Users\\prate\\Desktop\\15minbtc on branch research/terminal-backtest:
    .\\.venv\\Scripts\\python.exe -B -m btc15.profitability_audit_2026_12_03

Strictly read-only (?mode=ro) on all SQLite databases.
Never modifies config.json, trial artifacts, live collectors, or btc15/resale_ui.py.
"""
from __future__ import annotations

from bisect import bisect_right
from decimal import Decimal
import json
import math
from pathlib import Path
import sys
import numpy as np
from scipy.stats import binomtest

from .terminal_backtest import (
    BUDGET,
    PROTECTED_FILES,
    _causal_brti_integral,
    _summarize_trades,
    audit_legacy_ledger,
    entry_fee,
    load_official_markets,
    load_quotes_by_ticker,
    open_ro_sqlite,
    sha256_file,
    size_contracts,
)
from .settlement_research import average_moments
from .uncertainty import probabilities, volatility_statistics


def max_drawdown(pnls: list[float]) -> float:
    """Compute maximum peak-to-trough equity drawdown over an ordered trade P&L list."""
    eq = 0.0
    peak = 0.0
    mdd = 0.0
    for x in pnls:
        eq += x
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > mdd:
            mdd = dd
    return round(mdd, 4)


def evaluate_brti_probability(
    brti: np.ndarray,
    vol_cache: dict[int, float | None],
    t: float,
    close_time: int,
    strike: float,
    *,
    mode: str = "brti_avg",
    sd_scale: float = 1.0,
) -> float | None:
    """Causal YES probability at timestamp t using BRTI and 5s adaptive volatility."""
    brti_events = brti[:, 0]
    brti_receipts = brti[:, 1]
    brti_values = brti[:, 2]

    b_hi = int(np.searchsorted(brti_events, t, side="right"))
    b_lo = int(np.searchsorted(brti_events, t - 5.0, side="left"))
    spot = None
    for bi in range(b_hi - 1, b_lo - 1, -1):
        if brti_receipts[bi] <= t:
            spot = float(brti_values[bi])
            break
    if spot is None or spot <= 0:
        return None

    vol_end = (int(t) // 5) * 5 - 5
    if vol_end not in vol_cache:
        v_lo = int(np.searchsorted(brti_events, vol_end - 3602, side="left"))
        v_hi = int(np.searchsorted(brti_events, vol_end, side="right"))
        try:
            stats = volatility_statistics(brti[v_lo:v_hi], vol_end)
            vol_cache[vol_end] = float(stats["adaptive_variance"])
        except ValueError:
            vol_cache[vol_end] = None
    av = vol_cache[vol_end]
    if av is None:
        return None

    rem = float(close_time - t)
    if rem <= 0:
        return None
    sigma = spot * math.sqrt(av) / 10000.0
    if mode == "naive_spot":
        mean, var = spot, sigma * sigma * rem
    elif mode == "brti_avg":
        integ = (
            _causal_brti_integral(
                brti_events, brti_receipts, brti_values, float(close_time - 60), float(t)
            )
            if rem < 60.0
            else None
        )
        if rem < 60.0 and integ is None:
            return None
        mean, var = average_moments(spot, sigma, rem, observed_integral=integ)
    else:
        raise ValueError(f"Unknown mode: {mode}")

    if var <= 0:
        return None
    z = (mean - strike) / math.sqrt(var)
    return float(probabilities(z, "normal", sd_scale))


def replay_window_strategy(
    tickers_chrono: list[str],
    quotes_by_ticker: dict[str, list[dict]],
    official_markets: dict[str, dict],
    brti: np.ndarray,
    vol_cache: dict[int, float | None],
    split_close: int,
    *,
    rem_lo: int,
    rem_hi: int,
    delay_s: int,
    venue: str = "kalshi_direct",
    mode: str = "brti_avg",
    sd_scale: float = 1.0,
    min_prob: float = 0.80,
    min_sig_edge: float = 0.03,
    recheck_min_edge: float | None = None,
    recheck_require_prob: bool = False,
    max_ask: float = 0.90,
    max_spread: float = 0.05,
    budget: Decimal = BUDGET,
) -> dict:
    """Replay one-and-done contract entries in [rem_lo, rem_hi] before close."""
    trades: list[dict] = []
    for tkr in tickers_chrono:
        meta = official_markets[tkr]
        ct = int(meta["close_time"])
        strike = float(meta["strike"])
        ay = int(meta["actual_yes"])
        qlist = quotes_by_ticker[tkr]
        q_ts = [q["ts"] for q in qlist]

        for t in range(ct - rem_hi, ct - rem_lo + 1):
            p_yes = evaluate_brti_probability(
                brti, vol_cache, float(t), ct, strike, mode=mode, sd_scale=sd_scale
            )
            if p_yes is None:
                continue
            qi = bisect_right(q_ts, float(t)) - 1
            if qi < 0 or (t - q_ts[qi]) > 5.0:
                continue
            q = qlist[qi]
            if q["quote_at"] > ct:
                continue

            side = "YES" if p_yes >= 0.5 else "NO"
            prob = p_yes if side == "YES" else (1.0 - p_yes)
            if prob < min_prob:
                continue

            af = q["yes_ask"] if side == "YES" else q["no_ask"]
            bf = q["yes_bid"] if side == "YES" else q["no_bid"]
            if af is None or bf is None or not (0.0 < af < max_ask) or (af - bf) > max_spread or af < bf:
                continue

            ad = Decimal(str(round(af, 2)))
            qty_s = size_contracts(ad, venue, budget=budget)
            if qty_s <= 0:
                continue
            fee_s = float(entry_fee(ad, qty_s, venue) / Decimal(qty_s))
            if (prob - float(ad) - fee_s) < min_sig_edge:
                continue

            fi = bisect_right(q_ts, float(t + delay_s))
            if fi >= len(qlist) or (qlist[fi]["ts"] - (t + delay_s)) > 10.0 or qlist[fi]["quote_at"] > ct:
                continue
            fq = qlist[fi]
            faf = fq["yes_ask"] if side == "YES" else fq["no_ask"]
            fbf = fq["yes_bid"] if side == "YES" else fq["no_bid"]
            if faf is None or fbf is None or not (0.0 < faf < max_ask) or (faf - fbf) > max_spread or faf < fbf:
                continue

            fad = Decimal(str(round(faf, 2)))
            qty = size_contracts(fad, venue, budget=budget)
            if qty <= 0:
                continue
            fee_tot = entry_fee(fad, qty, venue)

            if recheck_min_edge is not None:
                p2y = evaluate_brti_probability(
                    brti, vol_cache, float(fq["ts"]), ct, strike, mode=mode, sd_scale=sd_scale
                )
                if p2y is None:
                    continue
                p2 = p2y if side == "YES" else (1.0 - p2y)
                if recheck_require_prob and p2 < min_prob:
                    continue
                if (p2 - float(fad) - float(fee_tot / Decimal(qty))) < recheck_min_edge:
                    continue

            won = (side == "YES" and ay == 1) or (side == "NO" and ay == 0)
            net = float((Decimal(qty) if won else Decimal("0")) - (Decimal(qty) * fad + fee_tot))
            trades.append(
                {
                    "ticker": tkr,
                    "close_time": ct,
                    "entry_ts": fq["ts"],
                    "ask": float(fad),
                    "won": won,
                    "net": round(net, 4),
                }
            )
            break

    label = f"{mode}|sd={sd_scale:.3f}|{venue}|[{rem_lo},{rem_hi}]|d={delay_s}s|rc={recheck_min_edge}|rp={recheck_require_prob}"
    s = _summarize_trades(trades, label, None)
    h1 = [x["net"] for x in trades if x["close_time"] < split_close]
    h2 = [x["net"] for x in trades if x["close_time"] >= split_close]
    avg_ask = float(np.mean([x["ask"] for x in trades])) if trades else 0.0
    pval = (
        float(binomtest(s["wins"], s["trades"], avg_ask, alternative="greater").pvalue)
        if trades and 0.0 < avg_ask < 1.0
        else 1.0
    )
    s.update(
        {
            "avg_ask": round(avg_ask, 4),
            "binom_p_value": round(pval, 4),
            "max_drawdown": max_drawdown([x["net"] for x in trades]),
            "h1_trades": len(h1),
            "h1_net_pnl": round(sum(h1), 4),
            "h2_trades": len(h2),
            "h2_net_pnl": round(sum(h2), 4),
        }
    )
    return s


def summarize_live_trial(root: Path) -> list[dict]:
    conn = open_ro_sqlite(root / "data" / "uncertainty_trials.sqlite3")
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT policy, model_id, state, COUNT(*) n, "
            "SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) wins, ROUND(SUM(pnl), 4) sum_pnl "
            "FROM trial_entries GROUP BY policy, model_id, state ORDER BY policy, model_id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def main() -> int:
    root = Path.cwd()
    before = {rel: sha256_file(root / rel) for rel in PROTECTED_FILES}

    r_conn = open_ro_sqlite(root / "data" / "research.sqlite3")
    l_conn = open_ro_sqlite(root / "data" / "lead.sqlite3")
    h_conn = open_ro_sqlite(root / "data" / "history.sqlite3")
    if r_conn is None or l_conn is None:
        print("Missing local SQLite databases.", file=sys.stderr)
        return 1

    try:
        quotes, _ = load_quotes_by_ticker(l_conn)
        official = load_official_markets(l_conn, h_conn)
        rows = r_conn.execute(
            "SELECT event_at, available_at, json_extract(payload, '$.value') "
            "FROM samples WHERE source='brti' ORDER BY event_at ASC, available_at ASC"
        ).fetchall()
        brti = np.asarray(rows, dtype=float)
    finally:
        r_conn.close()
        l_conn.close()
        if h_conn is not None:
            h_conn.close()

    tickers_chrono = sorted(
        (
            t
            for t in quotes
            if t in official
            and official[t].get("actual_yes") in (0, 1)
            and official[t].get("strike") is not None
            and official[t]["strike"] > 0
        ),
        key=lambda t: official[t]["close_time"],
    )
    split_close = int(official[tickers_chrono[len(tickers_chrono) // 2]]["close_time"])
    u_model = json.loads((root / "artifacts" / "uncertainty" / "model.json").read_text())
    u_sd = float(u_model["sd_scale"])
    vol_cache: dict[int, float | None] = {}

    standalone_buckets = [
        replay_window_strategy(
            tickers_chrono,
            quotes,
            official,
            brti,
            vol_cache,
            split_close,
            rem_lo=lo,
            rem_hi=hi,
            delay_s=5,
            recheck_min_edge=None,
        )
        for lo, hi in [
            (15, 45),
            (30, 60),
            (45, 75),
            (60, 90),
            (75, 105),
            (90, 120),
            (120, 150),
            (150, 180),
            (180, 240),
        ]
    ]

    ab_and_candidates = []
    for mode in ("brti_avg", "naive_spot"):
        for d in (2, 5):
            for rc_edge, rc_prob in [(None, False), (0.00, False), (0.03, False), (0.03, True)]:
                ab_and_candidates.append(
                    replay_window_strategy(
                        tickers_chrono,
                        quotes,
                        official,
                        brti,
                        vol_cache,
                        split_close,
                        rem_lo=30,
                        rem_hi=90,
                        delay_s=d,
                        mode=mode,
                        sd_scale=1.0,
                        recheck_min_edge=rc_edge,
                        recheck_require_prob=rc_prob,
                    )
                )

    venue_comparison = []
    for sd in (1.0, u_sd):
        for rc_edge in (None, 0.03):
            for venue in ("polymarket_us_api_promo", "kalshi_direct", "polymarket_us_api_base", "robinhood_gold"):
                venue_comparison.append(
                    replay_window_strategy(
                        tickers_chrono,
                        quotes,
                        official,
                        brti,
                        vol_cache,
                        split_close,
                        rem_lo=30,
                        rem_hi=90,
                        delay_s=5,
                        venue=venue,
                        mode="brti_avg",
                        sd_scale=sd,
                        recheck_min_edge=rc_edge,
                        recheck_require_prob=False,
                    )
                )

    after = {rel: sha256_file(root / rel) for rel in PROTECTED_FILES}
    if before != after:
        print("ERROR: Protected file hash changed!", file=sys.stderr)
        return 1

    report = {
        "eligible_tickers": len(tickers_chrono),
        "split_close_time": split_close,
        "uncertainty_sd_scale": u_sd,
        "live_trial_entries": summarize_live_trial(root),
        "legacy_ledger": audit_legacy_ledger(root),
        "standalone_30s_buckets_d5": standalone_buckets,
        "ab_and_candidates_30_90": ab_and_candidates,
        "venue_comparison_30_90_d5": venue_comparison,
        "protected_files_unchanged": True,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
