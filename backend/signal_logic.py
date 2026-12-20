"""
TradeVision AI — Signal Logic
=============================
Hybrid ML + technical structure signal evaluation, IST session filtering,
multi-timeframe (H1 -> M5/M15) confluence, live MT5 spread guards, and ATR
trade-level calculations. Imported authoritatively by predict.py and backtest.py.
"""

from datetime import datetime, timezone
from typing import Tuple, Dict, Any, List, Optional


MAX_SPREAD_BY_PAIR: Dict[str, float] = {
    "XAUUSD": 0.45,
    "USDJPY": 0.025,
    "EURUSD": 0.00025,
    "GBPUSD": 0.00025,
    "AUDUSD": 0.00025,
    "BTCUSDT": 35.0,
}


def classify_ist_session(now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Classify the current market liquidity regime using UTC timestamps (IST = UTC + 5:30)
    so threshold gating behaves identically on Windows and Ubuntu servers.
    """
    if now_utc is None:
        dt_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        dt_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        dt_utc = now_utc.astimezone(timezone.utc)

    utc_mins = dt_utc.hour * 60 + dt_utc.minute

    # 13:00 - 17:00 UTC (6:30 PM - 10:30 PM IST): London / NY overlap
    if 780 <= utc_mins < 1020:
        return {
            "session": "LONDON_NY_OVERLAP",
            "label": "Peak Liquidity (6:30\u201310:30 PM IST)",
            "prob_boost": 0.0,
            "min_prob": 38.0,
        }

    # 07:30 - 13:00 UTC (1:00 PM - 6:30 PM IST) or 17:00 - 18:00 UTC (10:30 PM - 11:30 PM IST)
    if (450 <= utc_mins < 780) or (1020 <= utc_mins < 1080):
        return {
            "session": "ACTIVE_SESSION",
            "label": "Active Session (IST)",
            "prob_boost": 0.0,
            "min_prob": 38.0,
        }

    # 18:00 - 00:30 UTC (11:30 PM - 6:00 AM IST): thin overnight / rollover
    if utc_mins >= 1080 or utc_mins < 30:
        return {
            "session": "THIN_OVERNIGHT",
            "label": "Low-Liquidity Overnight (11:30 PM\u20136:00 AM IST)",
            "prob_boost": 0.0,
            "min_prob": 44.0,
        }

    # 00:30 - 07:30 UTC (6:00 AM - 1:00 PM IST): Asian morning session
    return {
        "session": "ASIAN_SESSION",
        "label": "Asian Session (6:00 AM\u20131:00 PM IST)",
        "prob_boost": 0.0,
        "min_prob": 40.0,
    }


def check_spread_guard(
    pair: str,
    spread: Optional[float],
    data_source: str,
) -> Dict[str, Any]:
    """
    Validate live MT5 bid-ask spread against asset safety thresholds.
    Only blocks when data_source == "mt5_live" and spread is available.
    """
    pair_u = (pair or "").upper()
    max_spread = MAX_SPREAD_BY_PAIR.get(pair_u)

    if data_source == "mt5_live" and spread is not None and max_spread is not None:
        spread_val = float(spread)
        return {
            "blocked": spread_val > max_spread,
            "spread": spread_val,
            "max_spread": max_spread,
        }

    return {
        "blocked": False,
        "spread": spread,
        "max_spread": max_spread,
    }


def generate_trade_signal(
    rsi: float,
    macd: float,
    macd_signal: float,
    close: float,
    ema_20: float,
    ml_win_prob: Optional[float] = None,
    pair: str = "EURUSD",
    timeframe: str = "1h",
    h1_bias: Optional[str] = None,
    spread: Optional[float] = None,
    data_source: str = "yfinance",
    now_utc: Optional[datetime] = None,
    apply_session_filter: bool = True,
    vision_mode: bool = False,
    visual_bias: Optional[str] = None,
    prob_buy: Optional[float] = None,
    prob_sell: Optional[float] = None,
    sr_warning: Optional[str] = None,
    model_key: str = "legacy_v1",
    model_ready_for_live: bool = False,
) -> Dict[str, Any]:
    """
    Evaluate trading signal combining structural trend/momentum conditions
    with calibrated dual-direction v2 (or fallback v1) LightGBM probabilities,
    IST session threshold gating, MTF H1 trend alignment (for 5m/15m),
    live MT5 spread guards, S/R proximity warnings, and optional decisive
    Screenshot Vision execution mode.
    """
    session_info = classify_ist_session(now_utc)
    min_prob_pct = float(session_info["min_prob"]) if apply_session_filter else 38.0
    spread_result = check_spread_guard(pair, spread, data_source)
    bias_u = h1_bias.upper() if isinstance(h1_bias, str) and h1_bias.strip() else None
    norm_tf = (timeframe or "").lower().strip()
    is_dual_v2 = (
        model_key != "legacy_v1"
        and prob_buy is not None
        and prob_sell is not None
    )

    if vision_mode:
        return _generate_vision_trade_signal(
            rsi=rsi,
            macd=macd,
            macd_signal=macd_signal,
            close=close,
            ema_20=ema_20,
            ml_win_prob=ml_win_prob,
            timeframe=timeframe,
            norm_tf=norm_tf,
            bias_u=bias_u,
            session_info=session_info,
            min_prob_pct=min_prob_pct,
            spread_result=spread_result,
            visual_bias=visual_bias,
            data_source=data_source,
            prob_buy=prob_buy,
            prob_sell=prob_sell,
            sr_warning=sr_warning,
            model_key=model_key,
            model_ready_for_live=model_ready_for_live,
            is_dual_v2=is_dual_v2,
        )

    signal = "HOLD"
    confidence = "low"
    confidence_pct = 38.0
    trend = "sideways"
    trend_strength = "weak"
    reasons: List[str] = []

    if is_dual_v2:
        pb_pct = round(float(prob_buy) * 100.0, 1)
        ps_pct = round(float(prob_sell) * 100.0, 1)
        if pb_pct >= ps_pct:
            cand_dir = "BUY"
            prob_pct = pb_pct
        else:
            cand_dir = "SELL"
            prob_pct = ps_pct
        if prob_pct >= 48.0:
            signal = f"STRONG {cand_dir}"
            confidence = "high"
            confidence_pct = prob_pct
            trend = "bullish" if cand_dir == "BUY" else "bearish"
            trend_strength = "strong"
            reasons = [
                f"v2 calibrated model ({model_key}): {cand_dir} {prob_pct:.1f}% vs {'SELL' if cand_dir == 'BUY' else 'BUY'} {ps_pct if cand_dir == 'BUY' else pb_pct:.1f}% (>= 48% high-conviction threshold)",
            ]
        elif prob_pct >= min_prob_pct:
            signal = cand_dir
            confidence = "medium"
            confidence_pct = prob_pct
            trend = "bullish" if cand_dir == "BUY" else "bearish"
            trend_strength = "moderate"
            reasons = [
                f"v2 calibrated model ({model_key}): {cand_dir} {prob_pct:.1f}% vs {'SELL' if cand_dir == 'BUY' else 'BUY'} {ps_pct if cand_dir == 'BUY' else pb_pct:.1f}% (>= {min_prob_pct:.1f}% session floor)",
            ]
        else:
            signal = "HOLD"
            confidence = "low"
            confidence_pct = prob_pct
            trend = "sideways"
            trend_strength = "weak"
            reasons = [
                f"v2 calibrated model ({model_key}): BUY {pb_pct:.1f}% vs SELL {ps_pct:.1f}% — best edge ({prob_pct:.1f}%) below {session_info['label']} minimum ({min_prob_pct:.1f}%).",
            ]
    elif ml_win_prob is not None:
        prob_pct = round(float(ml_win_prob) * 100.0, 1)
        bullish_structure = close > ema_20 and macd > macd_signal and rsi < 70
        bearish_structure = close < ema_20 and macd < macd_signal and rsi > 30

        if bullish_structure:
            if prob_pct >= 48.0:
                signal = "STRONG BUY"
                confidence = "high"
                confidence_pct = prob_pct
                trend = "bullish"
                trend_strength = "strong"
                reasons = [
                    f"LightGBM model estimates {prob_pct:.1f}% win probability (>= 48% high-conviction threshold on 1:2 R:R)",
                    f"Candle close ({close:.5f}) above EMA-20 ({ema_20:.5f}) confirms bullish structure",
                    f"MACD ({macd:.5f}) above signal ({macd_signal:.5f}) confirms upward momentum",
                    f"RSI at {rsi:.1f} leaves room for upside (< 70)",
                ]
            elif prob_pct >= min_prob_pct:
                signal = "BUY"
                confidence = "medium"
                confidence_pct = prob_pct
                trend = "bullish"
                trend_strength = "moderate"
                reasons = [
                    f"LightGBM model estimates {prob_pct:.1f}% win probability (>= {min_prob_pct:.1f}% session floor above 33.3% 1:2 R:R break-even)",
                    f"Candle close ({close:.5f}) above EMA-20 ({ema_20:.5f}) — bullish trend alignment",
                    f"MACD ({macd:.5f}) above signal ({macd_signal:.5f}) — positive momentum",
                    f"RSI at {rsi:.1f} within healthy bullish range (< 70)",
                ]
            else:
                signal = "HOLD"
                confidence = "low"
                confidence_pct = prob_pct
                trend = "sideways"
                trend_strength = "weak"
                reasons = [
                    f"Bullish structure detected (close {close:.5f} > EMA-20 {ema_20:.5f}, MACD bullish), but LightGBM probability ({prob_pct:.1f}%) is below {session_info['label']} minimum ({min_prob_pct:.1f}%).",
                    f"RSI at {rsi:.1f}, MACD ({macd:.5f}) vs signal ({macd_signal:.5f}).",
                    "Waiting for stronger feature confluence before entering a long trade.",
                ]

        elif bearish_structure:
            if prob_pct >= 48.0:
                signal = "STRONG SELL"
                confidence = "high"
                confidence_pct = prob_pct
                trend = "bearish"
                trend_strength = "strong"
                reasons = [
                    f"LightGBM model estimates {prob_pct:.1f}% win probability (>= 48% high-conviction threshold on 1:2 R:R)",
                    f"Candle close ({close:.5f}) below EMA-20 ({ema_20:.5f}) confirms bearish structure",
                    f"MACD ({macd:.5f}) below signal ({macd_signal:.5f}) confirms downward momentum",
                    f"RSI at {rsi:.1f} leaves room for downside (> 30)",
                ]
            elif prob_pct >= min_prob_pct:
                signal = "SELL"
                confidence = "medium"
                confidence_pct = prob_pct
                trend = "bearish"
                trend_strength = "moderate"
                reasons = [
                    f"LightGBM model estimates {prob_pct:.1f}% win probability (>= {min_prob_pct:.1f}% session floor above 33.3% 1:2 R:R break-even)",
                    f"Candle close ({close:.5f}) below EMA-20 ({ema_20:.5f}) — bearish trend alignment",
                    f"MACD ({macd:.5f}) below signal ({macd_signal:.5f}) — negative momentum",
                    f"RSI at {rsi:.1f} within healthy bearish range (> 30)",
                ]
            else:
                signal = "HOLD"
                confidence = "low"
                confidence_pct = prob_pct
                trend = "sideways"
                trend_strength = "weak"
                reasons = [
                    f"Bearish structure detected (close {close:.5f} < EMA-20 {ema_20:.5f}, MACD bearish), but LightGBM probability ({prob_pct:.1f}%) is below {session_info['label']} minimum ({min_prob_pct:.1f}%).",
                    f"RSI at {rsi:.1f}, MACD ({macd:.5f}) vs signal ({macd_signal:.5f}).",
                    "Waiting for stronger feature confluence before entering a short trade.",
                ]

        else:
            signal = "HOLD"
            confidence = "low"
            confidence_pct = prob_pct
            trend = "sideways"
            trend_strength = "weak"
            reasons = _build_hold_reasons(rsi, macd, macd_signal, close, ema_20)

    else:
        # ── Rule-based fallback (when ml_win_prob is None) ──
        if rsi < 35 and macd > macd_signal and close > ema_20:
            signal = "STRONG BUY"
            confidence = "high"
            confidence_pct = 78.0
            trend = "bullish"
            trend_strength = "strong"
            reasons = [
                f"RSI at {rsi:.1f} — oversold territory (< 35)",
                f"MACD ({macd:.5f}) crossed above signal ({macd_signal:.5f}) — bullish momentum confirmed",
                f"Candle close ({close:.5f}) trading above EMA-20 ({ema_20:.5f}) — uptrend confirmed",
                "Multiple confluence signals align for a high-probability strong buy entry",
            ]
        elif rsi > 65 and macd < macd_signal and close < ema_20:
            signal = "STRONG SELL"
            confidence = "high"
            confidence_pct = 78.0
            trend = "bearish"
            trend_strength = "strong"
            reasons = [
                f"RSI at {rsi:.1f} — overbought territory (> 65)",
                f"MACD ({macd:.5f}) below signal ({macd_signal:.5f}) — bearish momentum confirmed",
                f"Candle close ({close:.5f}) trading below EMA-20 ({ema_20:.5f}) — downtrend confirmed",
                "Multiple bearish confluence signals support a high-probability strong sell entry",
            ]
        elif 35 <= rsi <= 45 and macd > macd_signal and close > ema_20:
            signal = "BUY"
            confidence = "medium"
            confidence_pct = 60.0
            trend = "bullish"
            trend_strength = "moderate"
            reasons = [
                f"RSI at {rsi:.1f} — recovering from oversold zone (35-45)",
                f"MACD ({macd:.5f}) above signal ({macd_signal:.5f}) — momentum turning bullish",
                f"Candle close ({close:.5f}) trading above EMA-20 ({ema_20:.5f}) — short-term trend positive",
                "Moderate buy signal with confirmed EMA-20 alignment — consider measured position size",
            ]
        elif 55 <= rsi <= 65 and macd < macd_signal and close < ema_20:
            signal = "SELL"
            confidence = "medium"
            confidence_pct = 60.0
            trend = "bearish"
            trend_strength = "moderate"
            reasons = [
                f"RSI at {rsi:.1f} — approaching overbought zone (55-65)",
                f"MACD ({macd:.5f}) below signal ({macd_signal:.5f}) — momentum fading bearish",
                f"Candle close ({close:.5f}) trading below EMA-20 ({ema_20:.5f}) — short-term trend negative",
                "Moderate sell signal with confirmed EMA-20 alignment — consider measured position size",
            ]
        else:
            signal = "HOLD"
            confidence = "low"
            confidence_pct = 38.0
            trend = "sideways"
            trend_strength = "weak"
            reasons = _build_hold_reasons(rsi, macd, macd_signal, close, ema_20)

    # ── Multi-Timeframe Confluence Filter (M5/M15 must align with H1 bias) ──
    if norm_tf in ("5m", "15m", "5min", "15min") and bias_u in ("BULLISH", "BEARISH", "NEUTRAL"):
        if ("BUY" in signal and bias_u != "BULLISH") or ("SELL" in signal and bias_u != "BEARISH"):
            signal = "HOLD"
            confidence = "low"
            trend = "sideways"
            trend_strength = "weak"
            reasons.append(f"MTF filter: {timeframe} setup blocked \u2014 1h trend bias is {bias_u}.")
        elif bias_u in ("BULLISH", "BEARISH") and signal != "HOLD":
            reasons.append(f"MTF confluence confirmed: {timeframe} signal aligned with 1h {bias_u} trend bias.")

    # ── Live MT5 Spread Guard ──
    if spread_result["blocked"]:
        signal = "HOLD"
        confidence = "low"
        trend = "sideways"
        trend_strength = "weak"
        reasons.insert(
            0,
            f"Spread guard active: live MT5 spread ({spread_result['spread']}) exceeds max ({spread_result['max_spread']}).",
        )

    # ── S/R Proximity Warning (informational + downgrade conviction on strict signals) ──
    if sr_warning and signal != "HOLD":
        reasons.insert(0, f"S/R proximity warning: {sr_warning}.")
        if confidence == "high":
            confidence = "medium"
            trend_strength = "moderate"

    return {
        "signal": signal,
        "confidence": confidence,
        "confidence_pct": round(confidence_pct, 1),
        "trend": trend,
        "trend_strength": trend_strength,
        "setup_grade": None,
        "reasons": reasons,
        "mtf_bias": bias_u,
        "ist_session": session_info,
        "spread_guard": spread_result,
        "model_key": model_key,
        "model_ready_for_live": bool(model_ready_for_live),
        "prob_buy": round(float(prob_buy) * 100.0, 1) if prob_buy is not None else None,
        "prob_sell": round(float(prob_sell) * 100.0, 1) if prob_sell is not None else None,
        "sr_warning": sr_warning,
    }


def _generate_vision_trade_signal(
    *,
    rsi: float,
    macd: float,
    macd_signal: float,
    close: float,
    ema_20: float,
    ml_win_prob: Optional[float],
    timeframe: str,
    norm_tf: str,
    bias_u: Optional[str],
    session_info: Dict[str, Any],
    min_prob_pct: float,
    spread_result: Dict[str, Any],
    visual_bias: Optional[str],
    data_source: str = "yfinance",
    prob_buy: Optional[float] = None,
    prob_sell: Optional[float] = None,
    sr_warning: Optional[str] = None,
    model_key: str = "legacy_v1",
    model_ready_for_live: bool = False,
    is_dual_v2: bool = False,
) -> Dict[str, Any]:
    """Decisive BUY/SELL evaluation for Screenshot Vision without HOLD masking."""
    vb_u = visual_bias.strip().upper() if isinstance(visual_bias, str) and visual_bias.strip() else None

    if is_dual_v2:
        pb_pct = round(float(prob_buy) * 100.0, 1)
        ps_pct = round(float(prob_sell) * 100.0, 1)
        if pb_pct > ps_pct:
            signal = "BUY"
            prob_pct = pb_pct
        elif ps_pct > pb_pct:
            signal = "SELL"
            prob_pct = ps_pct
        else:
            signal = "BUY" if close >= ema_20 else "SELL"
            prob_pct = pb_pct
    else:
        base_pct = round(float(ml_win_prob) * 100.0, 1) if ml_win_prob is not None else 40.0
        pb_pct = base_pct
        ps_pct = base_pct

        if close > ema_20:
            pb_pct += 2.5
        elif close < ema_20:
            ps_pct += 2.5

        if macd > macd_signal:
            pb_pct += 2.5
        elif macd < macd_signal:
            ps_pct += 2.5

        # Do NOT apply RGB pixel nudge in live MT5 mode — visual_bias is informational only
        if data_source != "mt5_live":
            if vb_u in ("BULLISH", "BUY", "STRONG BUY"):
                pb_pct += 2.5
            elif vb_u in ("BEARISH", "SELL", "STRONG SELL"):
                ps_pct += 2.5

        if pb_pct > ps_pct:
            signal = "BUY"
        elif ps_pct > pb_pct:
            signal = "SELL"
        else:
            signal = "BUY" if close >= ema_20 else "SELL"
        prob_pct = base_pct

    is_buy = signal == "BUY"
    trend = "bullish" if is_buy else "bearish"

    # Evaluate conviction vs scalp/caution triggers
    caution_triggers: List[str] = []
    if norm_tf in ("5m", "15m", "5min", "15min"):
        expected_h1 = "BULLISH" if is_buy else "BEARISH"
        if bias_u != expected_h1:
            caution_triggers.append(
                f"{timeframe} {signal} opposes H1 {bias_u or 'NEUTRAL'} bias"
            )

    if prob_pct < min_prob_pct:
        caution_triggers.append(
            f"Model probability ({prob_pct:.1f}%) is below {session_info['label']} minimum ({min_prob_pct:.1f}%)"
        )

    if spread_result["blocked"]:
        caution_triggers.append(
            f"live MT5 spread ({spread_result['spread']}) exceeds max ({spread_result['max_spread']})"
        )

    if sr_warning:
        caution_triggers.insert(0, sr_warning)

    if caution_triggers:
        setup_grade = "SCALP / CAUTION"
        confidence = "medium" if prob_pct >= min_prob_pct and not spread_result["blocked"] and not sr_warning else "low"
        trend_strength = "moderate"
    else:
        setup_grade = "HIGH CONVICTION"
        confidence = "high" if prob_pct >= 48.0 else "medium"
        trend_strength = "strong" if prob_pct >= 48.0 else "moderate"

    reasons: List[str] = []
    if caution_triggers:
        reasons.append(f"Caution — {setup_grade}: {'; '.join(caution_triggers)}.")
    else:
        reasons.append(
            f"{setup_grade}: {timeframe} {signal} aligns with H1 confluence and {session_info['label']} probability floor ({min_prob_pct:.1f}%)."
        )

    if is_dual_v2:
        reasons.append(
            f"v2 dual-direction score ({model_key}): BUY {pb_pct:.1f}% vs SELL {ps_pct:.1f}%"
            + (f" (screenshot pixel bias: {vb_u}, informational only)" if vb_u else ".")
        )
    else:
        reasons.append(
            f"Fallback ({model_key}) directional edge: BUY {pb_pct:.1f}% vs SELL {ps_pct:.1f}% (base {prob_pct:.1f}%"
            + (f", visual bias: {vb_u}{' [informational]' if data_source == 'mt5_live' else ''}" if vb_u else "")
            + ")."
        )
    reasons.append(
        f"Candle close ({close:.5f}) is {'above' if close >= ema_20 else 'below'} EMA-20 ({ema_20:.5f}); MACD ({macd:.5f}) vs signal ({macd_signal:.5f}); RSI {rsi:.1f}."
    )

    return {
        "signal": signal,
        "confidence": confidence,
        "confidence_pct": round(prob_pct, 1),
        "trend": trend,
        "trend_strength": trend_strength,
        "setup_grade": setup_grade,
        "reasons": reasons,
        "mtf_bias": bias_u,
        "ist_session": session_info,
        "spread_guard": spread_result,
        "model_key": model_key,
        "model_ready_for_live": bool(model_ready_for_live),
        "prob_buy": round(float(pb_pct), 1),
        "prob_sell": round(float(ps_pct), 1),
        "sr_warning": sr_warning,
    }


# Preserve backwards-compatible symbol name used across existing callers
evaluate_signal = generate_trade_signal


def _build_hold_reasons(
    rsi: float,
    macd: float,
    macd_signal: float,
    close: float,
    ema_20: float,
) -> List[str]:
    """Generate diagnostic explanations when indicator structure does not align."""
    reasons: List[str] = []

    if rsi >= 70 and close > ema_20 and macd > macd_signal:
        reasons.append(f"RSI at {rsi:.1f} is overbought (>= 70) — avoiding chasing bullish extension.")
    elif rsi <= 30 and close < ema_20 and macd < macd_signal:
        reasons.append(f"RSI at {rsi:.1f} is oversold (<= 30) — avoiding chasing bearish extension.")
    elif macd > macd_signal and close <= ema_20:
        reasons.append(
            f"MACD is bullish, but candle close ({close:.5f}) remains below EMA-20 ({ema_20:.5f}) — waiting for trend confirmation."
        )
    elif macd < macd_signal and close >= ema_20:
        reasons.append(
            f"MACD is bearish, but candle close ({close:.5f}) remains above EMA-20 ({ema_20:.5f}) — waiting for breakdown confirmation."
        )
    else:
        if macd > macd_signal:
            reasons.append("MACD is bullish above signal line, but structural alignment is incomplete.")
        elif macd < macd_signal:
            reasons.append("MACD is bearish below signal line, but structural alignment is incomplete.")
        else:
            reasons.append(f"MACD ({macd:.5f}) and signal line ({macd_signal:.5f}) are converged — momentum is flat.")

        if 45 <= rsi <= 55:
            reasons.append(f"RSI at {rsi:.1f} is in neutral equilibrium zone (45-55).")
        elif rsi < 35:
            reasons.append(f"RSI at {rsi:.1f} is oversold without aligned bullish momentum.")
        elif rsi > 65:
            reasons.append(f"RSI at {rsi:.1f} is overbought without aligned bearish momentum.")

        ema_diff_pct = abs(close - ema_20) / ema_20 if ema_20 > 0 else 0
        if ema_diff_pct < 0.003:
            reasons.append("Price is consolidating directly at EMA-20 — trend confirmation is unclear.")
        elif close > ema_20:
            reasons.append(f"Candle close ({close:.5f}) is above EMA-20 ({ema_20:.5f}), awaiting MACD alignment.")
        else:
            reasons.append(f"Candle close ({close:.5f}) is below EMA-20 ({ema_20:.5f}), awaiting MACD alignment.")

    reasons.append("No clear directional bias with full indicator confluence — hold recommended.")
    return reasons


def calculate_trade_levels(
    entry_price: float,
    atr_val: Optional[float],
    signal: str,
    decimals: int = 5,
) -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """
    Calculate stop loss, take profit, and risk:reward using standard ATR:
    - SL: ATR * 1.5
    - TP: ATR * 3.0 (1:2 R:R)
    """
    if not atr_val or atr_val <= 0 or signal == "HOLD":
        return None, None, None

    if "BUY" in signal:
        stop_loss = round(entry_price - (atr_val * 1.5), decimals)
        take_profit = round(entry_price + (atr_val * 3.0), decimals)
        return stop_loss, take_profit, "1:2"
    elif "SELL" in signal:
        stop_loss = round(entry_price + (atr_val * 1.5), decimals)
        take_profit = round(entry_price - (atr_val * 3.0), decimals)
        return stop_loss, take_profit, "1:2"

    return None, None, None
