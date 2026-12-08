"""Unified causal 1-hour multi-venue, derivatives, options-IV, macro & chart feature engine.

Identical BTC_FEATURE_NAMES schema is produced from both HistoricalDataStore
(for purged multi-month training/backtesting) and live snapshots.
Every input strictly enforces available_at <= decision_ts (zero lookahead).
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3

import numpy as np
from scipy.special import ndtr

from . import ROOT
from .history_loader import DB_PATH as HISTORY_DB_PATH, open_ro

REGIME_QUIET = 0
REGIME_TREND = 1
REGIME_REVERT = 2
REGIME_NAMES = {REGIME_QUIET: "QUIET_CHOP", REGIME_TREND: "TREND_BREAKOUT", REGIME_REVERT: "RANGE_REVERT"}

BTC_FEATURE_NAMES: tuple[str, ...] = (
    # Horizon & moneyness (8)
    "remaining_min",
    "sqrt_rem",
    "strike_dist_bps",
    "dist_vol_1h",
    "dist_dvol",
    "gauss_prob",
    "dvol_gauss_prob",
    "nearest_round_100_bps",
    # Multi-timeframe returns & realized vol (14)
    "ret_5m_bps",
    "ret_15m_bps",
    "ret_60m_bps",
    "ret_240m_bps",
    "ret_1440m_bps",
    "ret_4320m_bps",
    "ret_60m_vol",
    "ret_240m_vol",
    "rvol_15m_1m_bps",
    "rvol_60m_1m_bps",
    "rvol_240m_1m_bps",
    "rvol_1440m_1m_bps",
    "vol_ratio_15m_60m",
    "vol_ratio_60m_24h",
    # Chart structure: EMA stack, RSI, Bollinger, trend efficiency, S/R, wicks, streaks (18)
    "ema_align_1h",
    "dist_ema21_1h_bps",
    "dist_ema50_1h_bps",
    "dist_ema200_1h_bps",
    "ema_align_4h",
    "rsi_15m",
    "rsi_1h",
    "rsi_4h",
    "bb_z_15m",
    "bb_z_1h",
    "trend_eff_1h",
    "trend_eff_4h",
    "trend_eff_12h",
    "sr_24h_dist_sup_bps",
    "sr_24h_dist_res_bps",
    "wick_rejection_1h",
    "body_frac_1h",
    "streak_1h",
    "prev_1h_ret_bps",
    "regime_code",
    # Cross-venue Spot (Bitstamp + Bitfinex) (6)
    "bs_avail",
    "bs_basis_bps",
    "bs_lead_ret_5m_bps",
    "bf_avail",
    "bf_basis_bps",
    "three_venue_disp_bps",
    # Derivatives & Options IV (18)
    "dvol_avail",
    "dvol",
    "dvol_chg_1h",
    "dvol_chg_24h",
    "dvol_minus_rvol",
    "deribit_fund_avail",
    "deribit_funding_1h_bps",
    "okx_avail",
    "okx_basis_bps",
    "okx_ret_1h_minus_cb_bps",
    "okx_oi_chg_1h_pct",
    "okx_taker_imb_1h",
    "okx_ls_ratio",
    "bin_avail",
    "bin_oi_chg_15m_pct",
    "bin_oi_chg_1h_pct",
    "bin_top_ls",
    "bin_taker_ls",
    # Equities / ETFs / Dollar / Macro / Time (18)
    "us_market_open",
    "ibit_avail",
    "ibit_ret_15m_bps",
    "ibit_ret_60m_bps",
    "qqq_avail",
    "qqq_ret_15m_bps",
    "qqq_ret_60m_bps",
    "spy_avail",
    "spy_ret_15m_bps",
    "spy_ret_60m_bps",
    "mstr_avail",
    "mstr_ret_15m_bps",
    "dxy_avail",
    "dxy_ret_60m_bps",
    "news_count_60m",
    "news_macro_count",
    "utc_sin",
    "utc_cos",
)

# Directional subset removes strike-specific features so spot-direction models learn pure BTC direction
SPOT_DIRECTION_EXCLUDE = frozenset({
    "strike_dist_bps",
    "dist_vol_1h",
    "dist_dvol",
    "gauss_prob",
    "dvol_gauss_prob",
})
SPOT_DIRECTION_INDICES: list[int] = [
    i for i, name in enumerate(BTC_FEATURE_NAMES) if name not in SPOT_DIRECTION_EXCLUDE
]

# Strictly YES/NO-symmetric residual features (cannot encode macro bull/bear intercept bias)
MARKET_FEATURE_NAMES: tuple[str, ...] = (
    "fair_minus_market_logit",
    "diff_x_rem",
    "diff_x_tail",
    "diff_x_spread",
    "mid_chg_1m_cents",
    "mid_chg_5m_cents",
    "mid_chg_15m_cents",
)


def _ema_last(values: np.ndarray, span: int) -> float:
    if len(values) == 0:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    val = float(values[0])
    for x in values[1:]:
        val = alpha * float(x) + (1.0 - alpha) * val
    return val


def _wilder_rsi_last(closes: np.ndarray, period: int = 14) -> float:
    if len(closes) < 3:
        return 0.0
    diff = np.diff(closes)
    gain = np.maximum(diff, 0.0)
    loss = np.maximum(-diff, 0.0)
    a = 1.0 / period
    ag = float(gain[0])
    al = float(loss[0])
    for g, l in zip(gain[1:], loss[1:]):
        ag = a * float(g) + (1.0 - a) * ag
        al = a * float(l) + (1.0 - a) * al
    if al <= 1e-12:
        return 50.0 if ag > 0 else 0.0
    rsi = 100.0 - 100.0 / (1.0 + ag / al)
    return rsi - 50.0


def _clip_prob(p: float) -> float:
    return min(max(float(p), 1e-6), 1.0 - 1e-6)


@dataclass
class _Series:
    times: np.ndarray
    values: np.ndarray

    def at_or_before(self, ts: int, max_age: int | None = None) -> tuple[int, np.ndarray] | None:
        idx = int(bisect_right(self.times, ts)) - 1
        if idx < 0:
            return None
        t = int(self.times[idx])
        if max_age is not None and ts - t > max_age:
            return None
        return t, self.values[idx]


class HistoricalFeatureContext:
    """In-memory, O(log N) causal feature evaluator across multi-month SQLite archives."""

    def __init__(self, history_db: Path = HISTORY_DB_PATH, root: Path = ROOT):
        self.root = root
        self.history_db = history_db

        # 1. Load Coinbase 1m candles (primary BTC series)
        con_cb = open_ro(root / "data/history.sqlite3")
        cb_rows = con_cb.execute("SELECT time, open, high, low, close, volume FROM candles ORDER BY time ASC").fetchall()
        con_cb.close()
        self.cb_t = np.array([int(r[0]) for r in cb_rows], dtype=np.int64)
        self.cb_o = np.array([float(r[1]) for r in cb_rows], dtype=float)
        self.cb_h = np.array([float(r[2]) for r in cb_rows], dtype=float)
        self.cb_l = np.array([float(r[3]) for r in cb_rows], dtype=float)
        self.cb_c = np.array([float(r[4]) for r in cb_rows], dtype=float)
        self.cb_v = np.array([float(r[5]) for r in cb_rows], dtype=float)
        self.cb_gaps = np.r_[0, np.cumsum(np.diff(self.cb_t) != 60)]

        # 2. Load Bitstamp & Bitfinex 1m close maps
        self.bs = self._load_candle_series(root / "data/bitstamp.sqlite3")
        self.bf = self._load_candle_series(root / "data/bitfinex.sqlite3")

        # 3. Load 1h historical derivatives + equities from kxbtcd_history.sqlite3
        hcon = open_ro(history_db)
        dv = hcon.execute("SELECT available_at, close FROM deribit_dvol ORDER BY available_at ASC").fetchall()
        self.dvol = _Series(np.array([int(r[0]) for r in dv], dtype=np.int64), np.array([[float(r[1])] for r in dv]))

        df = hcon.execute("SELECT timestamp, interest_1h FROM deribit_funding ORDER BY timestamp ASC").fetchall()
        self.deribit_fund = _Series(np.array([int(r[0]) for r in df], dtype=np.int64), np.array([[float(r[1])] for r in df]))

        okx1h = hcon.execute("SELECT available_at, close, vol_usd FROM okx_candles WHERE bar_size='1H' ORDER BY available_at ASC").fetchall()
        self.okx_1h = _Series(np.array([int(r[0]) for r in okx1h], dtype=np.int64), np.array([[float(r[1]), float(r[2] or 0.0)] for r in okx1h]))
        okx5m = hcon.execute("SELECT available_at, close, vol_usd FROM okx_candles WHERE bar_size='5m' ORDER BY available_at ASC").fetchall()
        self.okx_5m = _Series(np.array([int(r[0]) for r in okx5m], dtype=np.int64), np.array([[float(r[1]), float(r[2] or 0.0)] for r in okx5m]))

        ork = hcon.execute("SELECT available_at, oi_usd, ls_ratio, taker_buy_usd, taker_sell_usd FROM okx_rubik ORDER BY available_at ASC").fetchall()
        self.okx_rubik = _Series(
            np.array([int(r[0]) for r in ork], dtype=np.int64),
            np.array([[float(r[1] or np.nan), float(r[2] or np.nan), float(r[3] or np.nan), float(r[4] or np.nan)] for r in ork]),
        )

        bm = hcon.execute("SELECT create_time, open_interest, top_ls_ratio, taker_ls_vol_ratio FROM binance_metrics ORDER BY create_time ASC").fetchall()
        self.bin_m = _Series(
            np.array([int(r[0]) for r in bm], dtype=np.int64),
            np.array([[float(r[1] or np.nan), float(r[2] or np.nan), float(r[3] or np.nan)] for r in bm]),
        )

        self.equities: dict[str, _Series] = {}
        for sym in ("IBIT", "QQQ", "SPY", "MSTR", "DX-Y.NYB"):
            eqr = hcon.execute(
                "SELECT available_at, close FROM equity_bars WHERE symbol=? AND interval='5m' ORDER BY available_at ASC",
                (sym,),
            ).fetchall()
            self.equities[sym] = _Series(
                np.array([int(r[0]) for r in eqr], dtype=np.int64),
                np.array([[float(r[1])] for r in eqr]),
            )
        hcon.close()

        # 4. Load news_coindesk / news_fed from research.sqlite3 if present
        self.news_times = np.array([], dtype=np.int64)
        self.news_macro = np.array([], dtype=np.int8)
        rdb_path = root / "data/research.sqlite3"
        if rdb_path.exists():
            rcon = open_ro(rdb_path)
            nrows = rcon.execute(
                "SELECT available_at, payload FROM samples WHERE source IN ('news_coindesk', 'news_fed') ORDER BY available_at ASC"
            ).fetchall()
            rcon.close()
            if nrows:
                self.news_times = np.array([int(float(r[0])) for r in nrows], dtype=np.int64)
                macros = []
                for _, p in nrows:
                    try:
                        topics = json.loads(p).get("topics", [])
                    except Exception:
                        topics = []
                    macros.append(1 if "macro" in topics or "etf" in topics else 0)
                self.news_macro = np.array(macros, dtype=np.int8)

    @staticmethod
    def _load_candle_series(db_path: Path) -> _Series:
        if not db_path.exists():
            return _Series(np.array([], dtype=np.int64), np.zeros((0, 1)))
        con = open_ro(db_path)
        rows = con.execute("SELECT time, close FROM candles ORDER BY time ASC").fetchall()
        con.close()
        return _Series(np.array([int(r[0]) for r in rows], dtype=np.int64), np.array([[float(r[1])] for r in rows]))

    def btc_features(self, cutoff: int, strike: float, remaining_min: float) -> np.ndarray | None:
        """Compute BTC_FEATURE_NAMES strictly using data available at <= cutoff."""
        if cutoff % 60 or not math.isfinite(strike) or strike <= 0 or remaining_min <= 0:
            return None
        # Need at least 200 completed 1h candles (~8.5 days = 12000 1m bars) ideally, minimum 4320m (3d)
        end_i = int(bisect_right(self.cb_t, cutoff - 60))
        if end_i < 4320 or self.cb_t[end_i - 1] != cutoff - 60:
            return None
        win_start = max(0, end_i - 12500)
        # Ensure recent 24h (1440m) has zero gaps
        if end_i - 1440 < 0 or self.cb_gaps[end_i - 1] != self.cb_gaps[end_i - 1440]:
            return None

        c_arr = self.cb_c[win_start:end_i]
        o_arr = self.cb_o[win_start:end_i]
        h_arr = self.cb_h[win_start:end_i]
        l_arr = self.cb_l[win_start:end_i]
        spot = float(c_arr[-1])
        if spot <= 0:
            return None

        # Multi-horizon returns & realized volatility (per-1m log std in bps)
        ret_1m = np.diff(np.log(c_arr[-1445:]))
        rvol_15 = max(float(np.std(ret_1m[-15:])) * 10000.0, 0.05)
        rvol_60 = max(float(np.std(ret_1m[-60:])) * 10000.0, 0.05)
        rvol_240 = max(float(np.std(ret_1m[-240:])) * 10000.0, 0.05)
        rvol_1440 = max(float(np.std(ret_1m[-1440:])) * 10000.0, 0.05)
        vol_ratio_15_60 = rvol_15 / rvol_60
        vol_ratio_60_24h = rvol_60 / rvol_1440

        def r_bps(mins: int) -> float:
            if len(c_arr) <= mins:
                return 0.0
            return math.log(spot / float(c_arr[-1 - mins])) * 10000.0

        ret_5 = r_bps(5)
        ret_15 = r_bps(15)
        ret_60 = r_bps(60)
        ret_240 = r_bps(240)
        ret_1440 = r_bps(1440)
        ret_4320 = r_bps(4320)

        strike_dist_bps = math.log(spot / strike) * 10000.0
        sqrt_rem = math.sqrt(remaining_min)
        dist_vol_1h = strike_dist_bps / (rvol_60 * sqrt_rem)
        gauss_prob = float(ndtr(dist_vol_1h))

        nearest_round = round(spot / 100.0) * 100.0
        nearest_round_bps = (spot - nearest_round) / spot * 10000.0

        # Deribit DVOL (causal available_at <= cutoff)
        dv_hit = self.dvol.at_or_before(cutoff, max_age=7200)
        if dv_hit is not None:
            dvol_avail = 1.0
            dvol = float(dv_hit[1][0])
            dv_1h = self.dvol.at_or_before(cutoff - 3600, max_age=7200)
            dv_24h = self.dvol.at_or_before(cutoff - 86400, max_age=7200)
            dvol_chg_1h = dvol - float(dv_1h[1][0]) if dv_1h else 0.0
            dvol_chg_24h = dvol - float(dv_24h[1][0]) if dv_24h else 0.0
            dvol_1m_bps = max((dvol / 100.0) / math.sqrt(525960.0) * 10000.0, 0.05)
            rvol_ann_pct = rvol_60 / 10000.0 * math.sqrt(525960.0) * 100.0
            dvol_minus_rvol = dvol - rvol_ann_pct
        else:
            dvol_avail, dvol, dvol_chg_1h, dvol_chg_24h, dvol_minus_rvol = 0.0, 0.0, 0.0, 0.0, 0.0
            dvol_1m_bps = rvol_60

        dist_dvol = strike_dist_bps / (dvol_1m_bps * sqrt_rem)
        dvol_gauss_prob = float(ndtr(dist_dvol))

        # Construct aligned completed 15m, 1h, and 4h chart bars ending <= cutoff
        # Using non-overlapping trailing chunks anchored at cutoff
        n15 = len(c_arr) // 15
        c15 = c_arr[len(c_arr) - n15 * 15 :].reshape(n15, 15)[:, -1]

        n1h = len(c_arr) // 60
        m_tail = n1h * 60
        bars_1h_o = o_arr[-m_tail:].reshape(n1h, 60)[:, 0]
        bars_1h_h = h_arr[-m_tail:].reshape(n1h, 60).max(axis=1)
        bars_1h_l = l_arr[-m_tail:].reshape(n1h, 60).min(axis=1)
        bars_1h_c = c_arr[-m_tail:].reshape(n1h, 60)[:, -1]

        ema9 = _ema_last(bars_1h_c[-60:], 9)
        ema21 = _ema_last(bars_1h_c[-100:], 21)
        ema50 = _ema_last(bars_1h_c[-150:], 50)
        ema200 = _ema_last(bars_1h_c, min(200, len(bars_1h_c)))
        align_bits = (1.0 if ema9 > ema21 else -1.0) + (1.0 if ema21 > ema50 else -1.0) + (1.0 if ema50 > ema200 else -1.0)
        ema_align_1h = align_bits / 3.0
        dist_ema21 = math.log(spot / max(ema21, 1e-6)) * 10000.0
        dist_ema50 = math.log(spot / max(ema50, 1e-6)) * 10000.0
        dist_ema200 = math.log(spot / max(ema200, 1e-6)) * 10000.0

        n4h = n1h // 4
        if n4h >= 20:
            c4h = bars_1h_c[n1h - n4h * 4 :].reshape(n4h, 4)[:, -1]
            e4_9 = _ema_last(c4h, 9)
            e4_21 = _ema_last(c4h, 21)
            e4_50 = _ema_last(c4h, min(50, len(c4h)))
            ema_align_4h = ((1.0 if e4_9 > e4_21 else -1.0) + (1.0 if e4_21 > e4_50 else -1.0)) / 2.0
            rsi_4h = _wilder_rsi_last(c4h[-30:], 14)
        else:
            ema_align_4h, rsi_4h = 0.0, 0.0

        rsi_15m = _wilder_rsi_last(c15[-40:], 14)
        rsi_1h = _wilder_rsi_last(bars_1h_c[-40:], 14)

        def bb_z(closes: np.ndarray) -> float:
            seg = closes[-20:]
            sd = float(np.std(seg))
            return float((seg[-1] - np.mean(seg)) / sd) if sd > 1e-9 else 0.0

        bb_z_15m = bb_z(c15)
        bb_z_1h = bb_z(bars_1h_c)

        def eff(rets: np.ndarray) -> float:
            den = float(np.abs(rets).sum())
            return abs(float(rets.sum())) / den if den > 1e-12 else 0.0

        eff_1h = eff(ret_1m[-60:])
        eff_4h = eff(ret_1m[-240:])
        eff_12h = eff(ret_1m[-720:])

        # 24h Swing S/R excluding latest 2h so level is established prior support/resistance
        if n1h >= 24:
            old_low = float(bars_1h_l[-24:-2].min())
            old_high = float(bars_1h_h[-24:-2].max())
            sr_sup_bps = max(math.log(spot / old_low) * 10000.0, -500.0)
            sr_res_bps = max(math.log(old_high / spot) * 10000.0, -500.0)
        else:
            sr_sup_bps, sr_res_bps = 0.0, 0.0

        # Latest 1h candle anatomy & streak
        last_o, last_h, last_l, last_c = float(bars_1h_o[-1]), float(bars_1h_h[-1]), float(bars_1h_l[-1]), float(bars_1h_c[-1])
        span_1h = max(last_h - last_l, 1e-6)
        upper_wick = last_h - max(last_o, last_c)
        lower_wick = min(last_o, last_c) - last_l
        wick_rej = (lower_wick - upper_wick) / span_1h
        body_frac = (last_c - last_o) / span_1h
        prev_1h_ret = math.log(last_c / max(last_o, 1e-6)) * 10000.0

        streak = 0
        for o_i, c_i in zip(reversed(bars_1h_o[-6:]), reversed(bars_1h_c[-6:])):
            sign = 1 if c_i >= o_i else -1
            if streak == 0:
                streak = sign
            elif (streak > 0 and sign > 0) or (streak < 0 and sign < 0):
                streak += sign
            else:
                break

        ret_60_vol = ret_60 / (rvol_60 * math.sqrt(60.0))
        ret_240_vol = ret_240 / (rvol_240 * math.sqrt(240.0))

        # Regime code calibrated to 1m return efficiency scales (~0.06-0.25) and 1h EMA stack
        if vol_ratio_60_24h < 0.80 and eff_4h < 0.12:
            regime = float(REGIME_QUIET)
        elif abs(ema_align_1h) >= 0.65 and eff_4h >= 0.13 and abs(ret_240_vol) >= 0.75:
            regime = float(REGIME_TREND)
        else:
            regime = float(REGIME_REVERT)

        # Cross-venue Spot (Bitstamp / Bitfinex)
        bs_hit = self.bs.at_or_before(cutoff - 60, max_age=300)
        if bs_hit is not None:
            bs_px = float(bs_hit[1][0])
            bs_avail = 1.0
            bs_basis = math.log(bs_px / spot) * 10000.0
            bs_prev = self.bs.at_or_before(cutoff - 360, max_age=300)
            bs_lead_5 = (math.log(bs_px / float(bs_prev[1][0])) * 10000.0 - ret_5) if bs_prev else 0.0
        else:
            bs_avail, bs_px, bs_basis, bs_lead_5 = 0.0, spot, 0.0, 0.0

        bf_hit = self.bf.at_or_before(cutoff - 60, max_age=300)
        if bf_hit is not None:
            bf_px = float(bf_hit[1][0])
            bf_avail = 1.0
            bf_basis = math.log(bf_px / spot) * 10000.0
        else:
            bf_avail, bf_px, bf_basis = 0.0, spot, 0.0

        venues = [spot] + ([bs_px] if bs_avail else []) + ([bf_px] if bf_avail else [])
        three_disp = math.log(max(venues) / min(venues)) * 10000.0 if len(venues) >= 2 else 0.0

        # Deribit Funding
        df_hit = self.deribit_fund.at_or_before(cutoff, max_age=7200)
        df_avail = 1.0 if df_hit is not None else 0.0
        df_1h_bps = float(df_hit[1][0]) * 10000.0 if df_hit is not None else 0.0

        # OKX Perp & Rubik
        okx_hit = self.okx_5m.at_or_before(cutoff, max_age=900)
        if okx_hit is None:
            okx_hit = self.okx_1h.at_or_before(cutoff, max_age=7200)
        if okx_hit is not None:
            okx_px = float(okx_hit[1][0])
            okx_avail = 1.0
            okx_basis = math.log(okx_px / spot) * 10000.0
            okx_pre = self.okx_5m.at_or_before(cutoff - 3600, max_age=900) or self.okx_1h.at_or_before(cutoff - 3600, max_age=7200)
            okx_ret_diff = (math.log(okx_px / float(okx_pre[1][0])) * 10000.0 - ret_60) if okx_pre else 0.0
        else:
            okx_avail, okx_basis, okx_ret_diff = 0.0, 0.0, 0.0

        rk_hit = self.okx_rubik.at_or_before(cutoff, max_age=7200)
        if rk_hit is not None and math.isfinite(float(rk_hit[1][0])):
            rk_oi = float(rk_hit[1][0])
            rk_pre = self.okx_rubik.at_or_before(cutoff - 3600, max_age=7200)
            okx_oi_chg = math.log(rk_oi / float(rk_pre[1][0])) * 100.0 if (rk_pre and float(rk_pre[1][0]) > 0) else 0.0
            okx_ls = float(rk_hit[1][1]) if math.isfinite(float(rk_hit[1][1])) else 1.0
            tb, ts_v = float(rk_hit[1][2]), float(rk_hit[1][3])
            okx_tk_imb = (tb - ts_v) / max(tb + ts_v, 1e-9) if (math.isfinite(tb) and math.isfinite(ts_v) and tb + ts_v > 0) else 0.0
        else:
            okx_oi_chg, okx_ls, okx_tk_imb = 0.0, 1.0, 0.0

        # Binance Futures 5m metrics (up to Nov 23 in archive)
        bm_hit = self.bin_m.at_or_before(cutoff, max_age=900)
        if bm_hit is not None and math.isfinite(float(bm_hit[1][0])) and float(bm_hit[1][0]) > 0:
            bin_avail = 1.0
            boi = float(bm_hit[1][0])
            bm_15 = self.bin_m.at_or_before(cutoff - 900, max_age=900)
            bm_60 = self.bin_m.at_or_before(cutoff - 3600, max_age=900)
            bin_oi_15 = math.log(boi / float(bm_15[1][0])) * 100.0 if (bm_15 and float(bm_15[1][0]) > 0) else 0.0
            bin_oi_60 = math.log(boi / float(bm_60[1][0])) * 100.0 if (bm_60 and float(bm_60[1][0]) > 0) else 0.0
            bin_top_ls = float(bm_hit[1][1]) if math.isfinite(float(bm_hit[1][1])) else 1.0
            bin_taker_ls = float(bm_hit[1][2]) if math.isfinite(float(bm_hit[1][2])) else 1.0
        else:
            bin_avail, bin_oi_15, bin_oi_60, bin_top_ls, bin_taker_ls = 0.0, 0.0, 0.0, 1.0, 1.0

        # Regular US equity session; follow New York daylight-saving transitions.
        dt_u = datetime.fromtimestamp(cutoff, tz=timezone.utc)
        dt_ny = dt_u.astimezone(ZoneInfo("America/New_York"))
        us_open = float(dt_ny.weekday() < 5 and 9 * 60 + 30 <= dt_ny.hour * 60 + dt_ny.minute < 16 * 60)

        def eq_stats(sym: str) -> tuple[float, float, float]:
            ser = self.equities.get(sym)
            if ser is None:
                return 0.0, 0.0, 0.0
            hit = ser.at_or_before(cutoff, max_age=1200)
            if hit is None:
                return 0.0, 0.0, 0.0
            px = float(hit[1][0])
            p15 = ser.at_or_before(cutoff - 900, max_age=1800)
            p60 = ser.at_or_before(cutoff - 3600, max_age=1800)
            r15 = math.log(px / float(p15[1][0])) * 10000.0 if (p15 and float(p15[1][0]) > 0) else 0.0
            r60 = math.log(px / float(p60[1][0])) * 10000.0 if (p60 and float(p60[1][0]) > 0) else 0.0
            return 1.0, r15, r60

        ibit_a, ibit_15, ibit_60 = eq_stats("IBIT")
        qqq_a, qqq_15, qqq_60 = eq_stats("QQQ")
        spy_a, spy_15, spy_60 = eq_stats("SPY")
        mstr_a, mstr_15, _ = eq_stats("MSTR")
        dxy_a, _, dxy_60 = eq_stats("DX-Y.NYB")

        # News count & macro tag count in past 60m
        if len(self.news_times) > 0:
            n_lo = int(bisect_right(self.news_times, cutoff - 3600))
            n_hi = int(bisect_right(self.news_times, cutoff))
            news_cnt = float(n_hi - n_lo)
            news_mac = float(self.news_macro[n_lo:n_hi].sum())
        else:
            news_cnt, news_mac = 0.0, 0.0

        phase = 2.0 * math.pi * (cutoff % 86400) / 86400.0
        vec = np.array(
            [
                remaining_min, sqrt_rem, strike_dist_bps, dist_vol_1h, dist_dvol, gauss_prob, dvol_gauss_prob, nearest_round_bps,
                ret_5, ret_15, ret_60, ret_240, ret_1440, ret_4320, ret_60_vol, ret_240_vol,
                rvol_15, rvol_60, rvol_240, rvol_1440, vol_ratio_15_60, vol_ratio_60_24h,
                ema_align_1h, dist_ema21, dist_ema50, dist_ema200, ema_align_4h,
                rsi_15m, rsi_1h, rsi_4h, bb_z_15m, bb_z_1h, eff_1h, eff_4h, eff_12h,
                sr_sup_bps, sr_res_bps, wick_rej, body_frac, float(streak), prev_1h_ret, regime,
                bs_avail, bs_basis, bs_lead_5, bf_avail, bf_basis, three_disp,
                dvol_avail, dvol, dvol_chg_1h, dvol_chg_24h, dvol_minus_rvol,
                df_avail, df_1h_bps, okx_avail, okx_basis, okx_ret_diff, okx_oi_chg, okx_tk_imb, okx_ls,
                bin_avail, bin_oi_15, bin_oi_60, bin_top_ls, bin_taker_ls,
                us_open, ibit_a, ibit_15, ibit_60, qqq_a, qqq_15, qqq_60, spy_a, spy_15, spy_60,
                mstr_a, mstr_15, dxy_a, dxy_60, news_cnt, news_mac, math.sin(phase), math.cos(phase),
            ],
            dtype=float,
        )
        if len(vec) != len(BTC_FEATURE_NAMES) or not np.isfinite(vec).all():
            return None
        return np.clip(vec, -5000.0, 5000.0)


def market_residual_vector(
    fair_prob: float,
    yb: float,
    ya: float,
    mid_prev1: float | None,
    mid_prev5: float | None,
    mid_prev15: float | None,
    volume: float,
    open_interest: float,
    remaining_min: float,
) -> tuple[np.ndarray, float]:
    """Build strictly YES/NO-symmetric residual features + baseline market_logit."""
    mid = _clip_prob(0.5 * (yb + ya))
    fp = _clip_prob(fair_prob)
    f_logit = math.log(fp / (1.0 - fp))
    m_logit = math.log(mid / (1.0 - mid))
    diff = f_logit - m_logit
    spread_c = max(0.0, (ya - yb) * 100.0)
    vec = np.array(
        [
            diff,
            diff * (remaining_min / 60.0),
            diff * abs(mid - 0.5),
            diff * min(spread_c, 5.0),
            ((mid - mid_prev1) * 100.0) if mid_prev1 is not None else 0.0,
            ((mid - mid_prev5) * 100.0) if mid_prev5 is not None else 0.0,
            ((mid - mid_prev15) * 100.0) if mid_prev15 is not None else 0.0,
        ],
        dtype=float,
    )
    return vec, m_logit
