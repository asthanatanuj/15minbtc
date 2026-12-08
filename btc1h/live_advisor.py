"""Live 1-hour BTC (`KXBTCD`) advisory CLI combining live OKX, Deribit, Equities, BRTI & Kalshi ladder."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import requests
from scipy.special import expit, ndtr, stdtr

from . import ARTIFACT_DIR, DATA_DIR, ROOT, kalshi_maker_fee, kalshi_taker_fee
from .features import (
    BTC_FEATURE_NAMES,
    REGIME_NAMES,
    REGIME_QUIET,
    SPOT_DIRECTION_INDICES,
    _clip_prob,
    _ema_last,
    _wilder_rsi_last,
    market_residual_vector,
)
from .history_loader import open_ro
from .live_feeds import LIVE_DB_PATH, LiveContextStore, collect_once
from .models import _logit, _raw_blend_logits, apply_platt, eval_vol_baseline


def fetch_recent_coinbase_1m(session: requests.Session, limit: int = 300) -> list[tuple[int, float, float, float, float]]:
    """Fetch recent closed Coinbase Exchange BTC-USD 1m bars in-memory (descending -> ascending)."""
    end = int(time.time() // 60) * 60
    resp = session.get("https://api.exchange.coinbase.com/products/BTC-USD/candles", params={
        "granularity": 60,
        "start": datetime.fromtimestamp(end - min(limit, 300) * 60, timezone.utc).isoformat(),
        "end": datetime.fromtimestamp(end, timezone.utc).isoformat(),
    }, timeout=8)
    resp.raise_for_status()
    now = int(time.time())
    bars = []
    for row in resp.json():
        t = int(row[0])
        if end - min(limit, 300) * 60 <= t < end and t + 60 <= now:
            # Coinbase format: [time, low, high, open, close, volume]
            bars.append((t, float(row[3]), float(row[2]), float(row[1]), float(row[4])))
    bars.sort(key=lambda r: r[0])
    return bars[-limit:]


def fetch_active_kxbtcd_event(session: requests.Session, spot: float) -> tuple[str, int, list[dict]]:
    """Return the nearest upcoming active KXBTCD hourly event and strikes around current BTC spot."""
    resp = session.get(
        "https://api.elections.kalshi.com/trade-api/v2/markets",
        params={"series_ticker": "KXBTCD", "status": "open", "limit": 1000},
        timeout=10,
    )
    resp.raise_for_status()
    mkts = resp.json().get("markets", [])
    by_ev: dict[str, list[dict]] = {}
    for m in mkts:
        ev = m.get("event_ticker")
        st = m.get("floor_strike")
        ct_str = m.get("close_time")
        if not ev or st is None or not ct_str:
            continue
        ct = int(datetime.fromisoformat(ct_str.replace("Z", "+00:00")).timestamp())
        if ct <= int(time.time()) + 60:
            continue
        yb = float(m.get("yes_bid_dollars") or 0.0)
        ya = float(m.get("yes_ask_dollars") or 1.0)
        by_ev.setdefault(ev, []).append(
            {
                "ticker": m["ticker"],
                "close_time": ct,
                "strike": float(st),
                "yes_bid": yb,
                "yes_ask": ya,
                "volume": float(m.get("volume_fp") or 0.0),
                "open_interest": float(m.get("open_interest_fp") or 0.0),
            }
        )
    if not by_ev:
        raise RuntimeError("No open upcoming KXBTCD events found on Kalshi")
    ev, rows = min(by_ev.items(), key=lambda kv: kv[1][0]["close_time"])
    ct = rows[0]["close_time"]
    near = sorted(rows, key=lambda r: abs(r["strike"] - spot))[:7]
    near.sort(key=lambda r: r["strike"])
    return ev, ct, near


def build_live_btc_vector(
    bundle: dict,
    *,
    cutoff: int,
    strike: float,
    remaining_min: float,
    cb_bars: list[tuple[int, float, float, float, float]],
    live_store: LiveContextStore,
    research_db: Path | None = ROOT / "data/research.sqlite3",
    live_spot: float | None = None,
) -> np.ndarray:
    """Construct exact BTC_FEATURE_NAMES live feature vector aligned with historical schema."""
    if len(cb_bars) < 4320:
        raise ValueError(f"Need >=4320 closed 1m Coinbase bars; got {len(cb_bars)}")
    arr = np.asarray(cb_bars[-12500:], dtype=float)
    o_arr, h_arr, l_arr, c_arr = arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
    spot = float(live_spot) if (live_spot is not None and math.isfinite(live_spot) and live_spot > 0) else float(c_arr[-1])

    ret_1m = np.diff(np.log(c_arr[-1445:]))
    rvol_15 = max(float(np.std(ret_1m[-15:])) * 10000.0, 0.05)
    rvol_60 = max(float(np.std(ret_1m[-60:])) * 10000.0, 0.05)
    rvol_240 = max(float(np.std(ret_1m[-240:])) * 10000.0, 0.05)
    rvol_1440 = max(float(np.std(ret_1m[-1440:])) * 10000.0, 0.05)

    def r_bps(m: int) -> float:
        return math.log(spot / float(c_arr[-1 - m])) * 10000.0 if len(c_arr) > m else 0.0

    ret_5, ret_15, ret_60, ret_240, ret_1440, ret_4320 = [r_bps(m) for m in (5, 15, 60, 240, 1440, 4320)]
    strike_dist_bps = math.log(spot / strike) * 10000.0
    sqrt_rem = math.sqrt(max(remaining_min, 1.0))
    dist_vol_1h = strike_dist_bps / (rvol_60 * sqrt_rem)
    gauss_prob = float(ndtr(dist_vol_1h))
    nearest_round_bps = (spot - round(spot / 100.0) * 100.0) / spot * 10000.0

    # Live Deribit snapshot
    dlive = live_store.latest("deribit_live", float(cutoff), 120.0)
    if dlive and dlive["payload"].get("dvol"):
        dp = dlive["payload"]
        dvol_avail = 1.0
        dvol = float(dp["dvol"])
        dvol_1h = live_store.latest("deribit_live", float(cutoff - 3600), 600.0)
        dvol_24h = live_store.latest("deribit_live", float(cutoff - 86400), 600.0)
        dvol_chg_1h = dvol - float(dvol_1h["payload"].get("dvol") or dvol) if dvol_1h else 0.0
        dvol_chg_24h = dvol - float(dvol_24h["payload"].get("dvol") or dvol) if dvol_24h else 0.0
        dvol_1m_bps = max((dvol / 100.0) / math.sqrt(525960.0) * 10000.0, 0.05)
        dvol_minus_rvol = dvol - (rvol_60 / 10000.0 * math.sqrt(525960.0) * 100.0)
        df_avail = 1.0
        df_1h_bps = float(dp.get("funding_1h") or 0.0) * 10000.0
    else:
        dvol_avail, dvol, dvol_chg_1h, dvol_chg_24h, dvol_minus_rvol = 0.0, 0.0, 0.0, 0.0, 0.0
        dvol_1m_bps = rvol_60
        df_avail, df_1h_bps = 0.0, 0.0

    dist_dvol = strike_dist_bps / (dvol_1m_bps * sqrt_rem)
    dvol_gauss_prob = float(ndtr(dist_dvol))

    n15 = len(c_arr) // 15
    c15 = c_arr[len(c_arr) - n15 * 15 :].reshape(n15, 15)[:, -1]
    n1h = len(c_arr) // 60
    mt = n1h * 60
    bars_o = o_arr[-mt:].reshape(n1h, 60)[:, 0]
    bars_h = h_arr[-mt:].reshape(n1h, 60).max(axis=1)
    bars_l = l_arr[-mt:].reshape(n1h, 60).min(axis=1)
    bars_c = c_arr[-mt:].reshape(n1h, 60)[:, -1]

    ema9 = _ema_last(bars_c[-60:], 9)
    ema21 = _ema_last(bars_c[-100:], 21)
    ema50 = _ema_last(bars_c[-150:], 50)
    ema200 = _ema_last(bars_c, min(200, len(bars_c)))
    ema_align_1h = ((1.0 if ema9 > ema21 else -1.0) + (1.0 if ema21 > ema50 else -1.0) + (1.0 if ema50 > ema200 else -1.0)) / 3.0

    n4h = n1h // 4
    if n4h >= 20:
        c4h = bars_c[n1h - n4h * 4 :].reshape(n4h, 4)[:, -1]
        ema_align_4h = ((1.0 if _ema_last(c4h, 9) > _ema_last(c4h, 21) else -1.0) + (1.0 if _ema_last(c4h, 21) > _ema_last(c4h, min(50, len(c4h))) else -1.0)) / 2.0
        rsi_4h = _wilder_rsi_last(c4h[-30:], 14)
    else:
        ema_align_4h, rsi_4h = 0.0, 0.0

    def eff(r: np.ndarray) -> float:
        d = float(np.abs(r).sum())
        return abs(float(r.sum())) / d if d > 1e-12 else 0.0

    eff_1h, eff_4h, eff_12h = eff(ret_1m[-60:]), eff(ret_1m[-240:]), eff(ret_1m[-720:])
    ret_60_vol = ret_60 / (rvol_60 * math.sqrt(60.0))
    ret_240_vol = ret_240 / (rvol_240 * math.sqrt(240.0))
    vol_ratio_15_60, vol_ratio_60_24h = rvol_15 / rvol_60, rvol_60 / rvol_1440
    if vol_ratio_60_24h < 0.80 and eff_4h < 0.12:
        regime = 0.0
    elif abs(ema_align_1h) >= 0.65 and eff_4h >= 0.13 and abs(ret_240_vol) >= 0.75:
        regime = 1.0
    else:
        regime = 2.0

    def bb_z(c: np.ndarray) -> float:
        seg = c[-20:]
        sd = float(np.std(seg))
        return float((seg[-1] - np.mean(seg)) / sd) if sd > 1e-9 else 0.0

    lo, lh, ll, lc = float(bars_o[-1]), float(bars_h[-1]), float(bars_l[-1]), float(bars_c[-1])
    sp1 = max(lh - ll, 1e-6)
    streak = 0
    for oi, ci in zip(reversed(bars_o[-6:]), reversed(bars_c[-6:])):
        s = 1 if ci >= oi else -1
        if streak == 0 or (streak > 0 and s > 0) or (streak < 0 and s < 0):
            streak += s
        else:
            break

    # Cross-venue Spot from research.sqlite3 (if available)
    bs_avail = bs_basis = bs_lead = bf_avail = bf_basis = three_disp = 0.0
    news_cnt = news_mac = 0.0
    if research_db and research_db.exists():
        rcon = open_ro(research_db)
        bs_row = rcon.execute(
            "SELECT payload FROM samples WHERE source='bitstamp_quote' AND available_at<=? AND event_at>=? ORDER BY event_at DESC LIMIT 1",
            (cutoff, cutoff - 300),
        ).fetchone()
        bf_row = rcon.execute(
            "SELECT payload FROM samples WHERE source='bitfinex_quote' AND available_at<=? AND event_at>=? ORDER BY event_at DESC LIMIT 1",
            (cutoff, cutoff - 300),
        ).fetchone()
        venues = [spot]
        if bs_row:
            bs_px = float(json.loads(bs_row[0])["mid"])
            bs_avail, bs_basis = 1.0, math.log(bs_px / spot) * 10000.0
            venues.append(bs_px)
        if bf_row:
            bf_px = float(json.loads(bf_row[0])["mid"])
            bf_avail, bf_basis = 1.0, math.log(bf_px / spot) * 10000.0
            venues.append(bf_px)
        three_disp = math.log(max(venues) / min(venues)) * 10000.0 if len(venues) >= 2 else 0.0
        nrows = rcon.execute("SELECT payload FROM samples WHERE source IN ('news_coindesk','news_fed') AND available_at>? AND available_at<=?", (cutoff - 3600, cutoff)).fetchall()
        news_cnt = float(len(nrows))
        for nr in nrows:
            tps = json.loads(nr[0]).get("topics", [])
            if "macro" in tps or "etf" in tps:
                news_mac += 1.0
        rcon.close()

    # Live OKX perp
    okx_live = live_store.latest("okx_perp", float(cutoff), 120.0)
    if okx_live:
        op = okx_live["payload"]
        okx_avail = 1.0
        okx_basis = math.log(float(op["mid"]) / spot) * 10000.0
        okx_prev = live_store.latest("okx_perp", float(cutoff - 3600), 600.0)
        okx_ret_diff = (math.log(float(op["mid"]) / float(okx_prev["payload"]["mid"])) * 10000.0 - ret_60) if okx_prev else 0.0
        oi_now = float(op.get("oi_usd") or 0.0)
        oi_pre = float(okx_prev["payload"].get("oi_usd") or 0.0) if okx_prev else 0.0
        okx_oi_chg = math.log(oi_now / oi_pre) * 100.0 if (oi_now > 0 and oi_pre > 0) else 0.0
        okx_tk_imb = float(op.get("okx_flow_60s") or 0.0)
        okx_ls = 1.0
    else:
        okx_avail, okx_basis, okx_ret_diff, okx_oi_chg, okx_tk_imb, okx_ls = 0.0, 0.0, 0.0, 0.0, 0.0, 1.0

    # Equities
    dt_u = datetime.fromtimestamp(cutoff, tz=timezone.utc)
    dt_ny = dt_u.astimezone(ZoneInfo("America/New_York"))
    us_open = float(dt_ny.weekday() < 5 and 9 * 60 + 30 <= dt_ny.hour * 60 + dt_ny.minute < 16 * 60)

    def eq_live(sym: str) -> tuple[float, float, float]:
        er = live_store.latest(f"equity_{sym}", float(cutoff), 1200.0)
        if not er:
            return 0.0, 0.0, 0.0
        ep = er["payload"]
        return 1.0, float(ep.get("ret_15m_bps") or 0.0), float(ep.get("ret_60m_bps") or 0.0)

    ibit_a, ibit_15, ibit_60 = eq_live("IBIT")
    qqq_a, qqq_15, qqq_60 = eq_live("QQQ")
    spy_a, spy_15, spy_60 = eq_live("SPY")
    mstr_a, mstr_15, _ = eq_live("MSTR")
    dxy_a, _, dxy_60 = eq_live("DX-Y.NYB")

    phase = 2.0 * math.pi * (cutoff % 86400) / 86400.0
    sr_sup = max(math.log(spot / float(bars_l[-24:-2].min())) * 10000.0, -500.0) if n1h >= 24 else 0.0
    sr_res = max(math.log(float(bars_h[-24:-2].max()) / spot) * 10000.0, -500.0) if n1h >= 24 else 0.0

    vec = np.array(
        [
            remaining_min, sqrt_rem, strike_dist_bps, dist_vol_1h, dist_dvol, gauss_prob, dvol_gauss_prob, nearest_round_bps,
            ret_5, ret_15, ret_60, ret_240, ret_1440, ret_4320, ret_60_vol, ret_240_vol,
            rvol_15, rvol_60, rvol_240, rvol_1440, vol_ratio_15_60, vol_ratio_60_24h,
            ema_align_1h, math.log(spot / max(ema21, 1e-6)) * 10000.0, math.log(spot / max(ema50, 1e-6)) * 10000.0, math.log(spot / max(ema200, 1e-6)) * 10000.0,
            ema_align_4h, _wilder_rsi_last(c15[-40:], 14), _wilder_rsi_last(bars_c[-40:], 14), rsi_4h,
            bb_z(c15), bb_z(bars_c), eff_1h, eff_4h, eff_12h, sr_sup, sr_res,
            ((min(lo, lc) - ll) - (lh - max(lo, lc))) / sp1, (lc - lo) / sp1, float(streak), math.log(lc / max(lo, 1e-6)) * 10000.0, regime,
            bs_avail, bs_basis, bs_lead, bf_avail, bf_basis, three_disp,
            dvol_avail, dvol, dvol_chg_1h, dvol_chg_24h, dvol_minus_rvol,
            df_avail, df_1h_bps, okx_avail, okx_basis, okx_ret_diff, okx_oi_chg, okx_tk_imb, okx_ls,
            0.0, 0.0, 0.0, 1.0, 1.0,  # bin_avail=0 in US live polling; derivatives live signal flows via OKX + Deribit
            us_open, ibit_a, ibit_15, ibit_60, qqq_a, qqq_15, qqq_60, spy_a, spy_15, spy_60,
            mstr_a, mstr_15, dxy_a, dxy_60, news_cnt, news_mac, math.sin(phase), math.cos(phase),
        ],
        dtype=float,
    )
    return np.clip(vec, -5000.0, 5000.0)


def score_live_opportunity(bundle: dict, x_btc: np.ndarray, mkt: dict, remaining_min: float) -> dict:
    """Compute regime, pure BTC direction prob, fair settle prob, residual prob, and maker limits."""
    reg = int(x_btc[BTC_FEATURE_NAMES.index("regime_code")])
    z_dvol = float(x_btc[BTC_FEATURE_NAMES.index("dist_dvol")])
    z_rvol = float(x_btc[BTC_FEATURE_NAMES.index("dist_vol_1h")])
    d_av = float(x_btc[BTC_FEATURE_NAMES.index("dvol_avail")])
    z_b = np.array([0.5 * z_dvol + 0.5 * z_rvol if d_av > 0.5 else z_rvol], dtype=float)
    p_vol = float(eval_vol_baseline(z_b, bundle["vol_params"])[0])

    raw_s = float(_raw_blend_logits(bundle["settle_blend"], x_btc.reshape(1, -1))[0])
    p_fair = float(apply_platt(np.array([0.5 * float(_logit(p_vol)) + 0.5 * raw_s]), np.array([int(round(remaining_min))]), bundle["settle_cal"])[0])

    x_dir = x_btc[list(SPOT_DIRECTION_INDICES)].reshape(1, -1)
    dl = float(_raw_blend_logits(bundle["dir_global"], x_dir)[0])
    if reg in bundle["dir_specialists"]:
        dl = 0.5 * dl + 0.5 * float(_raw_blend_logits(bundle["dir_specialists"][reg], x_dir)[0])
    p_spot_up = float(apply_platt(np.array([dl]), np.array([reg]), bundle["spot_dir_cal"])[0])

    yb, ya = mkt["yes_bid"], mkt["yes_ask"]
    rm_cfg = bundle["residual_model"]
    mv, moff = market_residual_vector(p_fair, yb, ya, None, None, None, mkt["volume"], mkt["open_interest"], remaining_min)
    z_m = np.clip((mv - np.array(rm_cfg["mean"])) / np.array(rm_cfg["scale"]), -6.0, 6.0)
    corr = float(np.clip(z_m @ np.array(rm_cfg["coef"]) + rm_cfg["intercept"], -1.5, 1.5))
    p_res = float(expit(moff + rm_cfg["strength"] * corr))

    # Suggest side & passive maker limit anchored cleanly on residual-calibrated probability
    no_bid, no_ask = round(1.0 - ya, 4), round(1.0 - yb, 4)
    best_side = "yes" if p_res - yb >= (1.0 - p_res) - no_bid else "no"
    p_side = p_res if best_side == "yes" else (1.0 - p_res)
    bid = yb if best_side == "yes" else no_bid
    ask = ya if best_side == "yes" else no_ask
    taker_edge = p_side - ask - kalshi_taker_fee(ask, 1)
    maker_target = math.floor((p_side - 0.02 - kalshi_maker_fee(bid, 1)) * 100.0) / 100.0
    maker_limit = max(0.01, bid, min(round(ask - 0.01, 2), maker_target))
    maker_available = (0.01 <= maker_limit <= 0.99 and maker_limit < ask and
                       p_side - maker_limit - kalshi_maker_fee(maker_limit, 1) >= 0.02 - 1e-9)

    return {
        "ticker": mkt["ticker"],
        "strike": mkt["strike"],
        "regime": REGIME_NAMES[reg],
        "p_spot_up_1h": round(p_spot_up, 4),
        "p_fair_yes": round(p_fair, 4),
        "p_res_yes": round(p_res, 4),
        "yes_bid": yb,
        "yes_ask": ya,
        "suggested_side": best_side,
        "res_taker_edge_c": round(taker_edge * 100.0, 2),
        "maker_limit": round(maker_limit, 2) if maker_available else None,
        "maker_available": maker_available,
        "res_maker_edge_c": round((p_side - maker_limit - kalshi_maker_fee(maker_limit, 1)) * 100.0, 2) if maker_available else None,
    }


def _live_spot_price(session: requests.Session, research_db: Path = ROOT / "data/research.sqlite3") -> tuple[float, str]:
    now = time.time()
    if research_db.exists():
        try:
            rcon = open_ro(research_db)
            row = rcon.execute("SELECT event_at, payload FROM samples WHERE source='brti' ORDER BY event_at DESC LIMIT 1").fetchone()
            rcon.close()
            if row and now - float(row[0]) <= 15.0:
                return float(json.loads(row[1])["value"]), "live_brti"
        except Exception:
            pass
    tk = session.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", timeout=6).json()
    return float(tk["price"]), "coinbase_ticker"


def run_advisor_once(bundle_path: Path = ARTIFACT_DIR / "model_bundle.joblib", *,
                     source_root: Path = ROOT, live_db_path: Path = LIVE_DB_PATH,
                     collect_live: bool = True, quiet: bool = False) -> dict:
    bundle = joblib.load(bundle_path)
    source_root = Path(source_root)
    store = LiveContextStore(Path(live_db_path))
    session = requests.Session()
    session.headers.update({"User-Agent": "BTC1H-advisor/1.0"})
    try:
        if collect_live:
            collect_once(store, session)
        spot_now, spot_src = _live_spot_price(session, source_root / "data/research.sqlite3")
        # Load last 10 days from history.sqlite3 + top up most recent minutes from Coinbase
        hcon = open_ro(source_root / "data/history.sqlite3") if (source_root / "data/history.sqlite3").is_file() else None
        try:
            rows = hcon.execute("SELECT time, open, high, low, close FROM candles ORDER BY time DESC LIMIT 13000").fetchall() if hcon else []
        finally:
            if hcon:
                hcon.close()
        bar_map = {int(t): (int(t), float(o), float(h), float(l), float(c)) for t, o, h, l, c in rows}
        for r in fetch_recent_coinbase_1m(session, limit=300):
            bar_map[r[0]] = r
        now_ts = int(time.time())
        cb_bars = [bar_map[t] for t in sorted(bar_map) if t + 60 <= now_ts]
        if not cb_bars or now_ts - (cb_bars[-1][0] + 60) > 120:
            raise ValueError("Waiting for fresh completed Coinbase candles")
        if len(cb_bars) < 4320 or any(b[0] - a[0] != 60 for a, b in zip(cb_bars[-4320:], cb_bars[-4319:])):
            raise ValueError("The hourly model needs three days of continuous completed minute candles")
        # Live context was collected after the last minute boundary. Its availability
        # must be evaluated at the actual decision time, not at that earlier boundary.
        cutoff = now_ts
        ev, ct, strikes = fetch_active_kxbtcd_event(session, spot_now)
        rem_min = max(1.0, (ct - now_ts) / 60.0)

        results = []
        for m in strikes:
            x = build_live_btc_vector(
                bundle, cutoff=cutoff, strike=m["strike"], remaining_min=rem_min,
                cb_bars=cb_bars, live_store=store, live_spot=spot_now,
                research_db=source_root / "data/research.sqlite3",
            )
            results.append(score_live_opportunity(bundle, x, m, rem_min))
        out = {
            "created_at": time.time(),
            "event": ev,
            "close_time_utc": datetime.fromtimestamp(ct, tz=timezone.utc).isoformat(),
            "minutes_remaining": round(rem_min, 1),
            "btc_spot": spot_now,
            "spot_source": spot_src,
            "regime": results[0]["regime"] if results else None,
            "p_btc_up_to_close": results[0]["p_spot_up_1h"] if results else None,
            "strikes": results,
        }
        if not quiet:
            print(json.dumps(out, indent=2), flush=True)
        return out
    finally:
        session.close()
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, default=ARTIFACT_DIR / "model_bundle.joblib")
    args = parser.parse_args()
    run_advisor_once(bundle_path=args.bundle)


if __name__ == "__main__":
    main()
