"""
TradeVision AI — Automated M15 Bar-Close Shadow Poller
======================================================
Runs every 60s when `ENABLE_SHADOW_POLLER=true` (default locally) inside FastAPI
lifespan (or standalone via `python -m ai_model.shadow_poller --once`).

Whenever MT5 is connected and a new CLOSED `M15` bar arrives for
`[EURUSD, GBPUSD, USDJPY, AUDUSD, XAUUSD]`:
  - Scores the closed bar with the active SHADOW_ONLY v2 model (cutoff >= 0.35),
    logging `mode="auto_scanner"` (and `mode="auto_overlap"` strictly during
    13:00-17:00 UTC / 6:30-10:30 PM IST).
  - If a v3 `CANDIDATE_SHADOW` challenger exists in
    `ai_model/artifacts/v3/model_registry_v3.json`, scores it in parallel inside
    07:00-17:00 UTC at its locked top-10% cutoff and logs `mode="shadow_v3"`.
  - Calls `resolve_open_shadow_trades()` every cycle to resolve OPEN trades
    conservatively (SL-before-TP, real MT5 bid/ask spread).

Never places real or demo orders in MetaTrader 5.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import joblib
import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from indicators_v2 import (
    attach_htf_context,
    build_directional_features,
    compute_base_market_state,
    resample_causal_htf,
)
from mt5_bridge import ensure_mt5_connected, get_mt5_ohlc, get_mt5_price
from shadow_tracker import is_holiday_period_utc, log_shadow_trade, resolve_open_shadow_trades
from train_v4_metalabel import compute_trigger_signals
from v2_inference import _apply_calibrator, evaluate_sr_warning, predict_dual_direction

log = logging.getLogger("shadow_poller")

POLL_PAIRS: List[str] = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "XAUUSD"]
FX_MAJORS = {"EURUSD", "GBPUSD", "USDJPY", "AUDUSD"}
POLL_INTERVAL_SECONDS = 60
V2_SHADOW_CUTOFF = 0.35
V3_REGISTRY_PATH = os.path.join(_HERE, "artifacts", "v3", "model_registry_v3.json")
V3_ARTIFACT_DIR = os.path.join(_HERE, "artifacts", "v3")
V4_REGISTRY_PATH = os.path.join(_HERE, "artifacts", "v4", "model_registry_v4.json")
V4_ARTIFACT_DIR = os.path.join(_HERE, "artifacts", "v4")

_STATE_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_POLLER_THREAD: Optional[threading.Thread] = None
_SEEN_CLOSED_BARS: Set[Tuple[str, str]] = set()
_V3_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_V3_REG_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None

_STATE: Dict[str, Any] = {
    "enabled": False,
    "running": False,
    "interval_seconds": POLL_INTERVAL_SECONDS,
    "last_poll_utc": None,
    "mt5_connected": False,
    "bars_logged_total": 0,
    "last_error": None,
    "last_resolve": None,
}


def is_poller_enabled() -> bool:
    raw = os.getenv("ENABLE_SHADOW_POLLER", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_poller_status() -> Dict[str, Any]:
    with _STATE_LOCK:
        return dict(_STATE)


def _classify_session_tag(dt_utc: pd.Timestamp) -> str:
    minutes = int(dt_utc.hour) * 60 + int(dt_utc.minute)
    if 13 * 60 <= minutes < 17 * 60:
        return "LONDON_NY_OVERLAP"
    if (7 * 60 + 30 <= minutes < 13 * 60) or (17 * 60 <= minutes < 18 * 60):
        return "ACTIVE_SESSION"
    if 0 * 60 + 30 <= minutes < 7 * 60 + 30:
        return "ASIAN_SESSION"
    return "THIN_OVERNIGHT"


def _compute_h1_bias(h1_df: Optional[pd.DataFrame]) -> Optional[str]:
    if h1_df is None or len(h1_df) < 26:
        return None
    c = h1_df["close"].astype(float)
    ema20 = c.ewm(span=20, adjust=False).mean()
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    sig = macd.ewm(span=9, adjust=False).mean()
    last_c = float(c.iloc[-1])
    last_e = float(ema20.iloc[-1])
    last_m = float(macd.iloc[-1])
    last_s = float(sig.iloc[-1])
    if last_c > last_e and last_m > last_s:
        return "BULLISH"
    if last_c < last_e and last_m < last_s:
        return "BEARISH"
    return "NEUTRAL"


def _compute_atr14(df: pd.DataFrame) -> float:
    if df is None or len(df) < 15:
        return 0.0
    high_s = df["high"].astype(float)
    low_s = df["low"].astype(float)
    prev_c = df["close"].astype(float).shift(1)
    tr = pd.concat([high_s - low_s, (high_s - prev_c).abs(), (low_s - prev_c).abs()], axis=1).max(axis=1)
    val = float(tr.rolling(14).mean().iloc[-1])
    return val if np.isfinite(val) and val > 0 else 0.0


def _load_v3_candidate(pair: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Return `(model_key, artifact)` if a CANDIDATE_SHADOW v3 M15 challenger exists for `pair`."""
    global _V3_REG_CACHE
    if not os.path.exists(V3_REGISTRY_PATH):
        return None
    try:
        rmtime = os.path.getmtime(V3_REGISTRY_PATH)
        if _V3_REG_CACHE is None or _V3_REG_CACHE[0] != rmtime:
            with open(V3_REGISTRY_PATH, "r", encoding="utf-8") as f:
                _V3_REG_CACHE = (rmtime, json.load(f))
        reg = _V3_REG_CACHE[1]
    except Exception as exc:
        log.warning("Failed reading v3 registry: %s", exc)
        return None

    p = pair.upper()
    v3_key = "xauusd_m15_v3" if p == "XAUUSD" else ("fx_majors_m15_v3" if p in FX_MAJORS else None)
    if not v3_key:
        return None
    entry = (reg.get("models") or {}).get(v3_key)
    if not entry or str(entry.get("status", "")).upper() != "CANDIDATE_SHADOW" or not entry.get("file"):
        return None

    pkl_path = os.path.join(V3_ARTIFACT_DIR, str(entry["file"]))
    if not os.path.exists(pkl_path):
        return None
    try:
        pmtime = os.path.getmtime(pkl_path)
        cached = _V3_CACHE.get(v3_key)
        if cached and cached[0] == pmtime:
            return v3_key, cached[1]
        art = joblib.load(pkl_path)
        _V3_CACHE[v3_key] = (pmtime, art)
        return v3_key, art
    except Exception as exc:
        log.warning("Failed loading v3 artifact %s: %s", v3_key, exc)
        return None


def _score_v3_dual(
    art: Dict[str, Any],
    closed_df: pd.DataFrame,
    h1_df: Optional[pd.DataFrame],
    h4_df: Optional[pd.DataFrame],
) -> Tuple[float, float]:
    state = compute_base_market_state(closed_df)
    state = attach_htf_context(state, htf_h1_df=h1_df, htf_h4_df=h4_df, timeframe="15m")
    last_row = state.iloc[-1:]
    feat_cols = list(art["feature_columns"])
    model = art["model"]
    cal = art.get("calibrator")
    xb = build_directional_features(last_row, direction=1, feature_columns=feat_cols).astype(float)
    xs = build_directional_features(last_row, direction=-1, feature_columns=feat_cols).astype(float)
    pb = _apply_calibrator(cal, float(model.predict_proba(xb)[0, 1]))
    ps = _apply_calibrator(cal, float(model.predict_proba(xs)[0, 1]))
    return pb, ps


def poll_once(
    *,
    db_path: Optional[str] = None,
    pairs: Optional[List[str]] = None,
    mt5_connected_fn: Optional[Callable[[], bool]] = None,
    ohlc_fn: Optional[Callable[[str, str, int], Optional[pd.DataFrame]]] = None,
    price_fn: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    resolve_fn: Optional[Callable[..., Dict[str, int]]] = None,
    now_utc: Optional[datetime] = None,
    v2_predictor_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    reset_seen: bool = False,
) -> Dict[str, Any]:
    """Run one safe M15 bar-close poll & shadow trade resolution cycle."""
    if reset_seen:
        with _STATE_LOCK:
            _SEEN_CLOSED_BARS.clear()

    now = now_utc or datetime.now(timezone.utc)
    now_iso = now.isoformat()
    conn_check = mt5_connected_fn or ensure_mt5_connected

    connected = False
    try:
        connected = bool(conn_check())
    except Exception as exc:
        log.warning("MT5 connection check failed in shadow poller: %s", exc)
        with _STATE_LOCK:
            _STATE["last_poll_utc"] = now_iso
            _STATE["mt5_connected"] = False
            _STATE["last_error"] = str(exc)
        return {"skipped": True, "reason": f"mt5_check_error: {exc}", "mt5_connected": False, "logged": 0}

    if not connected:
        with _STATE_LOCK:
            _STATE["last_poll_utc"] = now_iso
            _STATE["mt5_connected"] = False
            _STATE["last_error"] = None
        return {"skipped": True, "reason": "mt5_disconnected", "mt5_connected": False, "logged": 0}

    fetch_ohlc = ohlc_fn or (lambda p, tf, cnt: get_mt5_ohlc(p, interval=tf, count=cnt))
    fetch_price = price_fn or get_mt5_price
    eval_v2 = v2_predictor_fn or predict_dual_direction
    resolver = resolve_fn or resolve_open_shadow_trades

    logged_counts = {"auto_scanner": 0, "auto_overlap": 0, "shadow_v3": 0, "shadow_v4": 0}
    checked_pairs = 0
    errors: List[str] = []

    for pair in (pairs or POLL_PAIRS):
        try:
            df = fetch_ohlc(pair, "15m", 400)
            if df is None or len(df) < 130:
                continue
            df = df.copy()
            df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
            df = df.sort_values("datetime").drop_duplicates("datetime", keep="last").reset_index(drop=True)

            # Drop still-forming M15 candle (< 15 minutes since bar open)
            last_open = df.iloc[-1]["datetime"].to_pydatetime()
            if len(df) >= 131 and (now - last_open).total_seconds() < 900:
                closed_df = df.iloc[:-1].copy().reset_index(drop=True)
            else:
                closed_df = df

            closed_dt = pd.to_datetime(closed_df.iloc[-1]["datetime"], utc=True)
            closed_iso = closed_dt.isoformat()
            dedup_key = (pair.upper(), closed_iso)

            with _STATE_LOCK:
                if dedup_key in _SEEN_CLOSED_BARS:
                    continue

            checked_pairs += 1
            h1_df = fetch_ohlc(pair, "1h", 250)
            if h1_df is not None and not h1_df.empty:
                h1_df = h1_df.copy()
                h1_df["datetime"] = pd.to_datetime(h1_df["datetime"], utc=True)
                h1_df = h1_df.sort_values("datetime").reset_index(drop=True)
            h4_df = resample_causal_htf(h1_df, "4h") if h1_df is not None and not h1_df.empty else None

            quote = fetch_price(pair) or {}
            spread_val = quote.get("spread")
            entry_px = float(quote.get("price") or closed_df.iloc[-1]["close"])
            atr_val = _compute_atr14(closed_df)
            if atr_val <= 0:
                continue
            decimals = 2 if entry_px >= 100 else 5
            h1_bias = _compute_h1_bias(h1_df)
            session_tag = _classify_session_tag(closed_dt)

            # 1) v2 SHADOW_ONLY scoring (cutoff >= 0.35)
            pred = eval_v2(
                pair=pair,
                timeframe="15m",
                df=closed_df,
                legacy_enriched_df=None,
                htf_h1_df=h1_df,
                htf_h4_df=h4_df,
            )
            pb = float(pred.get("prob_buy") or 0.0)
            ps = float(pred.get("prob_sell") or 0.0)
            best_prob = max(pb, ps)
            cleared_v2 = best_prob >= V2_SHADOW_CUTOFF
            in_overlap = 13 <= int(closed_dt.hour) < 17
            holiday_flag = is_holiday_period_utc(closed_iso)
            sr_ctx = pred.get("sr_context") or {}
            if pred.get("model_key") != "legacy_v1":
                sig = "BUY" if pb >= ps else "SELL"
                sl = round(entry_px - 1.5 * atr_val, decimals) if sig == "BUY" else round(entry_px + 1.5 * atr_val, decimals)
                tp = round(entry_px + 3.0 * atr_val, decimals) if sig == "BUY" else round(entry_px - 3.0 * atr_val, decimals)
                sr_warn = evaluate_sr_warning(sig, sr_ctx, threshold_atr=0.5)
                grade = ("SHADOW_SIGNAL" if not sr_warn else "SHADOW_SR_CAUTION") if cleared_v2 else "OVERLAP_UNFILTERED"

                if cleared_v2:
                    if log_shadow_trade(
                        bar_open_utc=closed_iso, pair=pair, timeframe="15m",
                        model_key=pred.get("model_key"), signal=sig, setup_grade=grade,
                        prob_buy=pb, prob_sell=ps, entry_price=entry_px, stop_loss=sl, take_profit=tp,
                        atr=atr_val, mt5_spread=spread_val, ist_session=session_tag,
                        h1_bias=h1_bias, sr_warning=sr_warn, data_source="mt5_live",
                        mode="auto_scanner", cleared_threshold=True, is_holiday_period=holiday_flag,
                        db_path=db_path,
                    ):
                        logged_counts["auto_scanner"] += 1

                # Always capture top directional call during 13:00-17:00 UTC overlap (even if prob < 0.35)
                if in_overlap:
                    if log_shadow_trade(
                        bar_open_utc=closed_iso, pair=pair, timeframe="15m",
                        model_key=pred.get("model_key"), signal=sig, setup_grade=grade,
                        prob_buy=pb, prob_sell=ps, entry_price=entry_px, stop_loss=sl, take_profit=tp,
                        atr=atr_val, mt5_spread=spread_val, ist_session=session_tag,
                        h1_bias=h1_bias, sr_warning=sr_warn, data_source="mt5_live",
                        mode="auto_overlap", cleared_threshold=cleared_v2, is_holiday_period=holiday_flag,
                        db_path=db_path,
                    ):
                        logged_counts["auto_overlap"] += 1

            # 2) Optional v3 CANDIDATE_SHADOW challenger (07:00-17:00 UTC, locked top-10% cutoff)
            if 7 <= int(closed_dt.hour) < 17:
                v3_cand = _load_v3_candidate(pair)
                if v3_cand is not None:
                    v3_key, v3_art = v3_cand
                    v3_cut = float(v3_art.get("top10_cutoff", 0.35))
                    v3_pb, v3_ps = _score_v3_dual(v3_art, closed_df, h1_df, h4_df)
                    if max(v3_pb, v3_ps) >= v3_cut:
                        sl_m = float(v3_art.get("sl_atr_mult", 1.5))
                        tp_m = float(v3_art.get("tp_atr_mult", 3.0))
                        sig3 = "BUY" if v3_pb >= v3_ps else "SELL"
                        sl3 = round(entry_px - sl_m * atr_val, decimals) if sig3 == "BUY" else round(entry_px + sl_m * atr_val, decimals)
                        tp3 = round(entry_px + tp_m * atr_val, decimals) if sig3 == "BUY" else round(entry_px - tp_m * atr_val, decimals)
                        sr_warn3 = evaluate_sr_warning(sig3, sr_ctx, threshold_atr=0.5)
                        if log_shadow_trade(
                            bar_open_utc=closed_iso, pair=pair, timeframe="15m",
                            model_key=v3_key, signal=sig3, setup_grade="CANDIDATE_SHADOW",
                            prob_buy=round(v3_pb, 4), prob_sell=round(v3_ps, 4),
                            entry_price=entry_px, stop_loss=sl3, take_profit=tp3,
                            atr=atr_val, mt5_spread=spread_val, ist_session=session_tag,
                            h1_bias=h1_bias, sr_warning=sr_warn3, data_source="mt5_live",
                            mode="shadow_v3", db_path=db_path,
                        ):
                            logged_counts["shadow_v3"] += 1

            # 3) Optional v4 CANDIDATE_SHADOW structural trigger (`ASIAN_RANGE_BO` RAW RR 1:2.0 for FX Majors)
            if pair.upper() in FX_MAJORS and 7 <= int(closed_dt.hour) < 11 and h1_df is not None and not h1_df.empty:
                v4_reg_ok = False
                if os.path.exists(V4_REGISTRY_PATH):
                    try:
                        with open(V4_REGISTRY_PATH, "r", encoding="utf-8") as vf:
                            v4r = json.load(vf)
                        v4_reg_ok = any(
                            c.get("asset_group") == "fx_majors_m15"
                            and c.get("trigger") == "ASIAN_RANGE_BO"
                            and c.get("rr") == "RR_1_2.0"
                            and c.get("variant") == "RAW"
                            for c in (v4r.get("candidates") or [])
                        )
                    except Exception:
                        v4_reg_ok = False
                if v4_reg_ok:
                    st_v4 = compute_base_market_state(closed_df)
                    st_v4 = attach_htf_context(st_v4, htf_h1_df=h1_df, htf_h4_df=h4_df, timeframe="15m")
                    tr_row = compute_trigger_signals(st_v4).iloc[-1]
                    b_hit = bool(tr_row["ASIAN_RANGE_BO_buy"])
                    s_hit = bool(tr_row["ASIAN_RANGE_BO_sell"])
                    if b_hit != s_hit:
                        sig4 = "BUY" if b_hit else "SELL"
                        sl4 = round(entry_px - 1.5 * atr_val, decimals) if sig4 == "BUY" else round(entry_px + 1.5 * atr_val, decimals)
                        tp4 = round(entry_px + 3.0 * atr_val, decimals) if sig4 == "BUY" else round(entry_px - 3.0 * atr_val, decimals)
                        sr_warn4 = evaluate_sr_warning(sig4, sr_ctx, threshold_atr=0.5)
                        if log_shadow_trade(
                            bar_open_utc=closed_iso, pair=pair, timeframe="15m",
                            model_key="v4_asian_range_bo_raw_rr2", signal=sig4, setup_grade="CANDIDATE_SHADOW",
                            prob_buy=pb, prob_sell=ps, entry_price=entry_px, stop_loss=sl4, take_profit=tp4,
                            atr=atr_val, mt5_spread=spread_val, ist_session=session_tag,
                            h1_bias=h1_bias, sr_warning=sr_warn4, data_source="mt5_live",
                            mode="shadow_v4", cleared_threshold=True, is_holiday_period=holiday_flag,
                            db_path=db_path,
                        ):
                            logged_counts["shadow_v4"] += 1

            with _STATE_LOCK:
                _SEEN_CLOSED_BARS.add(dedup_key)
                if len(_SEEN_CLOSED_BARS) > 500:
                    _SEEN_CLOSED_BARS.clear()
                    _SEEN_CLOSED_BARS.add(dedup_key)
        except Exception as exc:
            log.warning("Shadow poller error on %s: %s", pair, exc)
            errors.append(f"{pair}: {exc}")

    resolve_res = None
    try:
        resolve_res = resolver(db_path=db_path)
    except Exception as exc:
        log.warning("Shadow poller resolve error: %s", exc)
        errors.append(f"resolve: {exc}")

    added_total = sum(logged_counts.values())
    with _STATE_LOCK:
        _STATE["last_poll_utc"] = now_iso
        _STATE["mt5_connected"] = True
        _STATE["bars_logged_total"] = int(_STATE["bars_logged_total"]) + added_total
        _STATE["last_error"] = "; ".join(errors) if errors else None
        _STATE["last_resolve"] = resolve_res

    return {
        "skipped": False,
        "mt5_connected": True,
        "checked_pairs": checked_pairs,
        "logged": added_total,
        "logged_by_mode": logged_counts,
        "resolved": resolve_res,
        "errors": errors,
        "polled_at_utc": now_iso,
    }


def _poller_loop() -> None:
    log.info("Shadow poller started (interval=%ss)", POLL_INTERVAL_SECONDS)
    while not _STOP_EVENT.is_set():
        try:
            poll_once()
        except Exception as exc:
            log.warning("Unhandled shadow poller loop error: %s", exc)
        _STOP_EVENT.wait(POLL_INTERVAL_SECONDS)
    with _STATE_LOCK:
        _STATE["running"] = False
    log.info("Shadow poller stopped.")


def start_shadow_poller() -> bool:
    global _POLLER_THREAD
    enabled = is_poller_enabled()
    with _STATE_LOCK:
        _STATE["enabled"] = enabled
        if not enabled:
            _STATE["running"] = False
            return False
        if _POLLER_THREAD is not None and _POLLER_THREAD.is_alive():
            return True
        _STOP_EVENT.clear()
        _POLLER_THREAD = threading.Thread(target=_poller_loop, name="shadow-m15-poller", daemon=True)
        _STATE["running"] = True
        _POLLER_THREAD.start()
        return True


def stop_shadow_poller(timeout: float = 3.0) -> None:
    global _POLLER_THREAD
    _STOP_EVENT.set()
    t = _POLLER_THREAD
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    with _STATE_LOCK:
        _STATE["running"] = False
    _POLLER_THREAD = None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="TradeVision AI M15 Shadow Poller")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    args = parser.parse_args()

    if args.once:
        out = poll_once()
        print(json.dumps(out, indent=2, default=str))
        return

    start_shadow_poller()
    try:
        while True:
            _STOP_EVENT.wait(POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        stop_shadow_poller()


if __name__ == "__main__":
    main()
