"""One causal forecast at opening and each minute, with one paper entry per market."""

from __future__ import annotations

import math
import time

import requests

from .data import market_window, CandleDataPending, PublicClient
from .features import FEATURE_NAMES, LOOKBACK_SECONDS, make_features
from .crossvenue import SECONDARY_LOOKBACK_SECONDS
from .model import predict
from .paper import parse_book, entry_timing
from .timing import SUPPORTED_SECONDS
from .learning_runtime import LearningRuntime
from .entry_guard import price_guard
from .quotes import paper_entry_book


def completed_context(source, bars, start, end):
    candles = {c.time:c for c in bars}
    missing = sum(t not in candles for t in range(start,end,60))
    if missing:
        raise CandleDataPending(f'{source}: waiting for {missing} completed minute bar(s) in the '
                                f'{(end-start)//60}-minute input window; retrying actual data.')
    return candles


def stream_cycle(model, cfg, ledger, client, on_market=None, on_decision=None, is_active=None):
    now = time.time()
    if (model.get("synthetic") or model.get("forecast_schedule") != "every_minute"
            or model.get("supported_horizons_seconds") != list(SUPPORTED_SECONDS)):
        raise ValueError("Train an opening-and-every-minute model before monitoring")
    age = (now - model["latest_data_end"]) / 86400
    research_only = not cfg.paper_entries_enabled and not cfg.trade_alerts_enabled
    if age < -.01 or (age > cfg.max_model_age_days and not research_only):
        raise ValueError("Model data is stale or in the future; refresh the model")
    active = []
    for market in client.open_markets():
        try:
            start, end, strike = market_window(market)
            if market.get("status") in ("active", "open") and start <= now < end:
                active.append((end, start, strike, market))
        except (ValueError, KeyError, TypeError):
            continue
    if not active:
        from .polymarket_us import temporary_schedule
        temporary = temporary_schedule(getattr(client, "provider_schedule_path", None), time.time()) if isinstance(client, PublicClient) else None
        status = client.exchange_status() if isinstance(client, PublicClient) else None
        paused = bool(not temporary and status and (status.get("trading_active") is False or status.get("exchange_active") is False))
        client.market_availability = {
            "state": "exchange_paused" if paused else "waiting_market",
            "title": "Kalshi trading paused" if paused else "Waiting for Polymarket BTC" if temporary else "No active BTC market",
            "message": ("Kalshi reports trading paused. Automatically retrying; forecasts resume when an active BTC contract is available."
                        if paused else "Waiting for an active BTC market with its published target. Automatically retrying."),
            "checked_at": time.time()}
        return client.market_availability["message"]
    client.market_availability = None
    end, start, strike, market = min(active, key=lambda item: item[0])
    if on_market:
        on_market(market)
    cutoff = int(now) // 60 * 60
    seconds = end - cutoff
    ticker = market["ticker"]
    forecast = ledger.forecast(ticker, cutoff)
    if forecast is None:
        bars = client.context_candles(cutoff - LOOKBACK_SECONDS, cutoff)
        primary = completed_context('Coinbase',bars,cutoff-LOOKBACK_SECONDS,cutoff)
        secondary = None
        if model.get("requires_secondary_feed"):
            if getattr(client, "secondary", None) is None:
                raise ValueError("The trained model requires the independent Bitstamp feed")
            sb = client.secondary.context_candles(cutoff - SECONDARY_LOOKBACK_SECONDS, cutoff)
            secondary = completed_context('Bitstamp',sb,cutoff-SECONDARY_LOOKBACK_SECONDS,cutoff)
        third = None
        if model.get("uses_third_feed") and getattr(client, "third", None) is not None:
            tb = client.third.context_candles(cutoff - SECONDARY_LOOKBACK_SECONDS, cutoff)
            third = {c.time: c for c in tb}
        features = make_features(primary, cutoff, strike, seconds, secondary, third)
        p = predict(model, features)
        additions = {"base_p_yes": p, "probability_source": "base model"}
        regime = int(features[FEATURE_NAMES.index("regime_code")])
        runtime = getattr(client, "learning_runtime", None)
        if isinstance(runtime, LearningRuntime):
            observed_at = time.time()
            context, additions = runtime.snapshot(observed_at, strike, p, (end - observed_at) / 60, regime)
            additions["additional_inputs"] = context
            p = additions["p_yes"]
        forecast = ledger.record_forecast({
            "ticker": ticker, "forecast_cutoff": cutoff, "forecast_created_at": time.time(),
            "target":strike,
            "provider": market.get("provider", "kalshi_robinhood"),
            "close_time": end, "decision_seconds_before_close": seconds,
            "model_id": model["model_id"], "p_yes": p,
            "model_age_days": age, "model_stale_research_only": bool(age > cfg.max_model_age_days),
            "side": "yes" if p >= .5 else "no", "confidence": max(p, 1 - p),
            "regime": ("range", "quiet", "trend", "reversal")[regime],
            "feature_snapshot": features.tolist(), "feature_schema": model.get("schema"),
            **additions,
            "pattern_context": {f"{n}m_return_pct": float(features[FEATURE_NAMES.index(f"rolling_{n}m_return_bps")] / 100)
                                for n in (15, 60, 180, 1440)}})
    runtime=getattr(client,'learning_runtime',None)
    if isinstance(runtime,LearningRuntime):
        forecast=runtime.fast_forecast(forecast,time.time(),strike)
    decision = {**forecast, "action": "SKIP", "reason": "confidence below threshold"}
    position = ledger.position(ticker)
    now = time.time()
    _, deadline = entry_timing(cutoff, cfg.entry_grace_seconds, forecast)
    if is_active is not None and not is_active():
        decision["reason"] = "monitoring is paused or closed"
    elif research_only:
        decision["reason"] = "Research only: collecting forecasts; account entries and trade prompts are disabled."
    elif position is not None:
        decision.update(action="HOLD", reason="One simulated entry already exists; forecast keeps updating.")
    elif cfg.paper_entry_policy != "confidence" and ledger.entry_veto(ticker):
        decision.update(reason=ledger.entry_veto(ticker)["reason"], entry_price_guard=ledger.entry_veto(ticker))
    elif forecast["model_id"] != model["model_id"]:
        decision["reason"] = "Model refreshed; the next minute will use its new weights."
    elif now >= deadline:
        decision["reason"] = "Entry window expired; waiting for the next fresh minute forecast."
    elif forecast["confidence"] >= cfg.confidence_threshold:
        try:
            reply = client.book(ticker)
            book = parse_book(reply)
            if market.get("provider") == "polymarket_us":
                quote_provenance = reply.payload["quote_provenance"]
            else:
                book, quote_provenance = paper_entry_book(client, market, book, cfg)
            guard = None
            if cfg.paper_entry_policy == "value":
                runtime = getattr(client, "learning_runtime", None)
                observed_at = time.time()
                context = None
                if isinstance(runtime, LearningRuntime):
                    context = runtime.context.snapshot(observed_at, strike, forecast["p_yes"],
                                                       (end - observed_at) / 60,
                                                       int(forecast["feature_snapshot"][FEATURE_NAMES.index("regime_code")]))
                guard = price_guard(forecast, context, observed_at)
            result = ledger.consider(ticker, end, forecast["p_yes"], book, model["model_id"], time.time(),
                                     forecast_seconds=seconds, is_active=is_active, entry_guard=guard,
                                     probability_provenance={k:forecast[k] for k in ('lead_model_id','feedback_model_id',
                                         'probability_source','incumbent_p_yes','forecast_created_at') if k in forecast},
                                     quote_provenance=quote_provenance)
            decision.update(result)
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as exc:
            decision["reason"] = f"Forecast ready; waiting for a usable public quote: {exc}"
    decision["paper_position"] = ledger.position(ticker)
    if on_decision:
        on_decision(decision, market)
    remaining = max(0, math.ceil(cutoff + 60 - time.time()))
    return f"{ticker}: {decision['side'].upper()} {decision['confidence']:.1%} estimated probability; next forecast in {remaining}s."
