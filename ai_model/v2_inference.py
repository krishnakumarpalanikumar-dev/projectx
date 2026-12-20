"""
TradeVision AI — v2 Model Registry & Dual-Direction Inference
=============================================================
Loads validated v2 models from ai_model/artifacts/v2/model_registry.json,
scores live candles twice (direction=+1 BUY, direction=-1 SELL) with calibrated
probabilities, and computes strictly causal S/R room context for live guards.
Falls back gracefully to legacy ai_model/artifacts/tradevision_lgbm.pkl if no
promoted (`ready_for_live=True`) v2 model matches the requested pair/timeframe.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd

from indicators_v2 import (
    FEATURE_COLUMNS_BY_TF,
    attach_htf_context,
    build_directional_features,
    compute_base_market_state,
    resample_causal_htf,
)
from ml_model import predict_setup_probability

log = logging.getLogger("v2_inference")

V2_ARTIFACT_DIR = os.path.join(os.path.dirname(__file__), "artifacts", "v2")
REGISTRY_PATH = os.path.join(V2_ARTIFACT_DIR, "model_registry.json")
FX_MAJORS = {"EURUSD", "GBPUSD", "USDJPY", "AUDUSD"}

_REGISTRY_CACHE: Optional[Dict[str, Any]] = None
_REGISTRY_MTIME: float = 0.0
_MODEL_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _load_registry() -> Dict[str, Any]:
    global _REGISTRY_CACHE, _REGISTRY_MTIME
    if not os.path.exists(REGISTRY_PATH):
        return {}
    mtime = os.path.getmtime(REGISTRY_PATH)
    if _REGISTRY_CACHE is None or mtime != _REGISTRY_MTIME:
        try:
            with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
                _REGISTRY_CACHE = json.load(f)
            _REGISTRY_MTIME = mtime
        except Exception as exc:
            log.warning("Failed to load v2 model registry: %s", exc)
            return {}
    return _REGISTRY_CACHE or {}


def _load_v2_artifact(model_key: str) -> Optional[Dict[str, Any]]:
    path = os.path.join(V2_ARTIFACT_DIR, f"{model_key}.pkl")
    if not os.path.exists(path):
        return None
    mtime = os.path.getmtime(path)
    cached = _MODEL_CACHE.get(model_key)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        art = joblib.load(path)
        _MODEL_CACHE[model_key] = (mtime, art)
        return art
    except Exception as exc:
        log.warning("Failed to load v2 artifact %s: %s", model_key, exc)
        return None


def _exact_v2_key(pair: str, timeframe: str) -> Optional[str]:
    """Return the EXACT `(pair, timeframe)` v2 model key — NEVER cross-route timeframes."""
    p = (pair or "").upper()
    tf = (timeframe or "").lower().strip()
    tf_suffix = {"5m": "m5", "15m": "m15", "1h": "h1"}.get(tf)
    if not tf_suffix:
        return None
    if p == "XAUUSD":
        return f"xauusd_{tf_suffix}"
    if p in FX_MAJORS:
        return f"fx_majors_{tf_suffix}"
    if p == "BTCUSDT" and tf == "1h":
        return "btcusdt_h1"
    return None


def select_v2_model(pair: str, timeframe: str) -> Tuple[Optional[str], Optional[Dict[str, Any]], str]:
    """
    Strictly select the exact `(pair, timeframe)` v2 model from `model_registry.json`.
    NEVER feeds `1h` bars into `*_m15` (or any cross-timeframe fallback).
    - `READY`: active live inference (`ready_for_live=True`)
    - `SHADOW_ONLY`: active for shadow paper-trade tracking (`ready_for_live=False`)
    - `NOT_READY` / missing: falls back to `legacy_v1` with explicit unsupported flag.
    """
    reg = _load_registry()
    models = reg.get("models") or {}
    exact_key = _exact_v2_key(pair, timeframe)

    if exact_key is None:
        return None, None, "UNSUPPORTED_TIMEFRAME"

    entry = models.get(exact_key)
    if not entry:
        return None, None, f"{exact_key}:MISSING"

    status = str(entry.get("status", "NOT_READY")).upper()
    if status in ("READY", "SHADOW_ONLY"):
        art = _load_v2_artifact(exact_key)
        if art is not None:
            return exact_key, art, status

    return None, None, f"{exact_key}:{status}"


def _apply_calibrator(calibrator: Any, raw_prob: float) -> float:
    p = float(np.clip(raw_prob, 1e-6, 1.0 - 1e-6))
    if calibrator is None:
        return p
    logit = np.array([[np.log(p / (1.0 - p))]], dtype=float)
    return float(np.clip(calibrator.predict_proba(logit)[0, 1], 0.0, 1.0))


def compute_live_sr_context(
    df: pd.DataFrame,
    timeframe: str = "1h",
    htf_h1_df: Optional[pd.DataFrame] = None,
    htf_h4_df: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, Dict[str, Optional[float]]]:
    """Compute causal market state + S/R room distances (in ATR units) for the latest bar."""
    state = compute_base_market_state(df)
    if state.empty:
        return state, {}
    tf = (timeframe or "1h").lower().strip()
    if htf_h4_df is None and tf == "1h":
        htf_h4_df = resample_causal_htf(df, "4h")
    state = attach_htf_context(state, htf_h1_df=htf_h1_df, htf_h4_df=htf_h4_df, timeframe=tf)

    last = state.iloc[-1:]
    cols = ["room_to_barrier_20_atr", "room_to_pdl_pdh_atr", "dist_from_invalidation_20_atr", "adx_14"]
    fb = build_directional_features(last, direction=1, feature_columns=cols).iloc[0]
    fs = build_directional_features(last, direction=-1, feature_columns=cols).iloc[0]

    has_pd = bool(np.isfinite(last["_pdh"].iloc[0]) and np.isfinite(last["_pdl"].iloc[0]))
    sr_ctx = {
        "buy_room_20_atr": round(float(fb["room_to_barrier_20_atr"]), 3),
        "buy_room_pd_atr": round(float(fb["room_to_pdl_pdh_atr"]), 3) if has_pd else None,
        "sell_room_20_atr": round(float(fs["room_to_barrier_20_atr"]), 3),
        "sell_room_pd_atr": round(float(fs["room_to_pdl_pdh_atr"]), 3) if has_pd else None,
        "adx_14": round(float(fb["adx_14"]), 3),
    }
    return state, sr_ctx


def predict_dual_direction(
    pair: str,
    timeframe: str,
    df: pd.DataFrame,
    legacy_enriched_df: Optional[pd.DataFrame] = None,
    htf_h1_df: Optional[pd.DataFrame] = None,
    htf_h4_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    Score the latest candle for BOTH BUY (+1) and SELL (-1).
    Uses promoted v2 model when available (`ready_for_live=True`); otherwise
    gracefully falls back to legacy v1 `tradevision_lgbm.pkl`.
    """
    state, sr_ctx = compute_live_sr_context(df, timeframe=timeframe, htf_h1_df=htf_h1_df, htf_h4_df=htf_h4_df)
    model_key, art, status_note = select_v2_model(pair, timeframe)

    if art is not None and not state.empty:
        feat_cols = list(art["feature_columns"])
        model = art["model"]
        cal = art.get("calibrator")
        last_row = state.iloc[-1:]

        x_buy = build_directional_features(last_row, direction=1, feature_columns=feat_cols).astype(float)
        x_sell = build_directional_features(last_row, direction=-1, feature_columns=feat_cols).astype(float)

        raw_buy = float(model.predict_proba(x_buy)[0, 1])
        raw_sell = float(model.predict_proba(x_sell)[0, 1])
        prob_buy = _apply_calibrator(cal, raw_buy)
        prob_sell = _apply_calibrator(cal, raw_sell)

        return {
            "model_key": model_key,
            "model_version": "v2",
            "model_ready_for_live": status_note == "READY",
            "model_status": status_note,
            "timeframe_unsupported": False,
            "recommended_cutoff": float(art.get("recommended_cutoff", 0.38)),
            "prob_buy": round(prob_buy, 4),
            "prob_sell": round(prob_sell, 4),
            "ml_win_prob": max(prob_buy, prob_sell),
            "sr_context": sr_ctx,
        }

    # Graceful fallback to legacy v1 single-scalar artifact (never cross-route timeframes)
    legacy_prob = 0.31
    if legacy_enriched_df is not None and not legacy_enriched_df.empty:
        legacy_prob = float(predict_setup_probability(legacy_enriched_df.iloc[-1]))

    return {
        "model_key": "legacy_v1",
        "model_version": "v1",
        "model_ready_for_live": False,
        "model_status": status_note,
        "timeframe_unsupported": True,
        "recommended_cutoff": 0.38,
        "prob_buy": round(legacy_prob, 4),
        "prob_sell": round(legacy_prob, 4),
        "ml_win_prob": legacy_prob,
        "sr_context": sr_ctx,
    }


def evaluate_sr_warning(direction: str, sr_ctx: Dict[str, Optional[float]], threshold_atr: float = 0.5) -> Optional[str]:
    """Return S/R proximity caution string when a trade targets straight into nearby support/resistance."""
    d = (direction or "").upper()
    if "BUY" in d:
        r20 = sr_ctx.get("buy_room_20_atr")
        rpd = sr_ctx.get("buy_room_pd_atr")
        if (r20 is not None and r20 <= threshold_atr) or (rpd is not None and rpd <= threshold_atr):
            return "AT RESISTANCE — WAIT FOR BREAK/RETEST"
    elif "SELL" in d:
        r20 = sr_ctx.get("sell_room_20_atr")
        rpd = sr_ctx.get("sell_room_pd_atr")
        if (r20 is not None and r20 <= threshold_atr) or (rpd is not None and rpd <= threshold_atr):
            return "AT SUPPORT — WAIT FOR BREAK/RETEST"
    return None
